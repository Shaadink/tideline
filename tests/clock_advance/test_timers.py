"""The silence lifecycle, driven by advancing event time rather than by waiting.

Every assertion here moves a watermark. There is no ``sleep``, no wall-clock read and no retry
loop: a vessel going dark is event time passing without a record, so the only way to test it is to
pass event time. That is also why these tests are fast and why a replay of historical data
reproduces them exactly.

The lifecycle under test is three-stage on purpose. "We have not heard from this vessel" and "this
vessel has gone dark" are different statements, and a product that publishes the first as the
second will cry wolf every time a feed runs ten minutes behind.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS, envelope, silver_rows, track
from tideline.common.config import LanePolicy
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.streaming.silver import SilverNormaliser
from tideline.streaming.vessel_processor import (
    MIN_REPORTABLE_GAP_MS,
    TimerKind,
    VesselEventKind,
    VesselProcessor,
    run,
)

pytestmark = pytest.mark.clock

#: The bundled track sits in the Danish Straits, a chokepoint, so the threshold is two hours.
THRESHOLD_MS = 2 * MS_PER_HOUR
L_MS = 15 * MS_PER_MINUTE
VESSEL = "mmsi:219000001"

#: The second position of the warm-up pair: the one the first silence timer is armed from.
ANCHOR_MS = T0_MS + MS_PER_MINUTE
OPEN_DUE_MS = ANCHOR_MS + THRESHOLD_MS
CONFIRM_DUE_MS = OPEN_DUE_MS + L_MS


@pytest.fixture
def processor() -> VesselProcessor:
    """A processor on the default lane policy."""
    return VesselProcessor(policy=LanePolicy())


@pytest.fixture
def warm(processor: VesselProcessor) -> VesselProcessor:
    """A processor that has seen two positions a minute apart, so the hull is out of probation."""
    processor.handle_all(silver_rows(track(count=2)))
    return processor


class TestArming:
    """A timer exists only once there is something to be silent about."""

    def test_the_timer_is_armed_from_the_latest_eligible_position(
        self, warm: VesselProcessor
    ) -> None:
        timer = warm.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert timer is not None
        assert timer.due_ms == OPEN_DUE_MS
        assert timer.threshold_ms == THRESHOLD_MS

    def test_a_provisional_mmsi_arms_nothing(self, processor: VesselProcessor) -> None:
        # One ping from a new MMSI is as likely to be a decoding artefact as a vessel. Arming a
        # dark-gap timer on it would make every artefact produce a finding two hours later.
        processor.handle_all(silver_rows(track(count=1)))
        assert processor.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN) is None

    def test_each_new_position_pushes_the_deadline_out(self, warm: VesselProcessor) -> None:
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        later = normaliser.normalise(
            envelope(event_ts_ms=T0_MS + 10 * MS_PER_MINUTE, lat=55.70, lon=12.57)
        )
        warm.handle(later)
        timer = warm.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert timer is not None
        assert timer.due_ms == later.event_ts_ms + THRESHOLD_MS

    def test_only_one_timer_per_hull_and_kind_is_kept(self, warm: VesselProcessor) -> None:
        # Re-arming must replace, not accumulate: a vessel reporting every minute for a day would
        # otherwise leave 1,440 stale deadlines behind it.
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        for minute in range(3, 20):
            warm.handle(
                normaliser.normalise(
                    envelope(
                        event_ts_ms=T0_MS + minute * MS_PER_MINUTE,
                        lat=55.6 + minute / 100,
                        lon=12.57,
                    )
                )
            )
        assert len(warm.timers) == 1

    def test_a_rate_capped_position_does_not_rearm_the_timer(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser(rate_cap_per_minute=2)
        rows = normaliser.normalise_all(track(count=2)).rows
        processor.handle_all(rows)
        due_before = processor.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert due_before is not None
        capped = normaliser.normalise(
            envelope(event_ts_ms=T0_MS + MS_PER_MINUTE + 1_000, lat=55.70, lon=12.57)
        )
        capped_again = normaliser.normalise(
            envelope(event_ts_ms=T0_MS + MS_PER_MINUTE + 2_000, lat=55.71, lon=12.57)
        )
        processor.handle(capped)
        processor.handle(capped_again)
        assert not capped_again.eligible_for_detection
        after = processor.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert after is not None
        assert after.due_ms == capped.event_ts_ms + THRESHOLD_MS


class TestOpenAndConfirm:
    """Stage one and stage two."""

    def test_nothing_fires_before_the_deadline(self, warm: VesselProcessor) -> None:
        output = warm.advance_watermark(OPEN_DUE_MS - 1)
        assert output.events == ()
        assert warm.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN) is not None

    def test_the_deadline_opens_a_provisional_finding(self, warm: VesselProcessor) -> None:
        output = warm.advance_watermark(OPEN_DUE_MS)
        opened = output.of_kind(VesselEventKind.SILENCE_OPENED)
        assert len(opened) == 1
        assert opened[0].is_provisional
        assert opened[0].gap_ms == THRESHOLD_MS
        assert opened[0].event_ts_ms == OPEN_DUE_MS
        assert opened[0].context["last_position_ts_ms"] == ANCHOR_MS

    def test_opening_arms_the_confirmation_timer(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(OPEN_DUE_MS)
        assert warm.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN) is None
        confirm = warm.timers.get(VESSEL, TimerKind.DARK_GAP_CONFIRM)
        assert confirm is not None
        assert confirm.due_ms == CONFIRM_DUE_MS

    def test_confirmation_waits_one_allowed_lateness(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(OPEN_DUE_MS)
        assert warm.advance_watermark(CONFIRM_DUE_MS - 1).events == ()
        confirmed = warm.advance_watermark(CONFIRM_DUE_MS).of_kind(
            VesselEventKind.SILENCE_CONFIRMED
        )
        assert len(confirmed) == 1
        assert not confirmed[0].is_provisional
        assert confirmed[0].context["provisional"] is False

    def test_a_single_jump_fires_both_stages_in_order(self, warm: VesselProcessor) -> None:
        # A backlog catch-up can jump the watermark past both deadlines at once. The order still
        # has to be open-then-confirm, because a confirmation of a gap that was never opened is
        # not a finding anyone can audit.
        output = warm.advance_watermark(CONFIRM_DUE_MS + MS_PER_HOUR)
        assert [event.kind for event in output.events] == [
            VesselEventKind.SILENCE_OPENED,
            VesselEventKind.SILENCE_CONFIRMED,
        ]

    def test_no_timers_remain_once_a_gap_is_confirmed(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(CONFIRM_DUE_MS)
        assert len(warm.timers) == 0
        memory = warm.memory_for(VESSEL)
        assert memory is not None
        assert memory.silence_confirmed

    def test_a_confirmed_gap_is_not_re_emitted(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(CONFIRM_DUE_MS)
        assert warm.advance_watermark(CONFIRM_DUE_MS + 10 * MS_PER_HOUR).events == ()


class TestRetraction:
    """Stage three: withdrawing a provisional finding."""

    def test_a_position_inside_a_provisional_gap_retracts_it(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(OPEN_DUE_MS)
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        filler = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + MS_PER_HOUR, lat=55.75, lon=12.57)
        )
        output = warm.handle(filler)
        retracted = output.of_kind(VesselEventKind.SILENCE_RETRACTED)
        assert len(retracted) == 1
        assert retracted[0].to_event_id == filler.event_id
        assert retracted[0].context["was_confirmed"] is False

    def test_retraction_clears_both_timers_and_rearms(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(OPEN_DUE_MS)
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        filler = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + MS_PER_HOUR, lat=55.75, lon=12.57)
        )
        output = warm.handle(filler)
        assert {timer.kind for timer in output.timers_cleared} == {TimerKind.DARK_GAP_CONFIRM}
        rearmed = warm.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert rearmed is not None
        assert rearmed.due_ms == filler.event_ts_ms + THRESHOLD_MS

    def test_a_stale_confirmation_timer_confirms_nothing(self, warm: VesselProcessor) -> None:
        # The confirmation timer is cleared on retraction, but even if one survived — a replayed
        # batch, a restored checkpoint — it must not confirm a gap that no longer exists.
        warm.advance_watermark(OPEN_DUE_MS)
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        warm.handle(
            normaliser.normalise(
                envelope(event_ts_ms=ANCHOR_MS + MS_PER_HOUR, lat=55.75, lon=12.57)
            )
        )
        output = warm.advance_watermark(CONFIRM_DUE_MS + MS_PER_MINUTE)
        assert output.of_kind(VesselEventKind.SILENCE_CONFIRMED) == ()

    def test_a_position_predating_the_gap_does_not_retract_it(self, warm: VesselProcessor) -> None:
        # Out-of-order data from *before* the hull went quiet cannot fill the quiet that followed.
        # Retracting on it would let any late backfill erase a genuine dark period.
        warm.advance_watermark(OPEN_DUE_MS)
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        stale = normaliser.normalise(envelope(event_ts_ms=T0_MS + 30_000, lat=55.60, lon=12.57))
        output = warm.handle(stale)
        assert output.of_kind(VesselEventKind.SILENCE_RETRACTED) == ()
        memory = warm.memory_for(VESSEL)
        assert memory is not None
        assert memory.has_open_silence

    def test_an_ineligible_position_cannot_retract_a_finding(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(OPEN_DUE_MS)
        normaliser = SilverNormaliser(rate_cap_per_minute=1)
        first = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + MS_PER_HOUR, lat=55.75, lon=12.57)
        )
        capped = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + MS_PER_HOUR + 1_000, lat=55.76, lon=12.57)
        )
        assert first.provisional and not capped.eligible_for_detection
        output = warm.handle(capped)
        assert output.events[0].kind is VesselEventKind.POSITION
        assert len(output.events) == 1


class TestClosing:
    """A confirmed gap ends, it is not withdrawn."""

    def test_a_position_after_a_confirmed_gap_closes_it(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(CONFIRM_DUE_MS)
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        resumed = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + 4 * MS_PER_HOUR, lat=56.5, lon=12.57)
        )
        output = warm.handle(resumed)
        closed = output.of_kind(VesselEventKind.SILENCE_CLOSED)
        assert len(closed) == 1
        assert closed[0].context["was_confirmed"] is True
        assert closed[0].gap_ms == 4 * MS_PER_HOUR
        assert closed[0].to_event_id == resumed.event_id

    def test_closing_leaves_the_hull_active_again(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(CONFIRM_DUE_MS)
        normaliser = SilverNormaliser()
        normaliser.normalise_all(track(count=2))
        warm.handle(
            normaliser.normalise(
                envelope(event_ts_ms=ANCHOR_MS + 4 * MS_PER_HOUR, lat=56.5, lon=12.57)
            )
        )
        memory = warm.memory_for(VESSEL)
        assert memory is not None
        assert not memory.has_open_silence
        assert warm.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN) is not None

    def test_a_gap_that_no_timer_saw_is_still_reported(self) -> None:
        # The backfill case: a batch whose rows straddle a whole dark period, so the deadline and
        # the position that ends it arrive together and no timer ever fires on its own. Reporting
        # nothing here would mean replayed history showed fewer dark periods than live did.
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        rows = normaliser.normalise_all(track(count=2)).rows
        processor.handle_all(rows)
        resumed = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + 5 * MS_PER_HOUR, lat=57.0, lon=12.57)
        )
        output = processor.handle(resumed)
        closed = output.of_kind(VesselEventKind.SILENCE_CLOSED)
        assert len(closed) == 1
        assert closed[0].context["timer_fired"] is False
        assert closed[0].gap_ms == 5 * MS_PER_HOUR

    def test_a_short_hiccup_is_not_reported_as_a_gap(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        processor.handle_all(normaliser.normalise_all(track(count=2)).rows)
        resumed = normaliser.normalise(
            envelope(event_ts_ms=ANCHOR_MS + MIN_REPORTABLE_GAP_MS // 2, lat=55.8, lon=12.57)
        )
        output = processor.handle(resumed)
        assert output.of_kind(VesselEventKind.SILENCE_CLOSED) == ()


class TestWatermarkDiscipline:
    """Timers fire on the watermark, and the watermark only moves one way."""

    def test_the_watermark_cannot_move_backwards(self, warm: VesselProcessor) -> None:
        warm.advance_watermark(OPEN_DUE_MS)
        with pytest.raises(ValueError, match="moved backwards"):
            warm.advance_watermark(OPEN_DUE_MS - 1)

    def test_re_advancing_to_the_same_point_fires_nothing_twice(
        self, warm: VesselProcessor
    ) -> None:
        first = warm.advance_watermark(OPEN_DUE_MS)
        second = warm.advance_watermark(OPEN_DUE_MS)
        assert len(first.events) == 1
        assert second.events == ()

    def test_timers_for_many_hulls_fire_in_deterministic_order(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        for mmsi in (219000003, 219000001, 219000002):
            processor.handle_all(normaliser.normalise_all(track(mmsi=mmsi, count=2)).rows)
        output = processor.advance_watermark(OPEN_DUE_MS)
        keys = [event.vessel_key for event in output.of_kind(VesselEventKind.SILENCE_OPENED)]
        assert keys == sorted(keys)

    def test_run_defaults_the_watermark_to_the_batch_maximum(self) -> None:
        processor = VesselProcessor()
        rows = silver_rows(track(count=2))
        run(processor, rows)
        assert processor.watermark_ms == ANCHOR_MS - L_MS

    def test_run_never_lowers_the_watermark(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        run(
            processor,
            normaliser.normalise_all(track(count=2, start_ts_ms=T0_MS + MS_PER_HOUR)).rows,
        )
        high = processor.watermark_ms
        run(processor, normaliser.normalise_all(track(count=2)).rows)
        assert processor.watermark_ms == high

    def test_run_on_an_empty_batch_does_nothing(self) -> None:
        processor = VesselProcessor()
        assert run(processor, []).events == ()


class TestEventIdentity:
    """Emitted events must be safe to merge, because they will be emitted twice."""

    def test_the_same_gap_produces_the_same_event_key(self) -> None:
        def key() -> str:
            processor = VesselProcessor()
            processor.handle_all(silver_rows(track(count=2)))
            events = processor.advance_watermark(CONFIRM_DUE_MS).of_kind(
                VesselEventKind.SILENCE_CONFIRMED
            )
            return events[0].event_key

        assert key() == key()

    def test_the_stages_of_one_gap_have_different_keys(self, warm: VesselProcessor) -> None:
        output = warm.advance_watermark(CONFIRM_DUE_MS)
        keys = {event.event_key for event in output.events}
        assert len(keys) == len(output.events)

    def test_different_hulls_produce_different_keys(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        for mmsi in (219000001, 219000002):
            processor.handle_all(normaliser.normalise_all(track(mmsi=mmsi, count=2)).rows)
        output = processor.advance_watermark(OPEN_DUE_MS)
        keys = {event.event_key for event in output.of_kind(VesselEventKind.SILENCE_OPENED)}
        assert len(keys) == 2

    def test_the_row_form_names_the_processor_version(self, warm: VesselProcessor) -> None:
        row = warm.advance_watermark(OPEN_DUE_MS).events[0].to_row()
        assert row["processor_version"] == "vessel_processor/1"
        assert row["kind"] == "SILENCE_OPENED"
        assert row["threshold_ms"] == THRESHOLD_MS


class TestThresholdFromGeography:
    """The threshold comes from where the vessel was, not from a global constant."""

    def test_a_risk_corridor_uses_the_short_threshold(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        rows = normaliser.normalise_all(
            [
                envelope(event_ts_ms=T0_MS, lat=44.0, lon=35.0),
                envelope(event_ts_ms=ANCHOR_MS, lat=44.01, lon=35.0),
            ]
        ).rows
        processor.handle_all(rows)
        timer = processor.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert timer is not None
        assert timer.threshold_ms == 2 * MS_PER_HOUR

    def test_sparse_coverage_uses_the_long_threshold(self) -> None:
        # The Barents Sea: a six-hour silence there is terrestrial coverage running out, not
        # behaviour, and a two-hour threshold would bury the real findings.
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        rows = normaliser.normalise_all(
            [
                envelope(event_ts_ms=T0_MS, lat=72.0, lon=30.0),
                envelope(event_ts_ms=ANCHOR_MS, lat=72.01, lon=30.0),
            ]
        ).rows
        processor.handle_all(rows)
        timer = processor.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert timer is not None
        assert timer.threshold_ms == 6 * MS_PER_HOUR

    def test_a_moored_vessel_gets_the_moored_threshold(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        rows = normaliser.normalise_all(
            [
                envelope(event_ts_ms=T0_MS, lat=44.0, lon=35.0, nav_status=5),
                envelope(event_ts_ms=ANCHOR_MS, lat=44.0, lon=35.0, nav_status=5),
            ]
        ).rows
        processor.handle_all(rows)
        timer = processor.timers.get(VESSEL, TimerKind.DARK_GAP_OPEN)
        assert timer is not None
        assert timer.threshold_ms == 6 * MS_PER_HOUR
