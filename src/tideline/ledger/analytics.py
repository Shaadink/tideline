"""Analytics SQL over the bitemporal ledger via DuckDB (feature A3).

Four analytical views — coverage, programmes, timeline, restatements — each backed by a bundled
SQL file that runs identically on DuckDB locally and Databricks SQL in the cloud.

The queries are read-only projections of the sanctions_assertions table. They never modify the
ledger; they never filter by tenant (rule 7: compute public facts once).
"""

from __future__ import annotations

from typing import Any, Final

from tideline.ledger.queries import LedgerQueries, read_sql

DEFAULT_LIMIT: Final[int] = 50


class AnalyticsQueries:
    """Analytical views over a loaded LedgerQueries instance."""

    __slots__ = ("_lq",)

    def __init__(self, ledger_queries: LedgerQueries) -> None:
        """Build analytics over an already-loaded ledger queries instance."""
        self._lq = ledger_queries

    def coverage(self) -> list[dict[str, Any]]:
        """Designation coverage by sanctions list."""
        return self._lq._rows(read_sql("analytics_coverage"), [])

    def top_programmes(self, *, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        """Top designation programmes by assertion count."""
        return self._lq._rows(read_sql("analytics_programmes"), [limit])

    def timeline(self) -> list[dict[str, Any]]:
        """Designation activity bucketed by day and list."""
        return self._lq._rows(read_sql("analytics_timeline"), [])

    def restatements(self, *, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        """Subjects with the most restatement versions."""
        return self._lq._rows(read_sql("analytics_restatements"), [limit])

    def summary(self) -> dict[str, Any]:
        """One-call dashboard summary: coverage, top-5 programmes, restatement count."""
        cov = self.coverage()
        progs = self.top_programmes(limit=5)
        restated = self.restatements(limit=5)
        total_assertions = sum(row.get("total_assertions", 0) for row in cov)
        total_active = sum(row.get("active_count", 0) for row in cov)
        return {
            "total_assertions": total_assertions,
            "total_active": total_active,
            "lists": len(cov),
            "coverage": cov,
            "top_programmes": progs,
            "top_restatements": restated,
        }
