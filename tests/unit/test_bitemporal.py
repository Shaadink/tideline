"""Module 8: the bitemporal ledger (feature M4, architecture rule 2).

The claim being tested is narrow and absolute: **the answer we gave yesterday is still
retrievable today**. Everything else here - restatement, delisting, conservation - exists to keep
that true while the world changes.

The failure mode these tests are written against is the comfortable one: a ledger that updates a
row in place looks correct in every "is this vessel sanctioned" test and is worthless the first
time a regulator asks what we knew in March.
"""

from __future__ import annotations

import pytest

from tideline.common.errors import LicenceError, ProofFailure
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.bitemporal import BitemporalLedger, IngestReceipt, LedgerConflict
from tideline.ledger.continuity import check_continuity
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    RestatementReason,
    SanctionsAssertion,
    SubjectType,
    assertion_id,
)

pytestmark = pytest.mark.unit

DAY_MS = 86_400_000
#: 2026-03-02T00:00:00Z, and the days after it.
MARCH_2 = 1_772_409_600_000
MARCH_3 = MARCH_2 + DAY_MS
MARCH_4 = MARCH_2 + 2 * DAY_MS
MARCH_5 = MARCH_2 + 3 * DAY_MS

SNAPSHOT_A = "a" * 64
SNAPSHOT_B = "b" * 64


def assertion(
    *,
    subject: str = "ofac:90001",
    programme: str = "SYNTHETIC-EO00001",
    name: str = "NORDIC EMBER",
    imo: int | None = 9164263,
    mmsi: int | None = None,
    valid_from_ms: int = MARCH_2,
    valid_to_ms: int = SENTINEL_END_MS,
    system_from_ms: int = MARCH_2,
    snapshot_hash: str = SNAPSHOT_A,
    list_id: ListId = ListId.OFAC_SDN,
    measure: Measure = Measure.VESSEL_BLOCKING,
    aliases: tuple[str, ...] = (),
) -> SanctionsAssertion:
    """One assertion, with only what a test is about spelled out."""
    return SanctionsAssertion(
        assertion_id=assertion_id(
            list_id=str(list_id),
            subject_key=subject,
            programme=programme,
            valid_from_ms=valid_from_ms,
            snapshot_hash=snapshot_hash,
        ),
        list_id=list_id,
        snapshot_hash=snapshot_hash,
        subject_key=subject,
        subject_type=SubjectType.VESSEL,
        subject_name=name,
        subject_aliases=aliases,
        imo=imo,
        mmsi=mmsi,
        programme=programme,
        measure=measure,
        valid_from_ms=valid_from_ms,
        valid_to_ms=valid_to_ms,
        system_from_ms=system_from_ms,
        source=str(list_id),
        source_fidelity=SourceFidelity.SYNTHETIC,
        licence="us-public-domain",
    )


class TestAssertionModel:
    """The row itself, before any ledger touches it."""

    def test_both_axes_must_run_forwards(self) -> None:
        with pytest.raises(ValueError, match="valid time ends before it starts"):
            assertion(valid_to_ms=MARCH_2 - 1)
        with pytest.raises(ValueError, match="system time ends before it starts"):
            assertion(system_from_ms=SENTINEL_END_MS)

    def test_an_unregistered_source_is_refused(self) -> None:
        # Architecture rule 10: a row with no licence registration has no provenance, so it
        # cannot be built at all.
        fields = {**assertion().model_dump(), "source": "a-list-nobody-registered"}
        with pytest.raises(LicenceError, match="unregistered source"):
            SanctionsAssertion.model_validate(fields)

    def test_the_identity_excludes_both_system_times(self) -> None:
        # Re-ingesting the same publication must be a duplicate, not a new fact.
        first = assertion(system_from_ms=MARCH_2)
        second = assertion(system_from_ms=MARCH_5)
        assert first.assertion_id == second.assertion_id

    def test_a_different_publication_is_a_different_assertion(self) -> None:
        assert assertion(snapshot_hash=SNAPSHOT_A).assertion_id != (
            assertion(snapshot_hash=SNAPSHOT_B).assertion_id
        )

    def test_substance_ignores_the_bookkeeping(self) -> None:
        # Two publications that say the same thing must compare equal, or every daily ingest
        # would look like a change.
        assert assertion(snapshot_hash=SNAPSHOT_A).substance() == (
            assertion(snapshot_hash=SNAPSHOT_B, system_from_ms=MARCH_4).substance()
        )

    def test_a_name_is_never_a_join_key(self) -> None:
        assert assertion(imo=9164263, mmsi=373100100).vessel_keys() == (
            "imo:9164263",
            "mmsi:373100100",
        )
        assert assertion(imo=None, mmsi=None).vessel_keys() == ()

    def test_a_vessel_cannot_carry_a_date_of_birth(self) -> None:
        # Personal data on a hull is a privacy incident waiting for a field to be mis-mapped.
        fields = {**assertion().model_dump(), "date_of_birth": "1972-03-14"}
        with pytest.raises(ValueError, match="only meaningful for a PERSON"):
            SanctionsAssertion.model_validate(fields)


