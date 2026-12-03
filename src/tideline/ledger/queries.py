"""The four bitemporal questions, run against DuckDB (feature M4).

Every question a customer can ask the sanctions ledger reduces to one of four, and each is a
parameterised ``.sql`` file in ``ledger/sql`` rather than a string built in Python:

* **(a) as of** - what did we know at system time S about valid time T;
* **(b) subject history** - every belief we have ever held about one subject;
* **(c) changes** - what changed between two system times, classified as new, amended or
  delisted;
* **(d) screen a vessel** - was this hull designated when the event happened, as we knew it then.

Query (d) is the one the product sells. Asked twice - as of the event, and as of now - it is also
the lookback report: when the two answers differ, the difference is exactly the set of payments a
bank cleared under knowledge it no longer has.

Keeping the SQL in files is not tidiness. These statements are reviewed by people who do not read
Python, run unchanged against DuckDB locally and Delta on Databricks, and are quoted verbatim in
evidence packs; a query assembled from fragments at runtime could not be any of those things.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import duckdb

from tideline.common.errors import TidelineError
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.bitemporal import BitemporalLedger, ledger_rows

#: Where the bundled SQL lives.
SQL_DIR: Final[Path] = Path(__file__).resolve().parent / "sql"

#: The four questions, by their letter.
QUERY_FILES: Final[Mapping[str, str]] = {
    "a": "query_a_as_of",
    "b": "query_b_subject_history",
    "c": "query_c_changes",
    "d": "query_d_screen_vessel",
}

#: Columns stored as JSON text because three different engines have to read them identically.
JSON_COLUMNS: Final[tuple[str, ...]] = ("subject_aliases", "linked_entities")


class LedgerQueryError(TidelineError):
    """A ledger query could not be read or run."""

    code = "ledger_query_error"


def read_sql(name: str) -> str:
    """Return the text of one bundled SQL file.

    Raises:
        LedgerQueryError: if there is no such file, naming the ones that exist.
    """
    path = SQL_DIR / f"{name}.sql"
    if not path.is_file():
        raise LedgerQueryError(
            "unknown ledger query",
            query=name,
            known=sorted(item.stem for item in SQL_DIR.glob("*.sql")),
        )
    return path.read_text(encoding="utf-8")


def query_sql(letter: str) -> str:
    """Return the SQL for one of the four questions, by its letter.

    Raises:
        LedgerQueryError: if the letter is not one of a, b, c, d.
    """
    key = letter.strip().lower()
    if key not in QUERY_FILES:
        raise LedgerQueryError("no such bitemporal query", letter=letter, known=sorted(QUERY_FILES))
    return read_sql(QUERY_FILES[key])


class LedgerQueries:
    """A DuckDB view of a bitemporal ledger, answering the four questions.

    The connection is in memory unless a path is given. Loading replaces the table outright: the
    ledger is the system of record and this is a projection of it, never the other way round.
    """

    __slots__ = ("_connection", "_loaded")

    def __init__(self, *, path: Path | None = None) -> None:
        """Open a DuckDB connection and create the ledger schema."""
        self._connection = duckdb.connect(":memory:" if path is None else str(path))
        self._connection.execute(read_sql("schema_ledger"))
        self._loaded = 0

    def close(self) -> None:
        """Close the connection."""
        self._connection.close()

    def __enter__(self) -> LedgerQueries:
        """Enter a context that closes the connection on exit."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close the connection."""
        self.close()

    @property
    def row_count(self) -> int:
        """How many assertion rows are loaded."""
        return self._loaded

    def load(self, ledger: BitemporalLedger) -> int:
        """Load every row of a ledger, replacing whatever was there."""
        return self.load_rows(ledger_rows(ledger))

    def load_rows(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """Load assertion rows directly, replacing whatever was there."""
        self._connection.execute(read_sql("schema_ledger"))
        if not rows:
            self._loaded = 0
            return 0
        columns = [
            str(row[1])
            for row in self._connection.execute(
                "select * from pragma_table_info(?)", ["sanctions_assertions"]
            ).fetchall()
        ]
        placeholders = ", ".join("?" for _ in columns)
        statement = (
            f"insert into sanctions_assertions ({', '.join(columns)}) values ({placeholders})"  # noqa: S608
        )
        payload = [tuple(_cell(row, column) for column in columns) for row in rows]
        self._connection.executemany(statement, payload)
        self._loaded = len(payload)
        return self._loaded

    # --- the four questions -----------------------------------------------------------------

    def as_of(self, *, system_ts_ms: int, valid_ts_ms: int) -> list[dict[str, Any]]:
        """(a) What we believed at *system_ts_ms* about what was in force at *valid_ts_ms*."""
        return self._rows(query_sql("a"), [system_ts_ms, valid_ts_ms])

    def subject_history(self, subject_key: str) -> list[dict[str, Any]]:
        """(b) Every belief ever held about one subject, oldest first."""
        return self._rows(query_sql("b"), [subject_key])

    def changes_between(self, *, system_from_ms: int, system_to_ms: int) -> list[dict[str, Any]]:
        """(c) Beliefs that began in ``[system_from_ms, system_to_ms)``, classified."""
        if system_to_ms <= system_from_ms:
            raise LedgerQueryError(
                "a change window must run forwards",
                system_from_ms=system_from_ms,
                system_to_ms=system_to_ms,
            )
        return self._rows(query_sql("c"), [system_from_ms, system_to_ms])

    def screen_vessel(
        self,
        *,
        imo: int | None = None,
        mmsi: int | None = None,
        valid_ts_ms: int,
        system_ts_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """(d) Designations against this hull at *valid_ts_ms*, as known at *system_ts_ms*.

        Raises:
            LedgerQueryError: if neither identifier is given. Screening on a name alone is a
                different operation with a different promise, and it does not happen here.
        """
        if imo is None and mmsi is None:
            raise LedgerQueryError("screening needs an IMO or an MMSI; a name is not a join key")
        known_at = SENTINEL_END_MS - 1 if system_ts_ms is None else system_ts_ms
        return self._rows(query_sql("d"), [imo, mmsi, valid_ts_ms, known_at])

    # --- derived ------------------------------------------------------------------------------

    def lookback(
        self,
        *,
        imo: int | None = None,
        mmsi: int | None = None,
        valid_ts_ms: int,
        knew_at_ms: int,
        know_at_ms: int | None = None,
    ) -> dict[str, Any]:
        """What we would say about this hull now, that we could not have said then.

        Runs query (d) twice over the same valid time and returns the difference. This is the
        report a bank runs after a list is updated: every payment it cleared in good faith that it
        would refuse today.
        """
        then = self.screen_vessel(
            imo=imo, mmsi=mmsi, valid_ts_ms=valid_ts_ms, system_ts_ms=knew_at_ms
        )
        now = self.screen_vessel(
            imo=imo, mmsi=mmsi, valid_ts_ms=valid_ts_ms, system_ts_ms=know_at_ms
        )
        then_keys = {row["subject_key"] for row in then}
        now_keys = {row["subject_key"] for row in now}
        return {
            "known_then": then,
            "known_now": now,
            "newly_known": sorted(now_keys - then_keys),
            "no_longer_asserted": sorted(then_keys - now_keys),
            "changed": bool(then_keys ^ now_keys),
        }

    # --- internals ----------------------------------------------------------------------------

    def _rows(self, sql: str, parameters: Sequence[Any]) -> list[dict[str, Any]]:
        """Run a parameterised query and return its rows as dictionaries."""
        cursor = self._connection.execute(sql, list(parameters))
        description = cursor.description or ()
        names = [column[0] for column in description]
        return [dict(zip(names, record, strict=True)) for record in cursor.fetchall()]


def _cell(row: Mapping[str, Any], column: str) -> Any:
    """Return one value in storage form, rendering list columns as JSON text."""
    value = row.get(column)
    if column in JSON_COLUMNS:
        if value is None:
            return None
        return json.dumps(list(value))
    return value
