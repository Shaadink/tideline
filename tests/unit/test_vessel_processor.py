"""Per-vessel memory: the position window, identity recall, and the bounds on both.

The silence lifecycle is tested in ``tests/clock_advance/test_timers.py``, where event time is
advanced explicitly. What is tested here is the other half of the processor's job: remembering the
right things about a hull, forgetting them in a bounded and reproducible way, and never letting one
chatty transmitter grow the state without limit.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS, envelope, silver_rows, track
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.streaming.silver import SilverNormaliser
from tideline.streaming.vessel_processor import (
    POSITION_WINDOW,
    POSITION_WINDOW_MS,
    PROCESSOR_VERSION,
    ProcessorOutput,
    TimerKind,
    TimerTable,
    TrackPoint,
    VesselEventKind,
    VesselProcessor,
    vessel_event_key,
)

VESSEL = "mmsi:219000001"


@pytest.fixture
def processor() -> VesselProcessor:
    """A processor on the default lane policy."""
    return VesselProcessor()


class TestConstruction:
    """Bounds are checked where they are set."""

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"capacity": 0}, "capacity must be positive"),
            ({"horizon_ms": 0}, "horizon must be positive"),
        ],
    )
    def test_non_positive_bounds_are_refused(self, kwargs: dict[str, int], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            VesselProcessor(**kwargs)  # type: ignore[arg-type]

    def test_the_lateness_comes_from_the_lane_policy(self, processor: VesselProcessor) -> None:
        # The confirmation delay and the watermark's allowed lateness must be the same number, or
        # a gap could be confirmed while in-window data that would fill it is still arriving.
        assert processor.lateness_ms == 15 * MS_PER_MINUTE


class TestTrackPoint:
    """The narrow projection the detectors read."""

    def test_a_positionless_row_projects_to_nothing(self) -> None:
        normaliser = SilverNormaliser()
        row = normaliser.normalise(envelope(lat=None, lon=None, sog=None, cog=None))
        assert TrackPoint.from_row(row) is None

    def test_a_position_projects_with_its_context(self) -> None:
        normaliser = SilverNormaliser()
        row = normaliser.normalise(envelope(lat=44.0, lon=35.0))
        point = TrackPoint.from_row(row)
        assert point is not None
        assert point.point.as_tuple() == (44.0, 35.0)
        assert "black-sea" in point.zone_ids
        assert point.h3_sts == row.h3_sts


class TestMemory:
    """What the processor remembers about a hull."""

    def test_a_hull_is_remembered_on_its_first_row(self, processor: VesselProcessor) -> None:
        processor.handle_all(silver_rows(track(count=1)))
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert memory.mmsi == 219000001
        assert memory.rows_seen == 1

    def test_positions_accumulate_in_order(self, processor: VesselProcessor) -> None:
        processor.handle_all(silver_rows(track(count=5)))
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        times = [point.event_ts_ms for point in memory.window()]
        assert times == sorted(times)
        assert len(times) == 5

    def test_the_window_can_be_sliced_by_event_time(self, processor: VesselProcessor) -> None:
        processor.handle_all(silver_rows(track(count=5)))
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        recent = memory.window(since_ms=T0_MS + 3 * MS_PER_MINUTE)
        assert len(recent) == 2

    def test_a_positionless_row_does_not_enter_the_window(self, processor: VesselProcessor) -> None:
        normaliser = SilverNormaliser()
        processor.handle_all(normaliser.normalise_all(track(count=2)).rows)
        processor.handle(
            normaliser.normalise(
                envelope(
                    event_ts_ms=T0_MS + 5 * MS_PER_MINUTE, lat=None, lon=None, sog=None, cog=None
                )
            )
        )
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert len(memory.window()) == 2

    def test_hulls_are_kept_apart(self, processor: VesselProcessor) -> None:
        processor.handle_all(silver_rows(track(mmsi=219000001, count=2)))
        processor.handle_all(silver_rows(track(mmsi=219000002, count=3)))
        first = processor.memory_for("mmsi:219000001")
        second = processor.memory_for("mmsi:219000002")
        assert first is not None and second is not None
        assert len(first.window()) == 2
        assert len(second.window()) == 3


class TestIdentityRecall:
    """Identity fields are filled in, never cleared."""

    def test_a_static_message_fills_in_the_name(self, processor: VesselProcessor) -> None:
        normaliser = SilverNormaliser()
        processor.handle_all(normaliser.normalise_all(track(count=2)).rows)
        processor.handle(
            normaliser.normalise(
                envelope(event_ts_ms=T0_MS + 3 * MS_PER_MINUTE, vessel_name="NORDIC STAR")
            )
        )
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert memory.vessel_name == "NORDIC STAR"
        assert memory.call_sign is None

    def test_a_later_position_report_does_not_erase_the_name(
        self, processor: VesselProcessor
    ) -> None:
        # A position report is silent about the ship's name; it does not assert that it has none.
        # Clearing on every message would make the identity-change detector fire on message type.
        normaliser = SilverNormaliser()
        processor.handle_all(normaliser.normalise_all(track(count=2)).rows)
        processor.handle(
            normaliser.normalise(
                envelope(event_ts_ms=T0_MS + 3 * MS_PER_MINUTE, vessel_name="NORDIC STAR")
            )
        )
        processor.handle(
            normaliser.normalise(
                envelope(event_ts_ms=T0_MS + 4 * MS_PER_MINUTE, lat=55.8, lon=12.6)
            )
        )
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert memory.vessel_name == "NORDIC STAR"

    def test_the_latest_draught_is_remembered(self, processor: VesselProcessor) -> None:
        normaliser = SilverNormaliser()
        processor.handle_all(normaliser.normalise_all(track(count=2)).rows)
        processor.handle(
            normaliser.normalise(envelope(event_ts_ms=T0_MS + 3 * MS_PER_MINUTE, draught=12.4))
        )
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert memory.last_draught == 12.4


class TestWindowBounds:
    """The position window is bounded two ways."""

    def test_the_window_is_capped_by_count(self, processor: VesselProcessor) -> None:
        rows = silver_rows(track(count=POSITION_WINDOW + 25, step_seconds=1, lat_step=0.0001))
        processor.handle_all(rows)
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert len(memory.window()) == POSITION_WINDOW

    def test_the_window_is_capped_by_event_time_span(self, processor: VesselProcessor) -> None:
        normaliser = SilverNormaliser()
        processor.handle_all(normaliser.normalise_all(track(count=2)).rows)
        processor.handle(
            normaliser.normalise(
                envelope(event_ts_ms=T0_MS + POSITION_WINDOW_MS + MS_PER_HOUR, lat=57.0, lon=12.6)
            )
        )
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert len(memory.window()) == 1

    def test_pruning_keeps_the_newest(self, processor: VesselProcessor) -> None:
        rows = silver_rows(track(count=POSITION_WINDOW + 10, step_seconds=1, lat_step=0.0001))
        processor.handle_all(rows)
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        last = memory.last_point
        assert last is not None
        assert last.event_ts_ms == rows[-1].event_ts_ms


class TestCapacityAndEviction:
    """State must stay bounded, reproducibly."""

    def test_the_hard_capacity_drops_the_oldest_hulls(self) -> None:
        processor = VesselProcessor(capacity=3)
        normaliser = SilverNormaliser()
        for index in range(6):
            processor.handle_all(
                normaliser.normalise_all(
                    track(mmsi=219000001 + index, start_ts_ms=T0_MS + index * 1_000, count=1)
                ).rows
            )
        assert processor.tracked_vessels <= 3
        assert processor.memory_for("mmsi:219000001") is None

    def test_capacity_eviction_takes_the_timers_with_it(self) -> None:
        # A timer for a hull with no memory could never produce a meaningful finding, and leaving
        # it behind would leak one entry per evicted vessel.
        processor = VesselProcessor(capacity=2)
        normaliser = SilverNormaliser()
        for index in range(5):
            processor.handle_all(
                normaliser.normalise_all(
                    track(mmsi=219000001 + index, start_ts_ms=T0_MS + index * 1_000, count=2)
                ).rows
            )
        assert len(processor.timers) <= 2

    def test_capacity_eviction_is_deterministic(self) -> None:
        def survivors() -> list[str]:
            processor = VesselProcessor(capacity=3)
            normaliser = SilverNormaliser()
            for index in range(8):
                processor.handle_all(
                    normaliser.normalise_all(
                        track(mmsi=219000001 + index, start_ts_ms=T0_MS + index * 1_000, count=1)
                    ).rows
                )
            return sorted(
                key
                for key in (f"mmsi:{219000001 + index}" for index in range(8))
                if processor.memory_for(key) is not None
            )

        assert survivors() == survivors()

    def test_a_quiet_hull_is_forgotten_once_its_story_has_finished(self) -> None:
        # The gap opens, is confirmed, and nothing more will ever be said about this hull unless
        # it returns. At that point holding its memory adds nothing the sink does not already have.
        processor = VesselProcessor(horizon_ms=MS_PER_HOUR)
        processor.handle_all(silver_rows(track(count=2)))
        processor.advance_watermark(T0_MS + 48 * MS_PER_HOUR)
        assert processor.memory_for(VESSEL) is None

    def test_a_hull_with_an_armed_timer_is_not_forgotten(self) -> None:
        processor = VesselProcessor(horizon_ms=MS_PER_HOUR)
        processor.handle_all(silver_rows(track(count=2)))
        processor.advance_watermark(T0_MS + 2 * MS_PER_HOUR)
        assert processor.memory_for(VESSEL) is not None

    def test_a_hull_with_a_provisional_finding_is_not_forgotten(self) -> None:
        # Withdrawing a provisional finding later requires knowing what was published, so a hull
        # must not be forgotten while one is outstanding.
        processor = VesselProcessor(horizon_ms=MS_PER_HOUR)
        processor.handle_all(silver_rows(track(count=2)))
        opened = processor.advance_watermark(T0_MS + MS_PER_MINUTE + 2 * MS_PER_HOUR)
        memory = processor.memory_for(VESSEL)
        assert memory is not None
        assert memory.has_open_silence and not memory.silence_confirmed
        assert opened.events
        # The confirmation timer is still armed, which also holds the hull in memory.
        assert processor.memory_for(VESSEL) is not None


class TestTimerTable:
    """The timer table on its own."""

    def test_setting_the_same_hull_and_kind_replaces(self, processor: VesselProcessor) -> None:
        processor.handle_all(silver_rows(track(count=4)))
        assert len(processor.timers) == 1

    def test_clearing_an_absent_timer_is_harmless(self) -> None:
        table = TimerTable()
        assert table.clear("mmsi:1", TimerKind.DARK_GAP_OPEN) is None
        assert table.clear_vessel("mmsi:1") == ()

    def test_due_returns_nothing_before_any_deadline(self, processor: VesselProcessor) -> None:
        processor.handle_all(silver_rows(track(count=2)))
        assert processor.timers.due(T0_MS) == ()

    def test_iteration_is_in_firing_order(self) -> None:
        processor = VesselProcessor()
        normaliser = SilverNormaliser()
        for mmsi in (219000003, 219000001, 219000002):
            processor.handle_all(normaliser.normalise_all(track(mmsi=mmsi, count=2)).rows)
        keys = [timer.sort_key for timer in processor.timers]
        assert keys == sorted(keys)


class TestOutput:
    """What one call returns."""

    def test_every_position_emits_a_position_event(self, processor: VesselProcessor) -> None:
        output = processor.handle_all(silver_rows(track(count=4)))
        assert len(output.of_kind(VesselEventKind.POSITION)) == 4

    def test_a_suppressed_row_still_emits_its_position_event(
        self, processor: VesselProcessor
    ) -> None:
        # Silver marks rather than drops, and so does the processor: the detectors decide what to
        # do with an ineligible observation, they are not denied sight of it.
        output = processor.handle_all(silver_rows(track(count=1)))
        events = output.of_kind(VesselEventKind.POSITION)
        assert len(events) == 1
        assert events[0].context["eligible"] is False

    def test_outputs_concatenate(self) -> None:
        empty = ProcessorOutput(events=())
        assert (empty + empty).events == ()

    def test_position_events_name_their_source_row(self, processor: VesselProcessor) -> None:
        rows = silver_rows(track(count=2))
        output = processor.handle_all(rows)
        assert [event.from_event_id for event in output.of_kind(VesselEventKind.POSITION)] == [
            row.event_id for row in rows
        ]

    def test_the_position_event_carries_the_measured_gap(self, processor: VesselProcessor) -> None:
        output = processor.handle_all(silver_rows(track(count=2)))
        second = output.of_kind(VesselEventKind.POSITION)[1]
        assert second.gap_ms == MS_PER_MINUTE


class TestEventKeys:
    """Deterministic ids, so a sink can merge on them."""

    def test_the_key_depends_on_the_window(self) -> None:
        first = vessel_event_key(
            vessel_key=VESSEL,
            kind=VesselEventKind.SILENCE_OPENED,
            window_start_ms=T0_MS,
            window_end_ms=T0_MS + 1,
        )
        second = vessel_event_key(
            vessel_key=VESSEL,
            kind=VesselEventKind.SILENCE_OPENED,
            window_start_ms=T0_MS,
            window_end_ms=T0_MS + 2,
        )
        assert first != second

    def test_the_key_depends_on_the_kind(self) -> None:
        def key(kind: VesselEventKind) -> str:
            return vessel_event_key(
                vessel_key=VESSEL, kind=kind, window_start_ms=T0_MS, window_end_ms=None
            )

        assert key(VesselEventKind.SILENCE_OPENED) != key(VesselEventKind.SILENCE_CONFIRMED)

    def test_the_key_is_reproducible(self) -> None:
        def key() -> str:
            return vessel_event_key(
                vessel_key=VESSEL,
                kind=VesselEventKind.SILENCE_CLOSED,
                window_start_ms=T0_MS,
                window_end_ms=T0_MS + 60_000,
            )

        assert key() == key()
        assert len(key()) == 64

    def test_the_processor_version_is_part_of_the_identity(self) -> None:
        # A logic change must produce new ids rather than silently altering what existing ones
        # mean; the version string is the knob that does it.
        assert PROCESSOR_VERSION == "vessel_processor/1"


class TestKinds:
    """The enum predicates the rest of the pipeline branches on."""

    def test_position_is_not_a_silence_event(self) -> None:
        assert not VesselEventKind.POSITION.is_silence
        assert not VesselEventKind.POSITION.is_provisional

    @pytest.mark.parametrize(
        "kind",
        [
            VesselEventKind.SILENCE_OPENED,
            VesselEventKind.SILENCE_CONFIRMED,
            VesselEventKind.SILENCE_CLOSED,
            VesselEventKind.SILENCE_RETRACTED,
        ],
    )
    def test_every_other_kind_is_a_silence_event(self, kind: VesselEventKind) -> None:
        assert kind.is_silence

    def test_only_the_opened_stage_is_provisional(self) -> None:
        assert VesselEventKind.SILENCE_OPENED.is_provisional
        assert not VesselEventKind.SILENCE_CONFIRMED.is_provisional
