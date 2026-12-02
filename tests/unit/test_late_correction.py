"""Corrections: new versions, a tamper-evident trail, and nothing overwritten.

Two claims are tested here. First, that correcting a published effect never destroys what was
published — the old version stays readable and the correction says what changed. Second, that the
record of corrections is itself tamper-evident: a chain whose entries can be edited is not an audit
trail, and the bitemporal question "what did we know at system time S" has no honest answer if the
record of what changed can be changed.
"""

from __future__ import annotations

from pathlib import Path

import orjson
import pytest

from tests.factories import T0_MS
from tideline.common.errors import LedgerError, ProofFailure
from tideline.common.timeutil import MS_PER_HOUR, FixedClock, from_epoch_ms
from tideline.streaming.late_correction import (
    CORRECTION_SCHEMA_VERSION,
    GENESIS_HASH,
    Correction,
    CorrectionLog,
    CorrectionReason,
    LateCorrector,
    corrections_digest,
)
from tideline.streaming.sinks import Effect, InMemoryVersionedSink

ALERT = "DARK_GAP"
EFFECT_ID = "a" * 64
SYSTEM_MS = T0_MS + 6 * MS_PER_HOUR


def an_effect(**overrides: object) -> Effect:
    """Return a valid effect with overridable fields."""
    values: dict[str, object] = {
        "effect_id": EFFECT_ID,
        "code": ALERT,
        "subject_key": "mmsi:219000001",
        "event_ts_ms": T0_MS,
        "system_ts_ms": SYSTEM_MS,
    }
    values.update(overrides)
    return Effect(**values)  # type: ignore[arg-type]


@pytest.fixture
def sink() -> InMemoryVersionedSink:
    """An empty sink."""
    return InMemoryVersionedSink()


@pytest.fixture
def corrector(sink: InMemoryVersionedSink) -> LateCorrector:
    """A corrector on a fixed clock, so system times are reproducible."""
    return LateCorrector(sink, clock=FixedClock(from_epoch_ms(SYSTEM_MS)))


class TestPublishing:
    """The first statement about an identity."""

    def test_publishing_assigns_the_first_version(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        receipt = corrector.publish([an_effect()])
        assert receipt.applied == 1
        assert receipt.corrections[0].is_first_statement
        live = sink.current(EFFECT_ID, ALERT)
        assert live is not None
        assert live.version == 1

    def test_the_caller_does_not_choose_the_version(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        # Two callers correcting the same identity must not be able to collide on a version.
        corrector.publish([an_effect(version=99)])
        live = sink.current(EFFECT_ID, ALERT)
        assert live is not None
        assert live.version == 1

    def test_the_system_time_comes_from_the_injected_clock(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect(system_ts_ms=1)])
        live = sink.current(EFFECT_ID, ALERT)
        assert live is not None
        assert live.system_ts_ms == SYSTEM_MS

    def test_publishing_again_adds_a_version(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect(payload={"gap_ms": 1})])
        corrector.publish([an_effect(payload={"gap_ms": 2})])
        assert [effect.version for effect in sink.history(EFFECT_ID, ALERT)] == [1, 2]

    def test_a_re_derivation_that_changed_nothing_is_still_recorded(
        self, corrector: LateCorrector
    ) -> None:
        # "We re-ran this and it came out the same" is a useful statement. Suppressing it would
        # leave a gap in the trail at the moment someone asks whether a re-run changed anything.
        corrector.publish([an_effect(payload={"gap_ms": 1})])
        receipt = corrector.publish([an_effect(payload={"gap_ms": 1})])
        assert receipt.applied == 1
        assert len(receipt.unchanged) == 1
        assert not receipt.corrections[0].changed_content


