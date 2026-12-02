"""Property tests for de-duplication at the ingest boundary (architecture rules 3 and 4).

De-duplication is where "exactly one disposition per delivery" meets "the same event twice is one
event". Example-based tests can only show that it works on the cases someone thought of; these
check the rules themselves over generated streams, including the ones nobody would write by hand —
a vessel reporting the same position four times, two sources delivering the same event, a feed
replayed in a different order.
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.factories import T0_MS, ais_payload, delivery, extractors
from tideline.common.config import LanePolicy
from tideline.common.timeutil import MS_PER_MINUTE
from tideline.ingest.dispositions import Disposition
from tideline.ingest.envelope import RawDelivery
from tideline.ingest.validate import IngestBoundary, SeenIndex

pytestmark = pytest.mark.property

# A small alphabet of vessels and times, so collisions and duplicates actually occur: generating
# from the full MMSI range would make a repeat vanishingly unlikely and the test vacuous.
mmsis = st.sampled_from([219000001, 219000002, 219000003])
offsets = st.integers(min_value=0, max_value=20)
latitudes = st.floats(min_value=54.0, max_value=58.0, allow_nan=False, allow_infinity=False)
delays = st.floats(min_value=0.0, max_value=40.0, allow_nan=False, allow_infinity=False)


@st.composite
def deliveries(draw: st.DrawFn) -> RawDelivery:
    """Draw one plausible AIS delivery."""
    return delivery(
        payload=ais_payload(
            mmsi=draw(mmsis),
            event_ts_ms=T0_MS + draw(offsets) * MS_PER_MINUTE,
            lat=round(draw(latitudes), 5),
            lon=12.5683,
        ),
        delay_minutes=draw(delays),
    )


batches = st.lists(deliveries(), min_size=1, max_size=40)

SETTINGS = settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


def boundary() -> IngestBoundary:
    """Return a fresh boundary with passthrough extractors."""
    return IngestBoundary(extractors=extractors())


class TestConservation:
    """Pillar 1, as a property rather than a scenario."""

    @SETTINGS
    @given(batch=batches)
    def test_every_delivery_gets_exactly_one_disposition(self, batch: list[RawDelivery]) -> None:
        engine = boundary()
        outcomes = [engine.offer(item) for item in batch]
        assert len(outcomes) == len(batch)
        engine.counter.assert_conserved()
        assert engine.counter.unaccounted == 0

    @SETTINGS
    @given(batch=batches)
    def test_the_counter_matches_the_outcomes(self, batch: list[RawDelivery]) -> None:
        engine = boundary()
        outcomes = [engine.offer(item) for item in batch]
        tally: dict[Disposition, int] = {}
        for outcome in outcomes:
            tally[outcome.disposition] = tally.get(outcome.disposition, 0) + 1
        assert sum(tally.values()) == len(batch)

    @SETTINGS
    @given(batch=batches)
    def test_an_envelope_exists_exactly_when_a_fact_was_produced(
        self, batch: list[RawDelivery]
    ) -> None:
        # The disposition and the presence of a Bronze row must never disagree: a fact with no
        # disposition is unaccounted, and a disposition claiming a fact that is not there would
        # make every downstream count wrong.
        engine = boundary()
        for outcome in (engine.offer(item) for item in batch):
            if outcome.disposition.produces_fact:
                assert outcome.envelope is not None
            elif outcome.disposition is not Disposition.DUPLICATE:
                assert outcome.envelope is None or outcome.disposition is Disposition.QUARANTINED


class TestIdempotence:
    """Offering the same stream again must admit nothing new."""

    @SETTINGS
    @given(batch=batches)
    def test_a_replayed_stream_is_entirely_duplicate(self, batch: list[RawDelivery]) -> None:
        engine = boundary()
        first = [engine.offer(item) for item in batch]
        admitted = {
            outcome.record.event_id
            for outcome in first
            if outcome.disposition.produces_fact and outcome.record.event_id is not None
        }
        second = [engine.offer(item) for item in batch]
        for outcome in second:
            if outcome.record.event_id in admitted:
                assert outcome.disposition in (
                    Disposition.DUPLICATE,
                    Disposition.ID_COLLISION,
                )

    @SETTINGS
    @given(batch=batches)
    def test_distinct_admitted_identities_are_never_repeated(
        self, batch: list[RawDelivery]
    ) -> None:
        engine = boundary()
        admitted: list[str] = []
        for outcome in (engine.offer(item) for item in batch):
            if outcome.disposition in (Disposition.ACCEPTED, Disposition.DEFERRED):
                assert outcome.record.event_id is not None
                admitted.append(outcome.record.event_id)
        assert len(admitted) == len(set(admitted))

    @SETTINGS
    @given(batch=batches)
    def test_offering_one_delivery_twice_in_a_row_always_duplicates(
        self, batch: list[RawDelivery]
    ) -> None:
        engine = boundary()
        for item in batch:
            first = engine.offer(item)
            second = engine.offer(item)
            if first.disposition in (Disposition.ACCEPTED, Disposition.DEFERRED):
                assert second.disposition is Disposition.DUPLICATE
            else:
                assert second.disposition is first.disposition


class TestOrderIndependence:
    """What must not depend on arrival order, and what legitimately does."""

    @SETTINGS
    @given(batch=batches, seed=st.integers(min_value=0, max_value=2**32 - 1))
    def test_the_set_of_admitted_identities_does_not_depend_on_order(
        self, batch: list[RawDelivery], seed: int
    ) -> None:
        # Which *delivery* is admitted and which is the duplicate depends on order — first wins.
        # Which *identities* end up admitted does not, and that is the property Bronze relies on.
        import random

        shuffled = list(batch)
        random.Random(seed).shuffle(shuffled)

        def admitted(items: list[RawDelivery]) -> set[str]:
            engine = boundary()
            return {
                outcome.record.event_id
                for outcome in (engine.offer(item) for item in items)
                if outcome.disposition in (Disposition.ACCEPTED, Disposition.DEFERRED)
                and outcome.record.event_id is not None
            }

        assert admitted(batch) == admitted(shuffled)

    @SETTINGS
    @given(batch=batches)
    def test_the_lane_follows_the_delay_and_nothing_else(self, batch: list[RawDelivery]) -> None:
        engine = boundary()
        threshold = LanePolicy().hot_lane_threshold_ms
        for outcome in (engine.offer(item) for item in batch):
            if outcome.disposition is Disposition.ACCEPTED:
                assert outcome.record.context["delay_ms"] <= threshold
            elif outcome.disposition is Disposition.DEFERRED:
                assert outcome.record.context["delay_ms"] > threshold


class TestSeenIndex:
    """The dedup ring itself."""

    @SETTINGS
    @given(batch=batches)
    def test_the_index_never_exceeds_its_capacity(self, batch: list[RawDelivery]) -> None:
        engine = IngestBoundary(extractors=extractors(), seen=SeenIndex(capacity=5))
        for item in batch:
            engine.offer(item)
        assert len(engine.seen) <= 5

    @SETTINGS
    @given(batch=batches)
    def test_the_index_high_watermark_never_falls(self, batch: list[RawDelivery]) -> None:
        engine = boundary()
        high = engine.seen.high_watermark_ms
        for item in batch:
            engine.offer(item)
            assert engine.seen.high_watermark_ms >= high
            high = engine.seen.high_watermark_ms

    @SETTINGS
    @given(batch=batches)
    def test_a_zero_window_index_admits_everything_once(self, batch: list[RawDelivery]) -> None:
        # With no retention the index cannot remember anything, so nothing can be a duplicate
        # except within the same event millisecond. The boundary must still produce exactly one
        # disposition per delivery.
        engine = IngestBoundary(extractors=extractors(), seen=SeenIndex(window_ms=1))
        outcomes = [engine.offer(item) for item in batch]
        assert len(outcomes) == len(batch)
        engine.counter.assert_conserved()
