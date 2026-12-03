"""Module 8: what a publication would change, before it changes anything (feature M4).

The plan is the reviewable form of an ingest: a compliance desk reads "four new, one amended, two
delisted" and approves it, and the oracle recomputes the same comparison independently. Both uses
need the comparison to be pure - current beliefs in, changes out - so that is what is tested here,
separately from the ledger that applies it.
"""

from __future__ import annotations

import pytest

from tests.unit.test_bitemporal import MARCH_2, MARCH_3, SNAPSHOT_B, assertion
from tideline.ledger.bitemporal import BitemporalLedger
from tideline.ledger.restatement import ChangeKind, plan_changes
from tideline.reference.sanctions.models import ListId, RestatementReason

pytestmark = pytest.mark.unit


class TestPlan:
    """The comparison itself."""

    def test_a_subject_we_have_never_seen_is_new(self) -> None:
        plan = plan_changes({}, [assertion()], list_id=ListId.OFAC_SDN)
        assert [change.kind for change in plan.changes] == [ChangeKind.NEW]
        assert plan.changed == 1
        assert not plan.is_quiet

    def test_the_same_designation_again_is_unchanged(self) -> None:
        current = {assertion().identity: assertion()}
        plan = plan_changes(current, [assertion(snapshot_hash=SNAPSHOT_B)], list_id=ListId.OFAC_SDN)
        assert [change.kind for change in plan.changes] == [ChangeKind.UNCHANGED]
        assert plan.is_quiet

    def test_a_changed_designation_is_an_amendment(self) -> None:
        current = {assertion().identity: assertion()}
        renamed = assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B)
        plan = plan_changes(current, [renamed], list_id=ListId.OFAC_SDN)
        change = plan.changes[0]
        assert change.kind is ChangeKind.AMENDED
        assert change.reason is RestatementReason.AMENDMENT
        assert change.live is not None
        assert change.incoming is renamed

    def test_a_subject_that_dropped_out_is_delisted(self) -> None:
        current = {assertion().identity: assertion()}
        plan = plan_changes(current, [], list_id=ListId.OFAC_SDN)
        assert [change.kind for change in plan.changes] == [ChangeKind.DELISTED]
        assert plan.changes[0].reason is RestatementReason.DELISTING

    def test_a_partial_feed_never_delists(self) -> None:
        current = {assertion().identity: assertion()}
        plan = plan_changes(current, [], list_id=ListId.OFAC_SDN, close_absent=False)
        assert plan.changes == ()
        assert plan.is_quiet

    def test_another_list_s_subjects_are_left_alone(self) -> None:
        other = assertion(list_id=ListId.UN_SANCTIONS, subject="un:900002")
        current = {assertion().identity: assertion(), other.identity: other}
        plan = plan_changes(current, [], list_id=ListId.OFAC_SDN)
        assert [change.identity[0] for change in plan.changes] == ["ofac_sdn"]

    def test_an_already_delisted_subject_is_not_delisted_twice(self) -> None:
        ended = assertion(valid_to_ms=MARCH_3)
        plan = plan_changes({ended.identity: ended}, [], list_id=ListId.OFAC_SDN)
        assert plan.changes == ()

    def test_one_change_per_offered_assertion(self) -> None:
        offered = [assertion(), assertion(subject="ofac:90002", imo=9164264)]
        plan = plan_changes({}, offered, list_id=ListId.OFAC_SDN)
        assert len(plan.changes) == len(offered)
        assert plan.counts()["NEW"] == 2


class TestPresentation:
    """What a reviewer sees."""

    def test_the_plan_reads_the_same_every_time(self) -> None:
        offered = [assertion(subject="ofac:90002", imo=9164264), assertion()]
        first = plan_changes({}, offered, list_id=ListId.OFAC_SDN).to_rows()
        second = plan_changes({}, list(reversed(offered)), list_id=ListId.OFAC_SDN).to_rows()
        assert first == second

    def test_a_change_describes_itself_in_one_line(self) -> None:
        plan = plan_changes({}, [assertion()], list_id=ListId.OFAC_SDN)
        line = plan.changes[0].describe()
        assert "NEW" in line
        assert "NORDIC EMBER" in line
        assert "ofac:90001" in line

    def test_the_summary_names_every_kind(self) -> None:
        summary = plan_changes({}, [assertion()], list_id=ListId.OFAC_SDN).describe()
        for kind in ChangeKind:
            assert str(kind).lower() in summary

    def test_a_row_carries_the_imo_for_a_hull(self) -> None:
        row = plan_changes({}, [assertion()], list_id=ListId.OFAC_SDN).to_rows()[0]
        assert row["imo"] == 9164263
        assert row["subject_key"] == "ofac:90001"


class TestAgainstTheLedger:
    """The plan and the ingest must agree."""

    def test_the_plan_predicts_what_the_ingest_does(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        incoming = [
            assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B),
            assertion(subject="ofac:90002", imo=9164264, snapshot_hash=SNAPSHOT_B),
        ]
        plan = ledger.plan(incoming, list_id=ListId.OFAC_SDN)
        receipt = ledger.ingest(incoming, system_ts_ms=MARCH_3)
        assert plan.counts()["AMENDED"] == len(receipt.restated)
        assert plan.counts()["NEW"] == len(receipt.inserted)
        assert plan.counts()["DELISTED"] == len(receipt.delisted)
        assert plan.counts()["UNCHANGED"] == len(receipt.unchanged)

    def test_planning_changes_nothing(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        before = [row.to_row() for row in ledger.rows()]
        ledger.plan([], list_id=ListId.OFAC_SDN)
        assert [row.to_row() for row in ledger.rows()] == before
