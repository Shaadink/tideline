"""Property tests for conservation and idempotence across the streaming stage.

Pillar 1 says nothing is lost; pillar 2 says nothing happens twice. Both are claims about *every*
stream, not about the streams someone wrote a test for, so they are checked here over generated
batches: arbitrary orderings, arbitrary lateness, duplicated effects, replayed merges.

The invariants under test, one per class:

* a lane split partitions its input and never rewinds the watermark;
* Silver produces exactly one row per envelope, whatever the suppressions;
* Bronze lands a batch once however many times it is offered;
* a versioned sink holds exactly one live version per identity, whatever order the merges arrive
  in.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.factories import T0_MS, envelope
from tideline.common.timeutil import MS_PER_MINUTE
from tideline.ingest.dispositions import Lane
from tideline.ingest.envelope import AisPosition
from tideline.streaming.bronze import LocalBronzeWriter, batch_identity, bronze_row
from tideline.streaming.lanes import Arrival, LaneSplitter
from tideline.streaming.silver import SilverNormaliser
from tideline.streaming.sinks import Effect, InMemoryVersionedSink
from tideline.streaming.vessel_processor import VesselEventKind, VesselProcessor, run

pytestmark = pytest.mark.property

mmsis = st.sampled_from([219000001, 219000002, 219000003])
offsets = st.integers(min_value=0, max_value=240)
latitudes = st.floats(min_value=54.0, max_value=58.0, allow_nan=False, allow_infinity=False)
delays = st.floats(min_value=0.0, max_value=45.0, allow_nan=False, allow_infinity=False)

SETTINGS = settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@st.composite
def envelopes(draw: st.DrawFn) -> AisPosition:
    """Draw one plausible canonical envelope."""
    return envelope(
        mmsi=draw(mmsis),
        event_ts_ms=T0_MS + draw(offsets) * MS_PER_MINUTE,
        lat=round(draw(latitudes), 5),
        lon=12.5683,
        delay_minutes=draw(delays),
    )


def unique(items: list[AisPosition]) -> list[AisPosition]:
    """Drop repeated identities, keeping the first of each.

    The ingest boundary has already settled duplicates before the streaming stage sees them, so a
    generated batch that happens to repeat an identity would be testing a state the pipeline
    cannot produce.
    """
    seen: set[str] = set()
    kept: list[AisPosition] = []
    for item in items:
        if item.event_id not in seen:
            seen.add(item.event_id)
            kept.append(item)
    return kept


batches = st.lists(envelopes(), min_size=0, max_size=30).map(unique)


class TestLaneSplit:
    """The split partitions its input, and the watermark only climbs."""

    @SETTINGS
    @given(batch=batches)
    def test_the_three_buckets_partition_the_batch(self, batch: list[AisPosition]) -> None:
        split = LaneSplitter().split(batch)
        assert split.unaccounted == 0
        assert split.routed == len(batch)
        split.assert_conserved()

    @SETTINGS
    @given(batch=batches)
    def test_every_row_appears_exactly_once(self, batch: list[AisPosition]) -> None:
        split = LaneSplitter().split(batch)
        identities = [assignment.event_id for assignment in split.assignments]
        assert sorted(identities) == sorted(item.event_id for item in batch)

    @SETTINGS
    @given(first=batches, second=batches)
    def test_the_watermark_never_falls_across_batches(
        self, first: list[AisPosition], second: list[AisPosition]
    ) -> None:
        splitter = LaneSplitter()
        one = splitter.split(first)
        two = splitter.split(second)
        assert two.watermark_before_ms == one.watermark_after_ms
        assert two.watermark_after_ms >= two.watermark_before_ms

    @SETTINGS
    @given(batch=batches)
    def test_the_bucket_follows_the_two_axes(self, batch: list[AisPosition]) -> None:
        splitter = LaneSplitter()
        split = splitter.split(batch)
        assert all(
            assignment.lane is Lane.HOT and assignment.arrival is Arrival.IN_WINDOW
            for _, assignment in split.hot
        )
        assert all(
            assignment.lane is Lane.DEFERRED and assignment.arrival is Arrival.IN_WINDOW
            for _, assignment in split.deferred
        )
        assert all(assignment.needs_correction for _, assignment in split.late)

    @SETTINGS
    @given(batch=batches, seed=st.integers(min_value=0, max_value=2**32 - 1))
    def test_the_final_watermark_does_not_depend_on_order_within_a_batch(
        self, batch: list[AisPosition], seed: int
    ) -> None:
        shuffled = list(batch)
        random.Random(seed).shuffle(shuffled)
        assert (
            LaneSplitter().split(batch).watermark_after_ms
            == LaneSplitter().split(shuffled).watermark_after_ms
        )


class TestSilver:
    """Silver marks, never drops."""

    @SETTINGS
    @given(batch=batches)
    def test_one_row_per_envelope(self, batch: list[AisPosition]) -> None:
        result = SilverNormaliser().normalise_all(batch)
        assert len(result.rows) == len(batch)
        assert result.unaccounted == 0

    @SETTINGS
    @given(batch=batches)
    def test_eligible_and_suppressed_partition_the_rows(self, batch: list[AisPosition]) -> None:
        result = SilverNormaliser().normalise_all(batch)
        assert len(result.eligible) + len(result.suppressed) == len(result.rows)
        assert all(row.suppressions for row in result.suppressed)
        assert all(not row.suppressions for row in result.eligible)

    @SETTINGS
    @given(batch=batches)
    def test_identity_is_carried_through_unchanged(self, batch: list[AisPosition]) -> None:
        # Silver enriches; it must never restate identity. A changed event_id here would break
        # every join back to Bronze and every evidence pack.
        rows = SilverNormaliser().normalise_all(batch).rows
        assert [row.event_id for row in rows] == [item.event_id for item in batch]

    @SETTINGS
    @given(batch=batches)
    def test_state_never_exceeds_the_number_of_hulls(self, batch: list[AisPosition]) -> None:
        engine = SilverNormaliser()
        engine.normalise_all(batch)
        assert engine.tracked_vessels <= len({item.mmsi for item in batch})


class TestBronze:
    """A batch lands once, however often it is offered."""

    @SETTINGS
    @given(batch=batches, repeats=st.integers(min_value=1, max_value=4))
    def test_replaying_a_batch_does_not_add_rows(
        self, tmp_path_factory: pytest.TempPathFactory, batch: list[AisPosition], repeats: int
    ) -> None:
        root: Path = tmp_path_factory.mktemp("bronze")
        writer = LocalBronzeWriter(root)
        rows = [bronze_row(item) for item in batch]
        for _ in range(repeats):
            writer.write(rows)
        assert writer.row_count() == len(rows)
        assert writer.verify().ok

    @SETTINGS
    @given(batch=batches, seed=st.integers(min_value=0, max_value=2**32 - 1))
    def test_batch_identity_does_not_depend_on_order(
        self, batch: list[AisPosition], seed: int
    ) -> None:
        if not batch:
            return
        rows = [bronze_row(item) for item in batch]
        shuffled = list(rows)
        random.Random(seed).shuffle(shuffled)
        assert batch_identity(rows) == batch_identity(shuffled)


class TestVersionedSink:
    """Exactly one live version per identity, whatever the merge order."""

    @SETTINGS
    @given(
        versions=st.lists(st.integers(min_value=1, max_value=6), min_size=1, max_size=12),
        seed=st.integers(min_value=0, max_value=2**32 - 1),
    )
    def test_the_highest_version_always_wins(self, versions: list[int], seed: int) -> None:
        effects = [
            Effect(
                effect_id="a" * 64,
                code="DARK_GAP",
                subject_key="mmsi:219000001",
                event_ts_ms=T0_MS,
                system_ts_ms=T0_MS,
                version=version,
                payload={"v": version},
            )
            for version in sorted(set(versions))
        ]
        shuffled = list(effects)
        random.Random(seed).shuffle(shuffled)
        sink = InMemoryVersionedSink()
        sink.merge(shuffled)
        live = sink.current("a" * 64, "DARK_GAP")
        assert live is not None
        assert live.version == max(set(versions))
        sink.assert_no_duplicate_effects()

    @SETTINGS
    @given(
        count=st.integers(min_value=0, max_value=10), repeats=st.integers(min_value=1, max_value=4)
    )
    def test_repeated_merges_leave_one_live_version_each(self, count: int, repeats: int) -> None:
        effects = [
            Effect(
                effect_id=f"{index:064d}",
                code="DARK_GAP",
                subject_key="mmsi:219000001",
                event_ts_ms=T0_MS,
                system_ts_ms=T0_MS,
            )
            for index in range(count)
        ]
        sink = InMemoryVersionedSink()
        for _ in range(repeats):
            sink.merge(effects)
        assert len(sink.live_effects()) == count
        sink.assert_no_duplicate_effects()

    @SETTINGS
    @given(count=st.integers(min_value=0, max_value=8))
    def test_the_digest_is_stable_under_replay(self, count: int) -> None:
        effects = [
            Effect(
                effect_id=f"{index:064d}",
                code="DARK_GAP",
                subject_key="mmsi:219000001",
                event_ts_ms=T0_MS,
                system_ts_ms=T0_MS,
            )
            for index in range(count)
        ]
        sink = InMemoryVersionedSink()
        sink.merge(effects)
        before = sink.effects_digest()
        sink.merge(effects)
        assert sink.effects_digest() == before


class TestProcessor:
    """The processor emits one position event per position and never loses a hull."""

    @SETTINGS
    @given(batch=batches)
    def test_one_position_event_per_position_row(self, batch: list[AisPosition]) -> None:
        rows = SilverNormaliser().normalise_all(batch).rows
        output = VesselProcessor().handle_all(rows)
        positions = [row for row in rows if row.lat is not None]
        assert len(output.of_kind(VesselEventKind.POSITION)) == len(positions)

    @SETTINGS
    @given(batch=batches)
    def test_running_a_batch_leaves_a_monotone_watermark(self, batch: list[AisPosition]) -> None:
        processor = VesselProcessor()
        rows = SilverNormaliser().normalise_all(batch).rows
        run(processor, rows)
        high = processor.watermark_ms
        run(processor, rows)
        assert processor.watermark_ms >= high

    @SETTINGS
    @given(batch=batches)
    def test_emitted_event_keys_are_unique_within_a_run(self, batch: list[AisPosition]) -> None:
        # Two events sharing a key would merge into one in the sink, silently losing a finding.
        processor = VesselProcessor()
        rows = SilverNormaliser().normalise_all(batch).rows
        output = run(processor, rows)
        keys = [event.event_key for event in output.events]
        assert len(keys) == len(set(keys))
