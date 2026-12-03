"""Module 8: the four bitemporal queries, a-d (feature M4).

Each query is checked against a ledger whose history is known by hand: a hull listed on 2 March,
renamed on the 3rd, delisted on the 4th, with a second hull that was never touched. Hand-built
history is the point - a test that derived its expectation from the same code it is testing would
prove nothing.

Query (d) gets the most attention. It is the one a bank calls, and the one whose wrong answer
costs a licence: screened as of the event it must say what we knew then, and screened as of now it
must say what we know today, and the difference between those two answers is a product feature,
not a bug.
"""

from __future__ import annotations

from collections.abc import Iterator
from itertools import pairwise

import pytest

from tests.unit.test_bitemporal import (
    MARCH_2,
    MARCH_3,
    MARCH_4,
    MARCH_5,
    SNAPSHOT_B,
    assertion,
)
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.bitemporal import BitemporalLedger
from tideline.ledger.queries import LedgerQueries, LedgerQueryError, query_sql

pytestmark = pytest.mark.unit

OTHER = {"subject": "ofac:90002", "imo": 9164264, "name": "SOUTHERN GLOW"}


def build_ledger() -> BitemporalLedger:
    """A hull listed, renamed, then delisted; a second hull listed throughout."""
    ledger = BitemporalLedger()
    ledger.ingest([assertion(), assertion(**OTHER)], system_ts_ms=MARCH_2)
    ledger.ingest(
        [assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B), assertion(**OTHER)],
        system_ts_ms=MARCH_3,
    )
    ledger.ingest([assertion(**OTHER)], system_ts_ms=MARCH_4)
    return ledger


@pytest.fixture
def queries() -> Iterator[LedgerQueries]:
    """A DuckDB view of that ledger."""
    with LedgerQueries() as view:
        view.load(build_ledger())
        yield view


class TestLoading:
    """Getting the ledger into DuckDB."""

    def test_every_row_is_loaded(self, queries: LedgerQueries) -> None:
        assert queries.row_count == len(build_ledger())

    def test_loading_again_replaces_rather_than_appends(self, queries: LedgerQueries) -> None:
        queries.load(build_ledger())
        assert queries.row_count == len(build_ledger())

    def test_an_empty_ledger_loads_to_nothing(self) -> None:
        with LedgerQueries() as view:
            assert view.load(BitemporalLedger()) == 0
            assert view.as_of(system_ts_ms=MARCH_2, valid_ts_ms=MARCH_2) == []

    def test_list_columns_survive_the_round_trip(self) -> None:
        with LedgerQueries() as view:
            ledger = BitemporalLedger()
            ledger.ingest([assertion(aliases=("EMBER STAR", "POLAR EMBER"))], system_ts_ms=MARCH_2)
            view.load(ledger)
            assert view.row_count == 1


class TestQueryAsOf:
    """(a) What did we know at system time S about valid time T?"""

    def test_what_we_believed_on_the_second(self, queries: LedgerQueries) -> None:
        rows = queries.as_of(system_ts_ms=MARCH_2, valid_ts_ms=MARCH_2)
        assert [row["subject_name"] for row in rows] == ["NORDIC EMBER", "SOUTHERN GLOW"]

    def test_what_we_believed_on_the_third(self, queries: LedgerQueries) -> None:
        rows = queries.as_of(system_ts_ms=MARCH_3, valid_ts_ms=MARCH_2)
        assert [row["subject_name"] for row in rows] == ["EMBER STAR", "SOUTHERN GLOW"]

    def test_the_delisted_hull_is_gone_from_later_valid_times(self, queries: LedgerQueries) -> None:
        rows = queries.as_of(system_ts_ms=MARCH_5, valid_ts_ms=MARCH_5)
        assert [row["subject_key"] for row in rows] == ["ofac:90002"]

    def test_but_it_was_still_in_force_before_the_delisting(self, queries: LedgerQueries) -> None:
        # The designation ended in the world on the 4th; asking about the 3rd still returns it,
        # which is the difference between the two axes.
        rows = queries.as_of(system_ts_ms=MARCH_5, valid_ts_ms=MARCH_3)
        assert sorted(row["subject_key"] for row in rows) == ["ofac:90001", "ofac:90002"]

    def test_before_anything_was_known_the_answer_is_empty(self, queries: LedgerQueries) -> None:
        assert queries.as_of(system_ts_ms=MARCH_2 - 1, valid_ts_ms=MARCH_2) == []

    def test_the_answer_carries_its_evidence(self, queries: LedgerQueries) -> None:
        row = queries.as_of(system_ts_ms=MARCH_2, valid_ts_ms=MARCH_2)[0]
        assert len(row["snapshot_hash"]) == 64
        assert row["source"] == "ofac_sdn"
        assert row["licence"]


