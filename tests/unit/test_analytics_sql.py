"""Analytics SQL tests (feature A3).

Tests verify:
1. Coverage query returns per-list breakdown.
2. Top programmes query returns ranked programmes with a limit.
3. Timeline query buckets by day and list.
4. Restatements query finds subjects with multiple system versions.
5. Summary combines all views into one response.
6. Empty ledger returns empty results without error.
7. SQL files exist and are readable.
"""

from __future__ import annotations

from typing import Any

import pytest

from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.analytics import AnalyticsQueries
from tideline.ledger.queries import LedgerQueries, read_sql

SENTINEL = SENTINEL_END_MS


def _row(
    *,
    assertion_id: str,
    list_id: str = "ofac",
    subject_key: str = "vessel-001",
    subject_name: str = "MV TEST",
    programme: str = "IRAN",
    valid_from_ms: int = 1_000_000,
    valid_to_ms: int = SENTINEL,
    system_from_ms: int = 1_000_000,
    system_to_ms: int = SENTINEL,
    imo: int | None = 1234567,
) -> dict[str, Any]:
    return {
        "assertion_id": assertion_id,
        "list_id": list_id,
        "snapshot_hash": "abc",
        "snapshot_published_ms": 1_000_000,
        "subject_key": subject_key,
        "subject_type": "vessel",
        "subject_name": subject_name,
        "subject_aliases": "[]",
        "imo": imo,
        "mmsi": None,
        "call_sign": None,
        "flag": None,
        "country": None,
        "date_of_birth": None,
        "linked_entities": "[]",
        "programme": programme,
        "measure": "asset-freeze",
        "legal_basis": None,
        "remarks": None,
        "valid_from_ms": valid_from_ms,
        "valid_to_ms": valid_to_ms,
        "system_from_ms": system_from_ms,
        "system_to_ms": system_to_ms,
        "restates_assertion_id": None,
        "restatement_reason": None,
        "source": "ofac-sdn",
        "source_fidelity": "government",
        "licence": "public-domain",
    }


ROWS = [
    _row(assertion_id="a1", list_id="ofac", programme="IRAN", subject_key="v1"),
    _row(assertion_id="a2", list_id="ofac", programme="IRAN", subject_key="v2"),
    _row(assertion_id="a3", list_id="uk", programme="RUSSIA", subject_key="v3"),
    _row(
        assertion_id="a4",
        list_id="eu",
        programme="SYRIA",
        subject_key="v4",
        valid_from_ms=2_000_000,
    ),
    _row(
        assertion_id="a5",
        list_id="ofac",
        programme="IRAN",
        subject_key="v1",
        system_from_ms=2_000_000,
        system_to_ms=3_000_000,
    ),
    _row(
        assertion_id="a6",
        list_id="ofac",
        programme="IRAN",
        subject_key="v1",
        system_from_ms=3_000_000,
        system_to_ms=4_000_000,
    ),
]


@pytest.fixture()
def analytics() -> AnalyticsQueries:
    """Build analytics over test data."""
    lq = LedgerQueries()
    lq.load_rows(ROWS)
    return AnalyticsQueries(lq)


@pytest.fixture()
def empty_analytics() -> AnalyticsQueries:
    """Analytics over an empty ledger."""
    lq = LedgerQueries()
    lq.load_rows([])
    return AnalyticsQueries(lq)


class TestSqlFilesExist:
    @pytest.mark.parametrize(
        "name",
        [
            "analytics_coverage",
            "analytics_programmes",
            "analytics_timeline",
            "analytics_restatements",
        ],
    )
    def test_sql_readable(self, name: str) -> None:
        sql = read_sql(name)
        assert len(sql) > 0
        assert "SELECT" in sql.upper()


class TestCoverage:
    def test_returns_per_list(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.coverage()
        lists = {row["list_id"] for row in rows}
        assert "ofac" in lists
        assert "uk" in lists
        assert "eu" in lists

    def test_counts(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.coverage()
        ofac = next(r for r in rows if r["list_id"] == "ofac")
        assert ofac["total_assertions"] == 4

    def test_active_count(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.coverage()
        ofac = next(r for r in rows if r["list_id"] == "ofac")
        assert ofac["active_count"] >= 1

    def test_empty(self, empty_analytics: AnalyticsQueries) -> None:
        assert empty_analytics.coverage() == []


class TestTopProgrammes:
    def test_returns_programmes(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.top_programmes()
        programmes = {row["programme"] for row in rows}
        assert "IRAN" in programmes

    def test_limit(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.top_programmes(limit=1)
        assert len(rows) == 1

    def test_ordered_by_count(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.top_programmes()
        counts = [row["assertion_count"] for row in rows]
        assert counts == sorted(counts, reverse=True)

    def test_empty(self, empty_analytics: AnalyticsQueries) -> None:
        assert empty_analytics.top_programmes() == []


class TestTimeline:
    def test_returns_buckets(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.timeline()
        assert len(rows) > 0
        assert "day_ms" in rows[0]
        assert "list_id" in rows[0]
        assert "new_designations" in rows[0]

    def test_chronological(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.timeline()
        days = [row["day_ms"] for row in rows]
        assert days == sorted(days)

    def test_empty(self, empty_analytics: AnalyticsQueries) -> None:
        assert empty_analytics.timeline() == []


class TestRestatements:
    def test_finds_restated_subjects(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.restatements()
        keys = {row["subject_key"] for row in rows}
        assert "v1" in keys

    def test_version_count(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.restatements()
        v1 = next(r for r in rows if r["subject_key"] == "v1")
        assert v1["version_count"] >= 2

    def test_limit(self, analytics: AnalyticsQueries) -> None:
        rows = analytics.restatements(limit=1)
        assert len(rows) <= 1

    def test_empty(self, empty_analytics: AnalyticsQueries) -> None:
        assert empty_analytics.restatements() == []


class TestSummary:
    def test_keys(self, analytics: AnalyticsQueries) -> None:
        s = analytics.summary()
        assert "total_assertions" in s
        assert "total_active" in s
        assert "lists" in s
        assert "coverage" in s
        assert "top_programmes" in s
        assert "top_restatements" in s

    def test_totals(self, analytics: AnalyticsQueries) -> None:
        s = analytics.summary()
        assert s["total_assertions"] == 6
        assert s["lists"] == 3

    def test_empty(self, empty_analytics: AnalyticsQueries) -> None:
        s = empty_analytics.summary()
        assert s["total_assertions"] == 0
        assert s["lists"] == 0
