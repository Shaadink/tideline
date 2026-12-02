"""Tests for the Gold publisher: what Gold asserts, and how it takes it back.

The publisher is where a finding becomes a published claim, so the cases that matter are the ones
where the claim has to change: a provisional window confirmed, a confirmed window closed, and -
the one that needs this module to exist at all - a window disproved by data that arrived after the
processor had already moved on.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS, envelope, silver_rows
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE, FixedClock, from_epoch_ms
from tideline.streaming.jobs import (
    DARK_GAP_CODE,
    DarkWindow,
    GoldPublisher,
    PublishReceipt,
    dark_gap_identity,
    snapshot,
    window_start_of,
)
from tideline.streaming.late_correction import CorrectionReason, LateCorrector
from tideline.streaming.sinks import InMemoryVersionedSink
from tideline.streaming.vessel_processor import VesselEvent, VesselEventKind, vessel_event_key

pytestmark = pytest.mark.unit

VESSEL = "mmsi:219000001"
MMSI = 219000001
THRESHOLD_MS = 2 * MS_PER_HOUR
START_MS = T0_MS + 10 * MS_PER_MINUTE


def publisher() -> GoldPublisher:
    """Return a publisher over a fresh in-memory sink and a frozen clock."""
    return GoldPublisher(
        LateCorrector(InMemoryVersionedSink(), clock=FixedClock(from_epoch_ms(T0_MS)))
    )


def silence(
    kind: VesselEventKind,
    *,
    window_start_ms: int = START_MS,
    event_ts_ms: int | None = None,
    gap_ms: int | None = None,
    threshold_ms: int = THRESHOLD_MS,
    was_confirmed: bool = False,
) -> VesselEvent:
    """Return a silence event of the shape the processor emits for *kind*."""
    if kind in (VesselEventKind.SILENCE_OPENED, VesselEventKind.SILENCE_CONFIRMED):
        gap = threshold_ms if gap_ms is None else gap_ms
        stamped = window_start_ms + threshold_ms if event_ts_ms is None else event_ts_ms
        context = {
            "provisional": kind is VesselEventKind.SILENCE_OPENED,
            "last_position_ts_ms": window_start_ms,
        }
    else:
        stamped = window_start_ms + 3 * MS_PER_HOUR if event_ts_ms is None else event_ts_ms
        gap = (stamped - window_start_ms) if gap_ms is None else gap_ms
        context = {"was_confirmed": was_confirmed}
    return VesselEvent(
        event_key=vessel_event_key(
            vessel_key=VESSEL, kind=kind, window_start_ms=window_start_ms, window_end_ms=stamped
        ),
        kind=kind,
        vessel_key=VESSEL,
        mmsi=MMSI,
        event_ts_ms=stamped,
        watermark_ms=stamped,
        gap_ms=gap,
        threshold_ms=threshold_ms,
        context=context,
    )


class TestWindowStart:
    """Reconstructing which window an event is about."""

    def test_an_opened_event_states_its_window_start(self) -> None:
        assert window_start_of(silence(VesselEventKind.SILENCE_OPENED)) == START_MS

    def test_a_confirmed_event_states_its_window_start(self) -> None:
        # A confirmation is stamped at start + threshold + L while carrying a gap of one
        # threshold, so subtracting the gap from the event time lands fifteen minutes late. Taking
        # the start from the context instead is the only correct reading, and getting this wrong
        # published a second, phantom window for every gap.
        confirmed = silence(
            VesselEventKind.SILENCE_CONFIRMED,
            event_ts_ms=START_MS + THRESHOLD_MS + 15 * MS_PER_MINUTE,
        )
        assert window_start_of(confirmed) == START_MS

    def test_a_closed_event_reconstructs_its_window_start_from_the_gap(self) -> None:
        closed = silence(VesselEventKind.SILENCE_CLOSED)
        assert window_start_of(closed) == START_MS

    def test_a_position_event_is_about_no_window(self) -> None:
        position = VesselEvent(
            event_key="k",
            kind=VesselEventKind.POSITION,
            vessel_key=VESSEL,
            mmsi=MMSI,
            event_ts_ms=T0_MS,
            watermark_ms=T0_MS,
        )
        assert window_start_of(position) is None

    def test_identity_is_the_window_start_not_its_end(self) -> None:
        # The end moves when the hull comes back and again when late data shortens the window; an
        # identity that moved with it would publish a second finding instead of correcting one.
        first = dark_gap_identity(vessel_key=VESSEL, window_start_ms=START_MS)
        assert first == dark_gap_identity(vessel_key=VESSEL, window_start_ms=START_MS)
        assert first != dark_gap_identity(vessel_key=VESSEL, window_start_ms=START_MS + 1)
        assert len(first) == 64


class TestPublishing:
    """The ordinary lifecycle of one dark window."""

    def test_opening_publishes_a_provisional_window(self) -> None:
        gold = publisher()
        receipt = gold.apply_events([silence(VesselEventKind.SILENCE_OPENED)])
        assert receipt.published and not receipt.revised
        receipt.assert_conserved()
        window = gold.live_windows()[0]
        assert window.window_start_ms == START_MS
        assert window.window_end_ms is None
        assert window.confirmed is False

    def test_confirming_revises_the_same_identity(self) -> None:
        gold = publisher()
        gold.apply_events([silence(VesselEventKind.SILENCE_OPENED)])
        receipt = gold.apply_events([silence(VesselEventKind.SILENCE_CONFIRMED)])
        assert receipt.revised and not receipt.published
        assert len(gold.live_windows()) == 1
        assert gold.live_windows()[0].confirmed is True
        assert gold.sink.current_version(gold.live_windows()[0].effect_id, DARK_GAP_CODE) == 2

    def test_closing_sets_the_window_end(self) -> None:
        gold = publisher()
        gold.apply_events(
            [
                silence(VesselEventKind.SILENCE_OPENED),
                silence(VesselEventKind.SILENCE_CONFIRMED),
                silence(VesselEventKind.SILENCE_CLOSED, was_confirmed=True),
            ]
        )
        window = gold.live_windows()[0]
        assert window.window_end_ms == START_MS + 3 * MS_PER_HOUR
        assert window.gap_ms == 3 * MS_PER_HOUR
        assert len(gold.windows()) == 1

    def test_retracting_leaves_no_live_window(self) -> None:
        gold = publisher()
        gold.apply_events([silence(VesselEventKind.SILENCE_OPENED)])
        receipt = gold.apply_events([silence(VesselEventKind.SILENCE_RETRACTED)])
        assert receipt.retracted
        assert gold.live_windows() == ()
        assert len(gold.windows()) == 1
        assert gold.windows()[0].retracted is True

    def test_a_closure_shorter_than_the_threshold_is_withdrawn(self) -> None:
        # The hull came back sooner than the published finding claimed, which can only happen when
        # data arrived out of order. Publishing a shorter window would assert a silence that never
        # reached the threshold.
        gold = publisher()
        gold.apply_events(
            [silence(VesselEventKind.SILENCE_OPENED), silence(VesselEventKind.SILENCE_CONFIRMED)]
        )
        receipt = gold.apply_events(
            [
                silence(
                    VesselEventKind.SILENCE_CLOSED,
                    event_ts_ms=START_MS + 30 * MS_PER_MINUTE,
                    was_confirmed=True,
                )
            ]
        )
        assert receipt.retracted
        assert gold.live_windows() == ()

    def test_position_events_are_ignored(self) -> None:
        gold = publisher()
        events = [
            VesselEvent(
                event_key=f"k{index}",
                kind=VesselEventKind.POSITION,
                vessel_key=VESSEL,
                mmsi=MMSI,
                event_ts_ms=T0_MS + index,
                watermark_ms=T0_MS,
            )
            for index in range(5)
        ]
        receipt = gold.apply_events(events)
        assert receipt.ignored == 5
        assert receipt.changed == 0
        receipt.assert_conserved()
        assert gold.windows() == ()

    def test_retracting_an_unknown_window_changes_nothing(self) -> None:
        gold = publisher()
        receipt = gold.apply_events([silence(VesselEventKind.SILENCE_RETRACTED)])
        assert receipt.ignored == 1
        assert gold.windows() == ()

    def test_retracting_twice_adds_no_second_version(self) -> None:
        gold = publisher()
        gold.apply_events(
            [silence(VesselEventKind.SILENCE_OPENED), silence(VesselEventKind.SILENCE_RETRACTED)]
        )
        versions = len(gold.corrector.log)
        gold.apply_events([silence(VesselEventKind.SILENCE_RETRACTED)])
        assert len(gold.corrector.log) == versions

    def test_a_late_statement_is_recorded_as_a_late_correction(self) -> None:
        gold = publisher()
        gold.apply_events([silence(VesselEventKind.SILENCE_OPENED)], late=True)
        correction = gold.corrector.log.corrections()[0]
        assert correction.reason is CorrectionReason.LATE_ARRIVAL
        assert correction.detail["source"] == "late_lane"


class TestLateCorrection:
    """A position that arrives after the window was published."""

    def closed_window(self) -> GoldPublisher:
        """Return a publisher holding one confirmed, closed three-hour window."""
        gold = publisher()
        gold.apply_events(
            [
                silence(VesselEventKind.SILENCE_OPENED),
                silence(VesselEventKind.SILENCE_CONFIRMED),
                silence(VesselEventKind.SILENCE_CLOSED, was_confirmed=True),
            ]
        )
        return gold

    def late_row(self, *, minutes_after_start: float):
        """Return one Silver row for this hull at *minutes_after_start* into the window."""
        return silver_rows(
            [
                envelope(
                    mmsi=MMSI,
                    event_ts_ms=START_MS + int(minutes_after_start * MS_PER_MINUTE),
                    lat=55.0,
                    lon=12.0,
                )
            ]
        )[0]

    def test_a_position_in_the_middle_withdraws_the_window(self) -> None:
        # Both halves fall under the threshold, so the hull was never dark long enough: the
        # finding should never have been published and is withdrawn rather than shortened.
        gold = self.closed_window()
        receipt = gold.correct_for_late_rows([self.late_row(minutes_after_start=90)])
        assert receipt.retracted
        receipt.assert_conserved()
        assert gold.live_windows() == ()

    def test_a_position_near_the_end_shortens_the_window(self) -> None:
        gold = self.closed_window()
        receipt = gold.correct_for_late_rows([self.late_row(minutes_after_start=150)])
        assert receipt.revised
        window = gold.live_windows()[0]
        assert window.window_end_ms == START_MS + 150 * MS_PER_MINUTE
        assert window.gap_ms == 150 * MS_PER_MINUTE

    def test_a_position_near_the_start_leaves_the_tail_as_a_window(self) -> None:
        # The leading half is too short to report but the trailing half is not, so the silence is
        # real - it just started later than Gold said.
        gold = self.closed_window()
        receipt = gold.correct_for_late_rows([self.late_row(minutes_after_start=20)])
        assert receipt.retracted and receipt.published
        live = gold.live_windows()
        assert len(live) == 1
        assert live[0].window_start_ms == START_MS + 20 * MS_PER_MINUTE
        assert live[0].window_end_ms == START_MS + 3 * MS_PER_HOUR

    def test_a_position_outside_the_window_changes_nothing(self) -> None:
        gold = self.closed_window()
        before = gold.sink.effects_digest()
        receipt = gold.correct_for_late_rows(
            [self.late_row(minutes_after_start=-30), self.late_row(minutes_after_start=400)]
        )
        assert receipt.changed == 0
        assert gold.sink.effects_digest() == before

    def test_correcting_twice_changes_nothing_the_second_time(self) -> None:
        gold = self.closed_window()
        row = self.late_row(minutes_after_start=150)
        gold.correct_for_late_rows([row])
        digest = gold.sink.effects_digest()
        gold.correct_for_late_rows([row])
        assert gold.sink.effects_digest() == digest

    def test_an_open_ended_window_is_shortened_without_a_tail(self) -> None:
        gold = publisher()
        gold.apply_events(
            [silence(VesselEventKind.SILENCE_OPENED), silence(VesselEventKind.SILENCE_CONFIRMED)]
        )
        receipt = gold.correct_for_late_rows([self.late_row(minutes_after_start=150)])
        receipt.assert_conserved()
        live = gold.live_windows()
        assert len(live) == 1
        assert live[0].window_end_ms == START_MS + 150 * MS_PER_MINUTE

    def test_a_row_with_no_position_corrects_nothing(self) -> None:
        gold = self.closed_window()
        rows = silver_rows([envelope(mmsi=MMSI, lat=None, lon=None, sog=None, cog=None)])
        assert gold.correct_for_late_rows(rows).changed == 0


class TestProjection:
    """The window set is a projection of the sink, not a second source of truth."""

    def test_reloading_rebuilds_the_windows_from_the_sink(self) -> None:
        gold = self.gold_with_two_windows()
        rebuilt = GoldPublisher(LateCorrector(gold.sink))
        assert [window.to_row() for window in rebuilt.windows()] == [
            window.to_row() for window in gold.windows()
        ]

    def gold_with_two_windows(self) -> GoldPublisher:
        """Return a publisher holding one live and one withdrawn window."""
        gold = publisher()
        gold.apply_events(
            [
                silence(VesselEventKind.SILENCE_OPENED),
                silence(VesselEventKind.SILENCE_CONFIRMED),
                silence(VesselEventKind.SILENCE_CLOSED, was_confirmed=True),
                silence(
                    VesselEventKind.SILENCE_OPENED, window_start_ms=START_MS + 10 * MS_PER_HOUR
                ),
                silence(
                    VesselEventKind.SILENCE_RETRACTED, window_start_ms=START_MS + 10 * MS_PER_HOUR
                ),
            ]
        )
        return gold

    def test_a_snapshot_reports_only_live_windows(self) -> None:
        state = snapshot(self.gold_with_two_windows())
        assert len(state.windows) == 2
        assert len(state.live) == 1
        assert len(state.to_rows()) == 1
        assert state.effects_digest
        assert state.corrections == 5

    def test_verify_checks_the_log_and_the_sink_together(self) -> None:
        gold = self.gold_with_two_windows()
        assert gold.verify() == len(gold.corrector.log)


class TestDarkWindow:
    """The window value type."""

    def window(self, **overrides: object) -> DarkWindow:
        fields: dict[str, object] = {
            "effect_id": "a" * 64,
            "vessel_key": VESSEL,
            "mmsi": MMSI,
            "window_start_ms": START_MS,
            "window_end_ms": START_MS + 3 * MS_PER_HOUR,
            "gap_ms": 3 * MS_PER_HOUR,
            "threshold_ms": THRESHOLD_MS,
        }
        fields.update(overrides)
        return DarkWindow(**fields)  # type: ignore[arg-type]

    def test_qualifies_compares_the_gap_with_the_threshold(self) -> None:
        assert self.window().qualifies
        assert not self.window(gap_ms=MS_PER_HOUR).qualifies

    def test_containment_is_strict_at_both_ends(self) -> None:
        window = self.window()
        assert not window.contains(START_MS)
        assert window.contains(START_MS + 1)
        assert window.contains(START_MS + MS_PER_HOUR)
        assert not window.contains(START_MS + 3 * MS_PER_HOUR)

    def test_an_open_ended_window_contains_everything_after_its_start(self) -> None:
        window = self.window(window_end_ms=None)
        assert window.is_open_ended
        assert window.contains(START_MS + 100 * MS_PER_HOUR)

    def test_a_receipt_accounts_for_every_offered_event(self) -> None:
        receipt = PublishReceipt(offered=3, published=("a",), revised=("b",), ignored=1)
        assert receipt.unaccounted == 0
        receipt.assert_conserved()

    def test_a_receipt_that_lost_an_event_raises(self) -> None:
        from tideline.common.errors import ProofFailure

        with pytest.raises(ProofFailure, match="did not account"):
            PublishReceipt(offered=3, published=("a",)).assert_conserved()