class TestQuerySubjectHistory:
    """(b) Everything we have ever said about one subject."""

    def test_every_belief_is_returned_oldest_first(self, queries: LedgerQueries) -> None:
        rows = queries.subject_history("ofac:90001")
        assert [row["subject_name"] for row in rows] == [
            "NORDIC EMBER",
            "EMBER STAR",
            "EMBER STAR",
        ]
        assert [row["system_from_ms"] for row in rows] == [MARCH_2, MARCH_3, MARCH_4]

    def test_only_the_last_belief_is_current(self, queries: LedgerQueries) -> None:
        rows = queries.subject_history("ofac:90001")
        assert [row["is_current_belief"] for row in rows] == [False, False, True]

    def test_the_delisting_shows_in_valid_time(self, queries: LedgerQueries) -> None:
        rows = queries.subject_history("ofac:90001")
        assert rows[-1]["valid_to_ms"] == MARCH_4
        assert rows[-1]["is_in_force"] is False
        assert rows[-1]["restatement_reason"] == "DELISTING"

    def test_a_subject_we_have_never_heard_of_has_no_history(self, queries: LedgerQueries) -> None:
        assert queries.subject_history("ofac:00000") == []


class TestQueryChanges:
    """(c) What changed between two system times?"""

    def test_the_first_day_is_all_new(self, queries: LedgerQueries) -> None:
        rows = queries.changes_between(system_from_ms=MARCH_2, system_to_ms=MARCH_3)
        assert {row["change_kind"] for row in rows} == {"NEW"}
        assert len(rows) == 2

    def test_the_second_day_is_an_amendment(self, queries: LedgerQueries) -> None:
        rows = queries.changes_between(system_from_ms=MARCH_3, system_to_ms=MARCH_4)
        assert [(row["subject_key"], row["change_kind"]) for row in rows] == [
            ("ofac:90001", "AMENDED")
        ]

    def test_the_third_day_is_a_delisting(self, queries: LedgerQueries) -> None:
        rows = queries.changes_between(system_from_ms=MARCH_4, system_to_ms=MARCH_5)
        assert [(row["subject_key"], row["change_kind"]) for row in rows] == [
            ("ofac:90001", "DELISTED")
        ]

    def test_consecutive_windows_cover_every_change_exactly_once(
        self, queries: LedgerQueries
    ) -> None:
        # The window is half-open on system time, so running it daily double-counts nothing.
        days = [MARCH_2, MARCH_3, MARCH_4, MARCH_5]
        seen = [
            (row["assertion_id"], row["system_from_ms"])
            for start, end in pairwise(days)
            for row in queries.changes_between(system_from_ms=start, system_to_ms=end)
        ]
        assert len(seen) == len(set(seen)) == len(build_ledger())

    def test_a_window_that_runs_backwards_is_refused(self, queries: LedgerQueries) -> None:
        with pytest.raises(LedgerQueryError, match="forwards"):
            queries.changes_between(system_from_ms=MARCH_4, system_to_ms=MARCH_2)


