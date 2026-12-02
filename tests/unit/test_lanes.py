"""The watermark and the lane split: architecture rule 1, proved rather than asserted.

The two properties that everything downstream rests on are that the watermark never rewinds and
that the lane split accounts for every row. Both are checked here directly, including the awkward
cases: a row that is HOT and late at once, a batch of nothing but late data, and a watermark
restored from a checkpoint written under a different policy.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS, envelope, track
from tideline.common.config import LanePolicy
from tideline.common.errors import ConfigError, ProofFailure
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.ingest.dispositions import Lane
from tideline.streaming.lanes import (
    UNINITIALISED_WATERMARK_MS,
    Arrival,
    LaneSplit,
    LaneSplitter,
    Watermark,
    WatermarkState,
)

L_MS = 15 * MS_PER_MINUTE


@pytest.fixture
def policy() -> LanePolicy:
    """The default lane policy: L = 15 min, trigger 30 s, HOT threshold 14 min."""
    return LanePolicy()


class TestWatermarkBasics:
    """Construction and the arithmetic of W = max(event_ts) - L."""

    def test_a_fresh_watermark_marks_nothing_late(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        assert not watermark.is_initialised
        assert watermark.value_ms == UNINITIALISED_WATERMARK_MS
        assert watermark.arrival_of(T0_MS) is Arrival.IN_WINDOW

    def test_the_watermark_trails_the_maximum_by_the_allowed_lateness(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        assert watermark.observe(T0_MS) == T0_MS - L_MS
        assert watermark.max_event_ts_ms == T0_MS

    @pytest.mark.parametrize("lateness", [0, -1, -60_000])
    def test_a_non_positive_lateness_is_refused(self, lateness: int) -> None:
        with pytest.raises(ValueError, match="lateness must be positive"):
            Watermark(lateness_ms=lateness)

    def test_observations_are_counted_even_when_nothing_moves(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS)
        watermark.observe(T0_MS - MS_PER_HOUR)
        assert watermark.observations == 2

    def test_repr_names_the_state(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS)
        assert "Watermark(" in repr(watermark)
        assert str(T0_MS) in repr(watermark)


class TestWatermarkMonotonicity:
    """The property the whole completeness claim rests on."""

    def test_late_data_does_not_rewind_the_watermark(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS + MS_PER_HOUR)
        high = watermark.value_ms
        for step in range(1, 20):
            watermark.observe(T0_MS - step * MS_PER_MINUTE)
            assert watermark.value_ms == high

    def test_the_maximum_never_falls(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        for event_ts in (T0_MS, T0_MS + 5 * MS_PER_MINUTE, T0_MS - MS_PER_HOUR, T0_MS + 60_000):
            watermark.observe(event_ts)
        assert watermark.max_event_ts_ms == T0_MS + 5 * MS_PER_MINUTE

    def test_observing_in_any_order_gives_the_same_watermark(self) -> None:
        times = [T0_MS + offset * MS_PER_MINUTE for offset in (0, 7, 3, 19, 11, 2)]
        forward = Watermark(lateness_ms=L_MS)
        forward.observe_all(times)
        backward = Watermark(lateness_ms=L_MS)
        backward.observe_all(reversed(times))
        assert forward.value_ms == backward.value_ms


class TestWatermarkClassification:
    """Classifying event times, and measuring how late they are."""

    def test_a_row_below_the_watermark_is_late(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS + MS_PER_HOUR)
        assert watermark.is_late(T0_MS)
        assert watermark.arrival_of(T0_MS) is Arrival.LATE

    def test_a_row_exactly_on_the_watermark_is_in_window(self) -> None:
        # The boundary is inclusive: a row at exactly W still belongs to a window that is open.
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS)
        assert not watermark.is_late(T0_MS - L_MS)
        assert watermark.is_late(T0_MS - L_MS - 1)

    def test_lateness_is_measured_from_the_watermark(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS + MS_PER_HOUR)
        assert watermark.lateness_of(watermark.value_ms - 5_000) == 5_000
        assert watermark.lateness_of(watermark.value_ms + 5_000) == 0

    def test_classification_does_not_advance_the_watermark(self) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS)
        before = watermark.value_ms
        watermark.arrival_of(T0_MS + MS_PER_HOUR)
        assert watermark.value_ms == before

    def test_arrival_knows_whether_it_needs_a_correction(self) -> None:
        assert Arrival.LATE.needs_correction
        assert not Arrival.IN_WINDOW.needs_correction


class TestWatermarkCheckpointing:
    """State must survive a restart, and must refuse a policy change."""

    def test_state_round_trips(self) -> None:
        original = Watermark(lateness_ms=L_MS)
        original.observe_all([T0_MS, T0_MS + MS_PER_HOUR])
        restored = Watermark(lateness_ms=L_MS, state=original.state)
        assert restored.value_ms == original.value_ms
        assert restored.max_event_ts_ms == original.max_event_ts_ms
        assert restored.observations == original.observations
        assert restored.is_initialised

    def test_restoring_under_a_different_lateness_is_refused(self) -> None:
        # Silently accepting it would move every window boundary without a word, and the proof
        # would be comparing runs that used two different definitions of "late".
        state = WatermarkState(
            max_event_ts_ms=T0_MS, watermark_ms=T0_MS - L_MS, lateness_ms=L_MS, observations=1
        )
        with pytest.raises(ValueError, match="different allowed lateness"):
            Watermark(lateness_ms=L_MS * 2, state=state)

    def test_uninitialised_state_reports_itself(self) -> None:
        assert not Watermark(lateness_ms=L_MS).state.is_initialised


class TestLaneAdmission:
    """HOT versus DEFERRED, which is purely a question of delay."""

    def test_a_prompt_delivery_is_hot(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        assert splitter.lane_for(60_000) is Lane.HOT

    def test_the_threshold_is_l_minus_two_triggers(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        threshold = policy.hot_lane_threshold_ms
        assert threshold == L_MS - 2 * 30_000
        assert splitter.lane_for(threshold) is Lane.HOT
        assert splitter.lane_for(threshold + 1) is Lane.DEFERRED

    def test_a_very_late_delivery_is_deferred(self, policy: LanePolicy) -> None:
        assert LaneSplitter(policy=policy).lane_for(MS_PER_HOUR) is Lane.DEFERRED

    def test_a_negative_delay_is_still_admitted(self, policy: LanePolicy) -> None:
        # The boundary has already judged plausibility; this function answers only admission.
        assert LaneSplitter(policy=policy).lane_for(-5_000) is Lane.HOT

    def test_an_inconsistent_policy_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="disagrees with"):
            LaneSplitter(
                policy=LanePolicy(lateness_minutes=15, trigger_seconds=30, hot_lane_minutes=10)
            )

    def test_a_watermark_from_another_policy_is_refused(self, policy: LanePolicy) -> None:
        with pytest.raises(ValueError, match="disagrees with the lane policy"):
            LaneSplitter(policy=policy, watermark=Watermark(lateness_ms=L_MS * 2))

    def test_a_supplied_watermark_is_continued(self, policy: LanePolicy) -> None:
        watermark = Watermark(lateness_ms=L_MS)
        watermark.observe(T0_MS + MS_PER_HOUR)
        splitter = LaneSplitter(policy=policy, watermark=watermark)
        assert splitter.watermark is watermark
        assert splitter.classify(envelope()).arrival is Arrival.LATE


class TestSplit:
    """One batch in, three disjoint buckets out."""

    def test_a_prompt_batch_is_all_hot_and_in_window(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        split = splitter.split(track(count=5))
        assert len(split.hot) == 5
        assert split.deferred == () and split.late == ()
        assert all(item[1].arrival is Arrival.IN_WINDOW for item in split.hot)

    def test_a_slow_delivery_goes_to_the_deferred_lane(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        split = splitter.split([envelope(delay_minutes=30.0)])
        assert len(split.deferred) == 1
        assert split.deferred[0][1].lane is Lane.DEFERRED

    def test_the_watermark_advances_once_per_batch(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        batch = track(count=4, step_seconds=600)
        split = splitter.split(batch)
        assert split.watermark_before_ms == UNINITIALISED_WATERMARK_MS
        assert split.watermark_after_ms == batch[-1].event_ts_ms - L_MS

    def test_rows_are_classified_against_the_batch_start_watermark(
        self, policy: LanePolicy
    ) -> None:
        # Within one batch, a row must not be judged late because a *later* row in the same batch
        # pushed the watermark past it. This is Spark's semantics, and a replay depends on it.
        splitter = LaneSplitter(policy=policy)
        batch = [
            envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR, lat=55.0, lon=12.0),
            envelope(event_ts_ms=T0_MS, lat=55.1, lon=12.0),
        ]
        split = splitter.split(batch)
        assert split.late == ()
        assert len(split.hot) == 2

    def test_a_row_below_the_watermark_in_a_later_batch_is_late(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        splitter.split([envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR, lat=55.0, lon=12.0)])
        split = splitter.split([envelope(event_ts_ms=T0_MS, lat=55.1, lon=12.0)])
        assert len(split.late) == 1
        assert split.late[0][1].needs_correction

    def test_a_row_can_be_hot_and_late_at_once(self, policy: LanePolicy) -> None:
        # The delivery itself was prompt — one minute from event to receipt — but the stream has
        # moved hours ahead, so the windows it belongs to are already closed.
        splitter = LaneSplitter(policy=policy)
        splitter.split([envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR, lat=55.0, lon=12.0)])
        split = splitter.split([envelope(event_ts_ms=T0_MS, delay_minutes=1.0, lat=55.1, lon=12.0)])
        assignment = split.late[0][1]
        assert assignment.lane is Lane.HOT
        assert assignment.arrival is Arrival.LATE
        assert assignment.lateness_beyond_watermark_ms > 0

    def test_late_rows_do_not_rewind_the_watermark(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        first = splitter.split([envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR, lat=55.0, lon=12.0)])
        second = splitter.split(
            [
                envelope(event_ts_ms=T0_MS - index * MS_PER_MINUTE, lat=55.0 + index, lon=12.0)
                for index in range(1, 4)
            ]
        )
        assert second.watermark_after_ms == first.watermark_after_ms
        assert second.watermark_advanced_ms == 0

    def test_an_empty_batch_changes_nothing(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        split = splitter.split([])
        assert split.routed == 0
        assert split.watermark_before_ms == split.watermark_after_ms

    def test_every_row_reaches_exactly_one_bucket(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        splitter.split([envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR, lat=55.0, lon=12.0)])
        batch = [
            envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR + 60_000, lat=55.2, lon=12.0),
            envelope(
                event_ts_ms=T0_MS + 4 * MS_PER_HOUR + 120_000,
                delay_minutes=40.0,
                lat=55.3,
                lon=12.0,
            ),
            envelope(event_ts_ms=T0_MS, lat=55.4, lon=12.0),
        ]
        split = splitter.split(batch)
        assert (len(split.hot), len(split.deferred), len(split.late)) == (1, 1, 1)
        assert split.unaccounted == 0
        assert len(split.assignments) == 3
        identities = {assignment.event_id for assignment in split.assignments}
        assert identities == {item.event_id for item in batch}

    def test_counts_are_kept_by_lane_and_arrival(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        splitter.split(track(count=3))
        assert splitter.counts == {"HOT/IN_WINDOW": 3}

    def test_many_batches_are_split_in_order(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        splits = splitter.split_all(
            [track(count=2), track(count=2, start_ts_ms=T0_MS + MS_PER_HOUR)]
        )
        assert [split.routed for split in splits] == [2, 2]
        assert splits[1].watermark_after_ms > splits[0].watermark_after_ms


class TestConservation:
    """The batch-scope half of pillar 1."""

    def test_a_short_split_is_a_proof_failure(self) -> None:
        split = LaneSplit(
            hot=(), deferred=(), late=(), offered=3, watermark_before_ms=0, watermark_after_ms=0
        )
        assert split.unaccounted == 3
        with pytest.raises(ProofFailure, match="did not account for every row"):
            split.assert_conserved()

    def test_a_rewound_watermark_is_a_proof_failure(self) -> None:
        split = LaneSplit(
            hot=(),
            deferred=(),
            late=(),
            offered=0,
            watermark_before_ms=T0_MS,
            watermark_after_ms=T0_MS - 1,
        )
        with pytest.raises(ProofFailure, match="moved backwards"):
            split.assert_conserved()


class TestAssignmentRow:
    """The audit form, which is what the proof panel reads."""

    def test_the_row_carries_both_axes(self, policy: LanePolicy) -> None:
        splitter = LaneSplitter(policy=policy)
        assignment = splitter.classify(envelope())
        row = assignment.to_row()
        assert row["lane"] == "HOT"
        assert row["arrival"] == "IN_WINDOW"
        assert row["lateness_ms"] == L_MS
        assert row["delay_ms"] == 60_000
        assert row["lateness_beyond_watermark_ms"] == 0

    def test_an_in_window_row_reports_no_lateness_beyond_the_watermark(
        self, policy: LanePolicy
    ) -> None:
        splitter = LaneSplitter(policy=policy)
        splitter.split([envelope(event_ts_ms=T0_MS + 4 * MS_PER_HOUR, lat=55.0, lon=12.0)])
        assignment = splitter.classify(
            envelope(event_ts_ms=T0_MS + 5 * MS_PER_HOUR, lat=55.1, lon=12.0)
        )
        assert assignment.lateness_beyond_watermark_ms == 0
