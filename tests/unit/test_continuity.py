"""Module 8: the continuity proof on both axes (feature M4).

A ledger that is merely append-only can still be wrong, and the ways it goes wrong are quiet: a
one-millisecond gap between two beliefs, two open rows for one subject, a restatement pointing at
a row somebody deleted. None of those break a screening query - they just make its answer
arbitrary.

So the proof is tested the way a proof has to be: first that it passes on ledgers built the proper
way, and then that it *fails* on each specific corruption, one test per failure mode. A continuity
check that cannot fail is not a check.
"""

from __future__ import annotations

import pytest

from tests.unit.test_bitemporal import (
    MARCH_2,
    MARCH_3,
    MARCH_4,
    MARCH_5,
    SNAPSHOT_B,
    assertion,
)
from tideline.common.errors import ProofFailure
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.bitemporal import BitemporalLedger
from tideline.ledger.continuity import ViolationKind, check_continuity
from tideline.reference.sanctions.models import ListId, RestatementReason

pytestmark = pytest.mark.unit


def lived_history() -> BitemporalLedger:
    """A hull listed, renamed, then delisted: three beliefs, properly made."""
    ledger = BitemporalLedger()
    ledger.ingest([assertion()], system_ts_ms=MARCH_2)
    ledger.ingest([assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B)], system_ts_ms=MARCH_3)
    ledger.ingest([], system_ts_ms=MARCH_4, list_id=ListId.OFAC_SDN)
    return ledger


class TestAProperLedger:
    """What must hold for a ledger nobody has tampered with."""

    def test_a_lived_history_is_continuous(self) -> None:
        report = check_continuity(lived_history().rows())
        assert report.is_continuous
        assert report.rows_checked == 3
        assert report.identities == 1
        report.assert_continuous()

    def test_an_empty_ledger_is_continuous(self) -> None:
        report = check_continuity([])
        assert report.is_continuous
        assert report.to_row()["rows_checked"] == 0

    def test_several_subjects_are_checked_independently(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest(
            [assertion(), assertion(subject="ofac:90002", imo=9164264)], system_ts_ms=MARCH_2
        )
        report = check_continuity(ledger.rows())
        assert report.identities == 2
        assert report.is_continuous

    def test_one_subject_on_two_lists_is_two_identities(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        ledger.ingest(
            [assertion(list_id=ListId.UN_SANCTIONS, subject="un:900002")], system_ts_ms=MARCH_2
        )
        assert check_continuity(ledger.rows()).identities == 2


class TestEachFailureMode:
    """Every corruption the proof exists to catch, caught."""

    def test_a_gap_between_beliefs_is_reported(self) -> None:
        rows = list(lived_history().rows())
        # Close the first belief a millisecond early: for that millisecond the ledger believes
        # nothing, which is never true - it believed the previous thing.
        rows[0] = rows[0].model_copy(update={"system_to_ms": rows[0].system_to_ms - 1})
        report = check_continuity(rows)
        assert not report.is_continuous
        assert report.of_kind(ViolationKind.SYSTEM_GAP)
        with pytest.raises(ProofFailure, match="not continuous"):
            report.assert_continuous()

    def test_two_overlapping_beliefs_are_reported(self) -> None:
        rows = list(lived_history().rows())
        rows[0] = rows[0].model_copy(update={"system_to_ms": rows[0].system_to_ms + 1})
        report = check_continuity(rows)
        assert report.of_kind(ViolationKind.SYSTEM_OVERLAP)

    def test_two_open_beliefs_are_reported(self) -> None:
        rows = list(lived_history().rows())
        rows[0] = rows[0].model_copy(update={"system_to_ms": SENTINEL_END_MS})
        report = check_continuity(rows)
        assert report.of_kind(ViolationKind.MULTIPLE_OPEN)
        assert report.of_kind(ViolationKind.VALID_OVERLAP)

    def test_a_restatement_pointing_nowhere_is_reported(self) -> None:
        rows = list(lived_history().rows())
        rows[1] = rows[1].model_copy(update={"restates_assertion_id": "f" * 32})
        report = check_continuity(rows)
        violation = report.of_kind(ViolationKind.DANGLING_RESTATEMENT)[0]
        assert violation.second_assertion_id == "f" * 32

    def test_a_restatement_that_is_not_adjacent_is_reported(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        rows = list(ledger.rows())
        first = rows[0]
        # A second belief that claims to restate the first but opens a day after it closed.
        rows[0] = first.model_copy(update={"system_to_ms": MARCH_3})
        rows.append(
            assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B).model_copy(
                update={
                    "system_from_ms": MARCH_5,
                    "restates_assertion_id": first.assertion_id,
                    "restatement_reason": RestatementReason.AMENDMENT,
                }
            )
        )
        report = check_continuity(rows)
        assert report.of_kind(ViolationKind.RESTATEMENT_NOT_ADJACENT)
        assert report.of_kind(ViolationKind.SYSTEM_GAP)

    def test_a_deleted_row_shows_up_as_a_gap(self) -> None:
        # The corruption that matters most: somebody removes the inconvenient middle belief.
        rows = [row for index, row in enumerate(lived_history().rows()) if index != 1]
        report = check_continuity(rows)
        assert not report.is_continuous
        assert report.of_kind(ViolationKind.SYSTEM_GAP) or report.of_kind(
            ViolationKind.DANGLING_RESTATEMENT
        )

    def test_validity_running_backwards_is_reported(self) -> None:
        rows = list(lived_history().rows())
        rows[0] = rows[0].model_construct(
            **{**rows[0].model_dump(), "valid_to_ms": rows[0].valid_from_ms - 1}
        )
        report = check_continuity(rows)
        assert report.of_kind(ViolationKind.VALID_BACKWARDS)


class TestTheReport:
    """What the proof tells whoever has to fix it."""

    def test_a_violation_names_the_subject_and_both_rows(self) -> None:
        rows = list(lived_history().rows())
        rows[0] = rows[0].model_copy(update={"system_to_ms": rows[0].system_to_ms - 1})
        violation = check_continuity(rows).violations[0]
        row = violation.to_row()
        assert row["subject_key"] == "ofac:90001"
        assert row["list_id"] == "ofac_sdn"
        assert row["first_assertion_id"]
        assert row["second_assertion_id"]
        assert str(MARCH_3 - 1) in row["detail"]

    def test_the_receipt_says_how_much_was_checked(self) -> None:
        report = check_continuity(lived_history().rows())
        assert report.to_row() == {
            "rows_checked": 3,
            "identities": 1,
            "violations": 0,
            "continuous": True,
        }