class TestRevising:
    """Changing something already published."""

    def test_a_revision_supersedes_and_keeps_the_old_version(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect(payload={"gap_ms": 7_200_000})])
        corrector.revise([an_effect(payload={"gap_ms": 3_600_000})])
        history = sink.history(EFFECT_ID, ALERT)
        assert len(history) == 2
        assert history[0].payload == {"gap_ms": 7_200_000}
        assert history[0].superseded
        assert history[1].payload == {"gap_ms": 3_600_000}

    def test_the_correction_names_both_versions_and_both_digests(
        self, corrector: LateCorrector
    ) -> None:
        corrector.publish([an_effect(payload={"gap_ms": 1})])
        receipt = corrector.revise([an_effect(payload={"gap_ms": 2})])
        correction = receipt.corrections[0]
        assert correction.from_version == 1
        assert correction.to_version == 2
        assert correction.from_digest != correction.to_digest
        assert correction.changed_content
        assert correction.reason is CorrectionReason.LATE_ARRIVAL

    def test_revising_something_unpublished_is_refused(self, corrector: LateCorrector) -> None:
        # Quietly turning it into a first publication would hide a caller error that matters:
        # someone believes they are amending a finding that does not exist.
        with pytest.raises(LedgerError, match="never published"):
            corrector.revise([an_effect()])

    def test_a_reason_can_be_given(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        receipt = corrector.revise(
            [an_effect(payload={"v": 2})], reason=CorrectionReason.RULE_CHANGE
        )
        assert receipt.corrections[0].reason is CorrectionReason.RULE_CHANGE


class TestRetracting:
    """Withdrawing a finding."""

    def test_a_retraction_is_a_version_not_a_deletion(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect()])
        corrector.retract(EFFECT_ID, ALERT)
        live = sink.current(EFFECT_ID, ALERT)
        assert live is not None
        assert live.retracted
        assert live.version == 2
        assert len(sink.history(EFFECT_ID, ALERT)) == 2

    def test_a_retracted_effect_leaves_the_active_set(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect()])
        assert len(sink.active_effects()) == 1
        corrector.retract(EFFECT_ID, ALERT)
        assert sink.active_effects() == ()

    def test_the_retraction_is_recorded_with_its_reason(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        receipt = corrector.retract(EFFECT_ID, ALERT, detail={"why": "position arrived in gap"})
        correction = receipt.corrections[0]
        assert correction.reason is CorrectionReason.RETRACTION
        assert correction.reason.withdraws
        assert correction.detail["why"] == "position arrived in gap"

    def test_retracting_something_unpublished_is_refused(self, corrector: LateCorrector) -> None:
        with pytest.raises(LedgerError, match="never published"):
            corrector.retract(EFFECT_ID, ALERT)

    def test_a_retraction_can_carry_its_own_event_time(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect()])
        corrector.retract(EFFECT_ID, ALERT, event_ts_ms=T0_MS + MS_PER_HOUR)
        live = sink.current(EFFECT_ID, ALERT)
        assert live is not None
        assert live.event_ts_ms == T0_MS + MS_PER_HOUR

    def test_a_retraction_can_itself_be_superseded(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.publish([an_effect()])
        corrector.retract(EFFECT_ID, ALERT)
        corrector.revise([an_effect(payload={"reinstated": True})])
        live = sink.current(EFFECT_ID, ALERT)
        assert live is not None
        assert live.version == 3
        assert not live.retracted


class TestRestating:
    """Replacement because the inputs were restated."""

    def test_a_restatement_is_recorded_as_one(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        receipt = corrector.restate([an_effect(payload={"restated": True})])
        assert receipt.corrections[0].reason is CorrectionReason.RESTATEMENT
        assert not receipt.corrections[0].reason.withdraws


class TestLateRows:
    """Corrections that originated in the late lane."""

    def test_the_lateness_is_carried_into_the_detail(self, corrector: LateCorrector) -> None:
        # The control tower needs this to tell a feed that is merely slow from one that is broken.
        effect = an_effect()
        receipt = corrector.apply_late_rows(
            [effect], lateness_by_identity={effect.identity: 900_000}
        )
        detail = receipt.corrections[0].detail
        assert detail["source"] == "late_lane"
        assert detail["lateness_beyond_watermark_ms"] == 900_000

    def test_an_identity_with_no_recorded_lateness_still_applies(
        self, corrector: LateCorrector
    ) -> None:
        receipt = corrector.apply_late_rows([an_effect()], lateness_by_identity={})
        assert receipt.applied == 1
        assert "lateness_beyond_watermark_ms" not in receipt.corrections[0].detail

    def test_many_late_rows_are_versioned_in_sequence(
        self, corrector: LateCorrector, sink: InMemoryVersionedSink
    ) -> None:
        corrector.apply_late_rows([an_effect(payload={"n": 1}), an_effect(payload={"n": 2})])
        assert [effect.version for effect in sink.history(EFFECT_ID, ALERT)] == [1, 2]

    def test_an_empty_batch_is_a_no_op(self, corrector: LateCorrector) -> None:
        receipt = corrector.apply_late_rows([])
        assert receipt.applied == 0
        assert receipt.merge.offered == 0
        assert receipt.log_head == GENESIS_HASH

    def test_the_merge_receipts_are_combined(self, corrector: LateCorrector) -> None:
        receipt = corrector.apply_late_rows(
            [an_effect(payload={"n": 1}), an_effect(effect_id="b" * 64)]
        )
        assert receipt.merge.offered == 2
        assert receipt.merge.unaccounted == 0


class TestCorrectionLog:
    """The hash chain."""

    def test_an_empty_log_reports_the_genesis_hash(self) -> None:
        log = CorrectionLog()
        assert len(log) == 0
        assert log.head is None
        assert log.digest() == GENESIS_HASH

    def test_every_correction_extends_the_chain(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        corrector.revise([an_effect(payload={"v": 2})])
        assert len(corrector.log) == 2
        assert corrector.log.verify() == 2

    def test_each_entry_links_to_its_predecessor(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        corrector.revise([an_effect(payload={"v": 2})])
        entries = corrector.log.entries()
        assert entries[0]["prev_hash"] is None
        assert entries[1]["prev_hash"] == entries[0]["row_hash"]

    def test_an_altered_entry_is_detected(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        corrector.revise([an_effect(payload={"v": 2})])
        entries = corrector.log.entries()
        entries[0]["payload"]["reason"] = str(CorrectionReason.RULE_CHANGE)
        with pytest.raises(ProofFailure, match="has been altered"):
            corrector.log.verify()

    def test_a_removed_entry_is_detected(self, tmp_path: Path) -> None:
        # Deleting the middle of a chain is the attack a plain append-only file cannot survive.
        path = tmp_path / "corrections.jsonl"
        log = CorrectionLog(path)
        corrector = LateCorrector(
            InMemoryVersionedSink(), log=log, clock=FixedClock(from_epoch_ms(SYSTEM_MS))
        )
        for index in range(3):
            corrector.publish([an_effect(payload={"n": index})])
        lines = path.read_bytes().strip().split(b"\n")
        path.write_bytes(b"\n".join([lines[0], lines[2]]) + b"\n")
        with pytest.raises(ProofFailure, match="has been altered"):
            CorrectionLog(path).verify()

    def test_the_log_persists_and_reloads(self, tmp_path: Path) -> None:
        path = tmp_path / "corrections.jsonl"
        corrector = LateCorrector(
            InMemoryVersionedSink(),
            log=CorrectionLog(path),
            clock=FixedClock(from_epoch_ms(SYSTEM_MS)),
        )
        corrector.publish([an_effect()])
        corrector.revise([an_effect(payload={"v": 2})])
        reloaded = CorrectionLog(path)
        assert len(reloaded) == 2
        assert reloaded.verify() == 2
        assert reloaded.head == corrector.log.head

    def test_appending_to_a_reloaded_log_continues_the_chain(self, tmp_path: Path) -> None:
        path = tmp_path / "corrections.jsonl"
        first = LateCorrector(
            InMemoryVersionedSink(),
            log=CorrectionLog(path),
            clock=FixedClock(from_epoch_ms(SYSTEM_MS)),
        )
        first.publish([an_effect()])
        sink = InMemoryVersionedSink(first.sink.live_effects())
        second = LateCorrector(
            sink, log=CorrectionLog(path), clock=FixedClock(from_epoch_ms(SYSTEM_MS))
        )
        second.revise([an_effect(payload={"v": 2})])
        assert CorrectionLog(path).verify() == 2

    def test_a_corrupt_log_line_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "corrections.jsonl"
        path.write_text('{"prev_hash": null\n', encoding="utf-8")
        with pytest.raises(LedgerError, match="could not parse"):
            CorrectionLog(path)

    def test_corrections_can_be_read_back_per_identity(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        corrector.publish([an_effect(effect_id="b" * 64)])
        corrector.revise([an_effect(payload={"v": 2})])
        assert len(corrector.log.for_identity(EFFECT_ID, ALERT)) == 2
        assert len(corrector.log.corrections()) == 3

    def test_blank_lines_in_a_log_file_are_ignored(self, tmp_path: Path) -> None:
        path = tmp_path / "corrections.jsonl"
        corrector = LateCorrector(
            InMemoryVersionedSink(),
            log=CorrectionLog(path),
            clock=FixedClock(from_epoch_ms(SYSTEM_MS)),
        )
        corrector.publish([an_effect()])
        with path.open("ab") as handle:
            handle.write(b"\n")
        assert len(CorrectionLog(path)) == 1


class TestCorrectionRow:
    """What a correction looks like on disk and in an evidence pack."""

    def test_a_correction_round_trips(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        receipt = corrector.revise([an_effect(payload={"v": 2})], detail={"note": "late"})
        original = receipt.corrections[0]
        restored = Correction.from_row(original.to_row())
        assert restored == original

    def test_the_row_records_the_schema_version(self, corrector: LateCorrector) -> None:
        receipt = corrector.publish([an_effect()])
        assert receipt.corrections[0].to_row()["correction_schema_version"] == (
            CORRECTION_SCHEMA_VERSION
        )

    def test_the_row_is_json_serialisable(self, corrector: LateCorrector) -> None:
        receipt = corrector.publish([an_effect()])
        assert orjson.loads(orjson.dumps(receipt.corrections[0].to_row()))

    def test_the_digest_covers_the_whole_set(self, corrector: LateCorrector) -> None:
        receipt = corrector.publish([an_effect()])
        assert corrections_digest(receipt.corrections) != corrections_digest(())


class TestVerification:
    """The two properties a corrector guarantees, checked together."""

    def test_a_clean_corrector_verifies(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        corrector.revise([an_effect(payload={"v": 2})])
        corrector.retract(EFFECT_ID, ALERT)
        assert corrector.verify() == 3

    def test_verification_fails_when_the_log_is_altered(self, corrector: LateCorrector) -> None:
        corrector.publish([an_effect()])
        corrector.log.entries()[0]["payload"]["to_version"] = 99
        with pytest.raises(ProofFailure):
            corrector.verify()