class TestQueryScreenVessel:
    """(d) Was this hull designated when the event happened, as we knew it then?"""

    def test_a_hull_is_found_by_imo(self, queries: LedgerQueries) -> None:
        rows = queries.screen_vessel(imo=9164263, valid_ts_ms=MARCH_2, system_ts_ms=MARCH_2)
        assert [row["subject_key"] for row in rows] == ["ofac:90001"]
        assert rows[0]["matched_on"] == "IMO"

    def test_an_unknown_hull_is_clean(self, queries: LedgerQueries) -> None:
        assert queries.screen_vessel(imo=9999999, valid_ts_ms=MARCH_2) == []

    def test_screening_needs_an_identifier_not_a_name(self, queries: LedgerQueries) -> None:
        with pytest.raises(LedgerQueryError, match="not a join key"):
            queries.screen_vessel(valid_ts_ms=MARCH_2)

    def test_as_of_the_event_differs_from_as_of_now(self, queries: LedgerQueries) -> None:
        # The payment cleared on the 2nd, when we had not yet heard of this hull.
        ledger = BitemporalLedger()
        ledger.ingest([assertion(**OTHER)], system_ts_ms=MARCH_2)
        ledger.ingest(
            [assertion(**OTHER), assertion(valid_from_ms=MARCH_2, snapshot_hash=SNAPSHOT_B)],
            system_ts_ms=MARCH_4,
        )
        with LedgerQueries() as view:
            view.load(ledger)
            then = view.screen_vessel(imo=9164263, valid_ts_ms=MARCH_2, system_ts_ms=MARCH_2)
            now = view.screen_vessel(imo=9164263, valid_ts_ms=MARCH_2, system_ts_ms=MARCH_5)
            assert then == []
            assert [row["subject_key"] for row in now] == ["ofac:90001"]

    def test_the_lookback_names_what_we_learned_later(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion(**OTHER)], system_ts_ms=MARCH_2)
        ledger.ingest(
            [assertion(**OTHER), assertion(valid_from_ms=MARCH_2, snapshot_hash=SNAPSHOT_B)],
            system_ts_ms=MARCH_4,
        )
        with LedgerQueries() as view:
            view.load(ledger)
            report = view.lookback(
                imo=9164263, valid_ts_ms=MARCH_2, knew_at_ms=MARCH_2, know_at_ms=MARCH_5
            )
            assert report["changed"] is True
            assert report["newly_known"] == ["ofac:90001"]
            assert report["no_longer_asserted"] == []

    def test_a_quiet_lookback_says_nothing_changed(self, queries: LedgerQueries) -> None:
        report = queries.lookback(
            imo=9164264, valid_ts_ms=MARCH_2, knew_at_ms=MARCH_2, know_at_ms=MARCH_5
        )
        assert report["changed"] is False

    def test_an_mmsi_also_screens(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion(imo=None, mmsi=373100100)], system_ts_ms=MARCH_2)
        with LedgerQueries() as view:
            view.load(ledger)
            rows = view.screen_vessel(mmsi=373100100, valid_ts_ms=MARCH_2)
            assert [row["matched_on"] for row in rows] == ["MMSI"]

    def test_screening_with_no_system_time_uses_what_we_know_now(
        self, queries: LedgerQueries
    ) -> None:
        rows = queries.screen_vessel(imo=9164264, valid_ts_ms=MARCH_5)
        assert [row["subject_key"] for row in rows] == ["ofac:90002"]
        assert rows[0]["system_to_ms"] == SENTINEL_END_MS


class TestTheSqlItself:
    """The statements are files, and they stay that way."""

    def test_every_letter_has_a_file(self) -> None:
        for letter in ("a", "b", "c", "d"):
            assert "select" in query_sql(letter).lower()

    def test_an_unknown_letter_is_refused(self) -> None:
        with pytest.raises(LedgerQueryError, match="no such bitemporal query"):
            query_sql("z")

    def test_the_queries_are_parameterised_not_formatted(self) -> None:
        # A query built by string formatting would be injectable and unreviewable.
        for letter in ("a", "b", "c", "d"):
            sql = query_sql(letter)
            assert "$1" in sql
            assert "{" not in sql
            assert "%s" not in sql

    def test_the_sentinel_is_written_out_where_it_is_compared(self) -> None:
        # 9999-12-31 as epoch milliseconds. Spelled in the SQL on purpose: these files are read
        # by people who cannot run Python to find out what the constant is.
        assert str(SENTINEL_END_MS) in query_sql("b")
        assert str(SENTINEL_END_MS) in query_sql("c")

    def test_screening_joins_on_identifiers_only(self) -> None:
        sql = query_sql("d").lower()
        assert "subject_name" not in sql.split("from")[1]
