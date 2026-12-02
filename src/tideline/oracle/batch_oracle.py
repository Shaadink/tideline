"""The independent DuckDB oracle.

Architecture rule 6: the oracle reads **only** the truth ledger, never pipeline output. That is
what makes agreement between the two worth something - two programs that share their reasoning can
only ever confirm each other's mistakes.

The rule is enforced here rather than trusted. Expectation queries live in ``sql/expect_*.sql`` and
are rejected if they so much as mention an observed table; the pipeline's own rows are loaded into
separately named tables and appear only in ``sql/compare_*.sql``, which runs after the
expectations are already fixed.

The oracle also knows the limits of its own model. Three of the pipeline's rules - the dedup ring's
eviction window, the Silver rate cap, and MMSI probation - depend on arrival order in ways a
single declarative pass cannot reproduce. Rather than approximate them, the oracle states the
conditions under which its expectations are exact and refuses to judge a scenario that breaks
them (:meth:`BatchOracle.assert_preconditions`). A refusal is a defect in the scenario, not in the
pipeline, and saying so out loud is better than a proof with a quiet asterisk.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Self

import duckdb

from tideline.chaos.truth_ledger import TRUTH_TABLES, TruthLedger
from tideline.common.errors import ProofFailure, TidelineError

#: Where the oracle's SQL lives. Every statement the oracle runs comes from one of these files:
#: no SQL is built from strings at runtime (CONTRIBUTING.md).
SQL_DIR: Final[Path] = Path(__file__).resolve().parent / "sql"

#: Tables an expectation query may read.
TRUTH_ONLY_PREFIXES: Final[tuple[str, ...]] = ("truth_", "expected_", "params")

#: Observed tables, loaded from pipeline output and visible only to comparison queries.
OBSERVED_TABLES: Final[tuple[str, ...]] = (
    "observed_dispositions",
    "observed_bronze",
    "observed_findings",
)

#: The expectation queries, in dependency order.
EXPECTATION_FILES: Final[tuple[str, ...]] = (
    "expect_dispositions",
    "expect_admitted",
    "expect_silence",
)

#: The comparison queries that make up pillar 3.
COMPARISON_FILES: Final[tuple[str, ...]] = (
    "compare_dispositions",
    "compare_admitted",
    "compare_silence",
)

_OBSERVED_PATTERN: Final[re.Pattern[str]] = re.compile(r"\bobserved_\w+\b", re.IGNORECASE)


class OracleError(TidelineError):
    """The oracle could not be built or queried."""

    code = "oracle_error"


def read_sql(name: str) -> str:
    """Return the text of one bundled SQL file.

    Raises:
        OracleError: if there is no such file, naming the ones that exist.
    """
    path = SQL_DIR / f"{name}.sql"
    if not path.is_file():
        raise OracleError(
            "unknown oracle query",
            query=name,
            known=sorted(item.stem for item in SQL_DIR.glob("*.sql")),
        )
    return path.read_text(encoding="utf-8")


def assert_truth_only(name: str) -> str:
    """Return an expectation query's SQL, having checked it reads only the truth.

    Raises:
        ProofFailure: if the query mentions an observed table. An expectation derived from
            pipeline output would make the parity pillar compare the pipeline with itself, which
            is the one failure mode a proof must not have.
    """
    sql = read_sql(name)
    stripped = re.sub(r"--[^\n]*", "", sql)
    found = sorted({match.lower() for match in _OBSERVED_PATTERN.findall(stripped)})
    if found:
        raise ProofFailure(
            "an expectation query reads pipeline output, which architecture rule 6 forbids",
            query=name,
            tables=found,
        )
    return sql


class BatchOracle:
    """A DuckDB recomputation of what the pipeline should have decided.

    Usage is three steps, in order: load the truth, build the expectations, then load what was
    observed and compare. The order is enforced - expectations cannot be built after observed rows
    are loaded in the same connection without them already being fixed, because the expectation
    tables are materialised at build time.
    """

    __slots__ = ("_connection", "_expectations_built", "_ledger", "_path")

    def __init__(self, *, path: Path | None = None) -> None:
        """Create an oracle.

        Args:
            path: database file to use. In memory by default, which is what the test suite and the
                chaos runner use; a path is useful for inspecting a failure by hand afterwards.
        """
        self._path = path
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = duckdb.connect(str(path) if path is not None else ":memory:")
        self._ledger: TruthLedger | None = None
        self._expectations_built = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the database connection."""
        self._connection.close()

    @property
    def connection(self) -> duckdb.DuckDBPyConnection:
        """The underlying connection, for ad-hoc inspection of a failure."""
        return self._connection

    @property
    def path(self) -> Path | None:
        """The database file, or None when in memory."""
        return self._path

    @property
    def scenario(self) -> str | None:
        """The scenario whose truth is loaded."""
        return None if self._ledger is None else self._ledger.scenario

    # --- loading --------------------------------------------------------------------------

    def load_truth(self, ledger: TruthLedger) -> None:
        """Create the truth tables and load the ledger into them.

        The ledger's hash chain and internal consistency are checked first: an edited ledger could
        be made to agree with any pipeline at all, so it must not be possible to prove anything
        from one.
        """
        ledger.verify()
        ledger.assert_consistent()
        self._connection.execute(read_sql("schema_truth"))
        tables = ledger.tables()
        for name in TRUTH_TABLES:
            self._insert(name, tables[name])
        self._ledger = ledger
        self._expectations_built = False

    def load_observed(self, tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        """Create the observed tables and load what the pipeline did.

        Raises:
            ProofFailure: if the expectations have not been built yet. Loading pipeline output
                first would allow an expectation query to see it.
        """
        if not self._expectations_built:
            raise ProofFailure(
                "observed rows were loaded before the expectations were built",
                scenario=self.scenario,
            )
        unknown = sorted(set(tables) - set(OBSERVED_TABLES))
        if unknown:
            raise OracleError("unknown observed table", tables=unknown)
        self._connection.execute(read_sql("schema_observed"))
        for name in OBSERVED_TABLES:
            self._insert(name, tables.get(name, ()))

    def build_expectations(self) -> dict[str, int]:
        """Run every expectation query and return how many rows each produced.

        Raises:
            ProofFailure: if the truth has not been loaded, or if a query reads pipeline output.
        """
        if self._ledger is None:
            raise ProofFailure("the oracle has no truth loaded")
        counts: dict[str, int] = {}
        for name in EXPECTATION_FILES:
            self._connection.execute(assert_truth_only(name))
            table = name.replace("expect_", "expected_")
            counts[table] = self._scalar(f"select count(*) from {table}")  # noqa: S608
        self._expectations_built = True
        return counts

    # --- expectations ---------------------------------------------------------------------

    def assert_preconditions(self) -> None:
        """Check the scenario stays inside the oracle's model of the rules.

        Raises:
            ProofFailure: listing every violation. The scenario, not the pipeline, is at fault.
        """
        violations = self.query("check_preconditions")
        if violations:
            raise ProofFailure(
                "the scenario falls outside the oracle's model, so it cannot be judged",
                scenario=self.scenario,
                violations=[f"{row['check_name']}: {row['detail']}" for row in violations[:20]],
                violation_count=len(violations),
            )

    def expected_dispositions(self) -> list[dict[str, Any]]:
        """Every delivery's expected disposition, in arrival order."""
        return self._rows("select * from expected_dispositions order by delivery_seq")

    def expected_disposition_counts(self) -> dict[str, int]:
        """How many deliveries the oracle expects per disposition."""
        rows = self._rows(
            "select expected_disposition, count(*) as n from expected_dispositions "
            "group by 1 order by 1"
        )
        return {str(row["expected_disposition"]): int(row["n"]) for row in rows}

    def expected_admitted(self) -> list[dict[str, Any]]:
        """The identities expected in Bronze, with their row counts."""
        return self._rows("select * from expected_admitted order by event_id")

    def expected_silence(self) -> list[dict[str, Any]]:
        """The dark windows the ledger supports, in hull and start order."""
        return self._rows("select * from expected_silence order by vessel_key, window_start_ms")

    # --- comparisons ----------------------------------------------------------------------

    def mismatches(self, name: str) -> list[dict[str, Any]]:
        """Run one comparison query and return its disagreements.

        Raises:
            OracleError: if *name* is not one of the comparison queries.
        """
        if name not in COMPARISON_FILES:
            raise OracleError("not a comparison query", query=name, known=COMPARISON_FILES)
        return self.query(name)

    def all_mismatches(self) -> dict[str, list[dict[str, Any]]]:
        """Run every comparison query and return the disagreements by query name."""
        return {name: self.mismatches(name) for name in COMPARISON_FILES}

    def query(self, name: str) -> list[dict[str, Any]]:
        """Run one bundled query and return its rows as dictionaries."""
        return self._rows(read_sql(name))

    def table(self, name: str) -> list[dict[str, Any]]:
        """Return every row of one loaded table, unordered."""
        return self._rows(f"select * from {name}")  # noqa: S608 - name is a literal table id

    # --- internals ------------------------------------------------------------------------

    def _insert(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert rows into a declared table, in the table's own column order."""
        if not rows:
            return
        columns = [
            str(row[1])
            for row in self._connection.execute(
                "select * from pragma_table_info(?)", [table]
            ).fetchall()
        ]
        if not columns:
            raise OracleError("table has no columns; was the schema created?", table=table)
        placeholders = ", ".join("?" for _ in columns)
        statement = f"insert into {table} ({', '.join(columns)}) values ({placeholders})"  # noqa: S608
        payload = [tuple(row.get(column) for column in columns) for row in rows]
        self._connection.executemany(statement, payload)

    def _rows(self, sql: str) -> list[dict[str, Any]]:
        """Run a query and return its rows as dictionaries."""
        cursor = self._connection.execute(sql)
        description = cursor.description or ()
        names = [column[0] for column in description]
        return [dict(zip(names, record, strict=True)) for record in cursor.fetchall()]

    def _scalar(self, sql: str) -> int:
        """Run a query that returns one integer."""
        result = self._connection.execute(sql).fetchone()
        if result is None:
            raise OracleError("query returned no row", sql=sql)
        return int(result[0])


def build_oracle(ledger: TruthLedger, *, path: Path | None = None) -> BatchOracle:
    """Create an oracle, load a ledger, build its expectations and check its preconditions."""
    oracle = BatchOracle(path=path)
    oracle.load_truth(ledger)
    oracle.build_expectations()
    oracle.assert_preconditions()
    return oracle