class TestIngest:
    """Applying one publication."""

    def test_a_first_publication_inserts(self) -> None:
        ledger = BitemporalLedger()
        receipt = ledger.ingest([assertion()], system_ts_ms=MARCH_2, snapshot_hash=SNAPSHOT_A)
        assert len(receipt.inserted) == 1
        assert receipt.unaccounted == 0
        assert len(ledger.current()) == 1
        assert ledger.current()[0].is_current_belief

    def test_the_same_publication_again_changes_nothing(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        receipt = ledger.ingest([assertion()], system_ts_ms=MARCH_3)
        assert len(receipt.unchanged) == 1
        assert receipt.changed == 0
        assert len(ledger) == 1

    def test_a_changed_designation_closes_the_old_belief(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        renamed = assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B)
        receipt = ledger.ingest([renamed], system_ts_ms=MARCH_3)

        assert len(receipt.restated) == 1
        assert len(ledger) == 2
        current = ledger.current()
        assert len(current) == 1
        assert current[0].subject_name == "EMBER STAR"
        assert current[0].restates_assertion_id == assertion().assertion_id
        assert current[0].restatement_reason is RestatementReason.AMENDMENT
        # The old belief is still there, closed exactly when the new one opened.
        closed = next(row for row in ledger.rows() if not row.is_current_belief)
        assert closed.subject_name == "NORDIC EMBER"
        assert closed.system_to_ms == MARCH_3

    def test_a_subject_that_drops_out_is_delisted(self) -> None:
        # A sanctions list is published whole, so absence is a statement - unlike a detection
        # window, where absence only means the evidence moved on.
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        receipt = ledger.ingest([], system_ts_ms=MARCH_3, list_id=ListId.OFAC_SDN)
        assert len(receipt.delisted) == 1
        assert ledger.current()[0].valid_to_ms == MARCH_3
        assert ledger.current()[0].restatement_reason is RestatementReason.DELISTING
        assert ledger.in_force(at_ms=MARCH_2)
        assert ledger.in_force(at_ms=MARCH_4) == ()

    def test_a_partial_feed_delists_nothing(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        receipt = ledger.ingest(
            [], system_ts_ms=MARCH_3, list_id=ListId.OFAC_SDN, close_absent=False
        )
        assert receipt.delisted == ()
        assert ledger.current()[0].is_in_force

    def test_one_list_cannot_delist_another(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        ledger.ingest(
            [assertion(list_id=ListId.UN_SANCTIONS, subject="un:900002")],
            system_ts_ms=MARCH_3,
        )
        receipt = ledger.ingest([], system_ts_ms=MARCH_4, list_id=ListId.UN_SANCTIONS)
        assert len(receipt.delisted) == 1
        ofac = ledger.current_for((str(ListId.OFAC_SDN), "ofac:90001", "SYNTHETIC-EO00001"))
        assert ofac is not None
        assert ofac.is_in_force

    def test_a_publication_cannot_mix_lists(self) -> None:
        ledger = BitemporalLedger()
        with pytest.raises(LedgerConflict, match="two lists"):
            ledger.ingest(
                [assertion(), assertion(list_id=ListId.EU_SANCTIONS, subject="eu:900001")],
                system_ts_ms=MARCH_2,
            )

    def test_an_empty_publication_must_name_its_list(self) -> None:
        with pytest.raises(LedgerConflict, match="must name its list"):
            BitemporalLedger().ingest([], system_ts_ms=MARCH_2)

    def test_system_time_cannot_move_backwards(self) -> None:
        # Recording that we knew something before we did would make every as-of answer a lie.
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_3)
        with pytest.raises(LedgerConflict, match="backwards"):
            ledger.ingest([assertion(snapshot_hash=SNAPSHOT_B)], system_ts_ms=MARCH_2)

    def test_the_receipt_accounts_for_every_assertion(self) -> None:
        ledger = BitemporalLedger()
        receipt = ledger.ingest(
            [assertion(), assertion(subject="ofac:90002", imo=9164264)], system_ts_ms=MARCH_2
        )
        assert receipt.offered == 2
        assert receipt.accounted == 2
        assert receipt.to_row()["inserted"] == 2

    def test_a_receipt_that_does_not_add_up_is_refused(self) -> None:
        with pytest.raises(ProofFailure, match="did not account"):
            IngestReceipt(
                list_id=ListId.OFAC_SDN, snapshot_hash=SNAPSHOT_A, system_ts_ms=MARCH_2, offered=3
            ).assert_conserved()


class TestRestateAndDelist:
    """Corrections that do not come from a publication."""

    def test_an_explicit_restatement_is_recorded_with_its_reason(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        corrected = ledger.restate(
            assertion(name="NORDIC EMBER (CORRECTED)", snapshot_hash=SNAPSHOT_B),
            system_ts_ms=MARCH_3,
            reason=RestatementReason.PUBLISHER_CORRECTION,
        )
        assert corrected.restatement_reason is RestatementReason.PUBLISHER_CORRECTION
        assert len(ledger.current()) == 1
        assert len(ledger) == 2

    def test_restating_what_was_never_published_is_refused(self) -> None:
        with pytest.raises(LedgerConflict, match="nothing to restate"):
            BitemporalLedger().restate(
                assertion(), system_ts_ms=MARCH_2, reason=RestatementReason.INGEST_ERROR
            )

    def test_a_delisting_ends_valid_time_and_keeps_the_history(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        ledger.delist(
            (str(ListId.OFAC_SDN), "ofac:90001", "SYNTHETIC-EO00001"), system_ts_ms=MARCH_4
        )
        assert ledger.in_force(at_ms=MARCH_3)
        assert ledger.in_force(at_ms=MARCH_5) == ()
        assert len(ledger) == 2

    def test_a_delisting_cannot_precede_the_listing(self) -> None:
        ledger = BitemporalLedger()
        ledger.ingest([assertion(valid_from_ms=MARCH_3)], system_ts_ms=MARCH_3)
        with pytest.raises(LedgerConflict, match="cannot precede"):
            ledger.delist(
                (str(ListId.OFAC_SDN), "ofac:90001", "SYNTHETIC-EO00001"),
                system_ts_ms=MARCH_4,
                valid_to_ms=MARCH_2,
            )

    def test_delisting_nothing_is_refused(self) -> None:
        with pytest.raises(LedgerConflict, match="nothing to delist"):
            BitemporalLedger().delist(("ofac_sdn", "ofac:90001", "P"), system_ts_ms=MARCH_2)


class TestWhatWeKnewWhen:
    """The question the whole module exists to answer."""

    def _ledger(self) -> BitemporalLedger:
        """A hull listed on the 2nd, renamed on the 3rd, delisted on the 4th."""
        ledger = BitemporalLedger()
        ledger.ingest([assertion()], system_ts_ms=MARCH_2)
        ledger.ingest(
            [assertion(name="EMBER STAR", snapshot_hash=SNAPSHOT_B)], system_ts_ms=MARCH_3
        )
        ledger.ingest([], system_ts_ms=MARCH_4, list_id=ListId.OFAC_SDN)
        return ledger

    def test_yesterday_s_answer_is_still_retrievable(self) -> None:
        ledger = self._ledger()
        believed_on_the_2nd = [
            row for row in ledger.rows() if row.system_from_ms <= MARCH_2 < row.system_to_ms
        ]
        assert [row.subject_name for row in believed_on_the_2nd] == ["NORDIC EMBER"]
        believed_on_the_3rd = [
            row for row in ledger.rows() if row.system_from_ms <= MARCH_3 < row.system_to_ms
        ]
        assert [row.subject_name for row in believed_on_the_3rd] == ["EMBER STAR"]

    def test_nothing_is_ever_overwritten(self) -> None:
        ledger = self._ledger()
        assert len(ledger) == 3
        assert len([row for row in ledger.rows() if row.is_current_belief]) == 1

    def test_the_history_is_continuous_on_both_axes(self) -> None:
        check_continuity(self._ledger().rows()).assert_continuous()

    def test_rows_are_returned_in_a_deterministic_order(self) -> None:
        ledger = self._ledger()
        assert [row.system_from_ms for row in ledger.rows()] == sorted(
            row.system_from_ms for row in ledger.rows()
        )
