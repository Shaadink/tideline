"""Module 2: the ingest boundary. Exactly one disposition per delivery (architecture rule 3)."""

from __future__ import annotations

import pytest

from tests.factories import (
    T0_MS,
    ExplodingExtractor,
    PassthroughExtractor,
    ais_payload,
    delivery,
    extractors,
)
from tideline.common.config import LanePolicy
from tideline.common.errors import ProofFailure
from tideline.common.timeutil import MS_PER_MINUTE
from tideline.ingest.contracts import QuarantineCause
from tideline.ingest.dispositions import (
    ALL_DISPOSITIONS,
    Disposition,
    DispositionCounter,
    Lane,
    conservation_equation,
)
from tideline.ingest.envelope import RawDelivery
from tideline.ingest.validate import IngestBoundary, SeenEntry, SeenIndex, verify_identity

pytestmark = pytest.mark.unit


def boundary(**kwargs: object) -> IngestBoundary:
    """Return a boundary with passthrough extractors and the default lane policy."""
    options: dict[str, object] = {"extractors": extractors()}
    options.update(kwargs)
    return IngestBoundary(**options)  # type: ignore[arg-type]


class TestAccepted:
    def test_a_good_delivery_is_accepted_into_the_hot_lane(self) -> None:
        outcome = boundary().offer(delivery())
        assert outcome.disposition is Disposition.ACCEPTED
        assert outcome.record.lane is Lane.HOT
        assert outcome.envelope is not None
        assert verify_identity(outcome.envelope)

    def test_the_record_carries_the_identity_and_timing_it_decided_on(self) -> None:
        outcome = boundary().offer(delivery(delay_minutes=2))
        record = outcome.record
        assert record.event_id == outcome.envelope.event_id  # type: ignore[union-attr]
        assert record.payload_hash is not None
        assert record.event_ts_ms == T0_MS
        assert record.context["delay_ms"] == 2 * MS_PER_MINUTE


class TestLaneAdmission:
    """Architecture rule 1: HOT when delay <= L - 2*trigger, otherwise DEFERRED."""

    def test_default_policy_threshold_is_fourteen_minutes(self) -> None:
        policy = LanePolicy()
        assert policy.hot_lane_threshold_ms == 14 * MS_PER_MINUTE

    def test_delivery_exactly_at_the_threshold_is_hot(self) -> None:
        outcome = boundary().offer(delivery(delay_minutes=14))
        assert outcome.disposition is Disposition.ACCEPTED
        assert outcome.record.lane is Lane.HOT

    def test_one_millisecond_past_the_threshold_is_deferred(self) -> None:
        payload = ais_payload()
        late = RawDelivery(
            source="dma",
            payload=payload,
            received_ts_ms=T0_MS + 14 * MS_PER_MINUTE + 1,
        )
        outcome = boundary().offer(late)
        assert outcome.disposition is Disposition.DEFERRED
        assert outcome.record.lane is Lane.DEFERRED

    def test_a_deferred_delivery_still_produces_a_fact(self) -> None:
        """Late data corrects Gold; it is never discarded (ADR 0001)."""
        outcome = boundary().offer(delivery(delay_minutes=40))
        assert outcome.disposition is Disposition.DEFERRED
        assert outcome.envelope is not None

    def test_an_early_delivery_is_hot_not_deferred(self) -> None:
        """Clock-skewed receivers emit slightly future event times. Early is not late."""
        early = RawDelivery(source="dma", payload=ais_payload(), received_ts_ms=T0_MS - 5_000)
        outcome = boundary().offer(early)
        assert outcome.record.lane is Lane.HOT

    def test_a_tighter_policy_moves_the_boundary(self) -> None:
        policy = LanePolicy(lateness_minutes=10, trigger_seconds=60, hot_lane_minutes=8)
        tight = boundary(lanes=policy)
        inside = tight.offer(delivery(payload=ais_payload(event_ts_ms=T0_MS), delay_minutes=8))
        outside = tight.offer(
            delivery(payload=ais_payload(event_ts_ms=T0_MS + 60_000), delay_minutes=9)
        )
        assert inside.record.lane is Lane.HOT
        assert outside.record.lane is Lane.DEFERRED


class TestDuplicateAndCollision:
    """Architecture rule 4: same id + same hash is one event; different hash is a collision."""

    def test_the_same_delivery_twice_is_a_duplicate(self) -> None:
        shared = boundary()
        payload = ais_payload()
        first = shared.offer(delivery(payload=payload, receiver="station-01"))
        second = shared.offer(delivery(payload=payload, receiver="station-01"))
        assert first.disposition is Disposition.ACCEPTED
        assert second.disposition is Disposition.DUPLICATE
        assert second.envelope is None

    def test_two_receivers_of_one_transmission_collapse_to_one_event(self) -> None:
        shared = boundary()
        payload = ais_payload()
        first = shared.offer(delivery(payload=payload, receiver="station-01"))
        second = shared.offer(delivery(payload=payload, receiver="station-99"))
        assert first.disposition is Disposition.ACCEPTED
        assert second.disposition is Disposition.DUPLICATE
        assert second.record.conflicts_with == first.record.delivery_id

    def test_same_identity_with_a_different_payload_is_an_id_collision(self) -> None:
        """Identity fields match but something else differs: a real conflict, kept not merged."""
        shared = boundary()
        first_payload = ais_payload(destination="ROTTERDAM")
        second_payload = ais_payload(destination="GIBRALTAR")
        first = shared.offer(delivery(payload=first_payload))
        second = shared.offer(delivery(payload=second_payload))
        assert first.disposition is Disposition.ACCEPTED
        assert second.disposition is Disposition.ID_COLLISION
        assert second.record.conflicts_with == first.record.delivery_id

    def test_an_id_collision_still_produces_a_fact(self) -> None:
        """Dropping it would hide the conflict; keeping only the first would depend on order."""
        shared = boundary()
        shared.offer(delivery(payload=ais_payload(destination="A")))
        collision = shared.offer(delivery(payload=ais_payload(destination="B")))
        assert collision.envelope is not None

    def test_different_events_are_both_accepted(self) -> None:
        shared = boundary()
        first = shared.offer(delivery(payload=ais_payload(event_ts_ms=T0_MS)))
        second = shared.offer(delivery(payload=ais_payload(event_ts_ms=T0_MS + 60_000)))
        assert first.disposition is Disposition.ACCEPTED
        assert second.disposition is Disposition.ACCEPTED


class TestQuarantine:
    def test_an_out_of_range_mmsi_is_a_range_quarantine(self) -> None:
        outcome = boundary().offer(delivery(payload=ais_payload(mmsi=0)))
        assert outcome.disposition is Disposition.QUARANTINED
        assert outcome.record.cause is QuarantineCause.RANGE
        assert outcome.envelope is None

    def test_a_non_integer_mmsi_is_a_schema_quarantine(self) -> None:
        outcome = boundary().offer(delivery(payload=ais_payload(mmsi="not-a-number")))
        assert outcome.record.cause is QuarantineCause.SCHEMA

    def test_an_impossible_latitude_is_a_range_quarantine(self) -> None:
        outcome = boundary().offer(delivery(payload=ais_payload(lat=91.0)))
        assert outcome.record.cause is QuarantineCause.RANGE

    def test_half_a_position_is_a_schema_quarantine(self) -> None:
        payload = ais_payload()
        del payload["lon"]
        outcome = boundary().offer(delivery(payload=payload))
        assert outcome.record.cause is QuarantineCause.SCHEMA

    def test_an_event_time_before_ais_existed_is_a_range_quarantine(self) -> None:
        outcome = boundary().offer(delivery(payload=ais_payload(event_ts_ms=1_000)))
        assert outcome.record.cause is QuarantineCause.RANGE

    def test_an_adapter_failure_is_a_parse_quarantine(self) -> None:
        broken = boundary(extractors={"dma": ExplodingExtractor()})
        outcome = broken.offer(delivery())
        assert outcome.record.cause is QuarantineCause.PARSE

    def test_quarantine_records_every_failure_not_just_the_first(self) -> None:
        outcome = boundary().offer(delivery(payload=ais_payload(mmsi=0, lat=99.0, lon=999.0)))
        fields = {failure.field_name for failure in outcome.record.failures}
        assert {"mmsi", "lat", "lon"} <= fields

    def test_the_most_structural_cause_decides_the_partition(self) -> None:
        """schema beats range: an operator fixes the shape before fixing the values."""
        outcome = boundary().offer(delivery(payload=ais_payload(mmsi="x", lat=99.0)))
        assert outcome.record.cause is QuarantineCause.SCHEMA


class TestPolicyRejection:
    def test_an_unregistered_source_is_policy_rejected_not_quarantined(self) -> None:
        """No licence registration means no provenance, which is a policy matter."""
        outcome = boundary().offer(
            RawDelivery(source="mystery-feed", payload=ais_payload(), received_ts_ms=T0_MS)
        )
        assert outcome.disposition is Disposition.POLICY_REJECTED
        assert outcome.record.policy == "source_registration"

    def test_a_registered_source_with_no_extractor_is_a_deployment_fault(self) -> None:
        """A missing extractor is our bug, so it raises rather than quietly dispositioning."""
        incomplete = IngestBoundary(extractors={"dma": PassthroughExtractor()})
        with pytest.raises(KeyError, match="deployment fault"):
            incomplete.offer(delivery(source="digitraffic"))


class TestIdentityEnforcement:
    def test_a_payload_is_not_a_mapping_is_a_parse_quarantine(self) -> None:
        outcome = boundary().offer(
            RawDelivery(source="dma", payload={"mmsi": 1}, received_ts_ms=T0_MS)
        )
        # mmsi present but no event_ts_ms: extraction fails -> parse
        assert outcome.disposition is Disposition.QUARANTINED
        assert outcome.record.cause is QuarantineCause.PARSE

    def test_verify_identity_detects_an_altered_row(self) -> None:
        outcome = boundary().offer(delivery())
        envelope = outcome.envelope
        assert envelope is not None
        altered = envelope.model_copy(update={"lat": 1.0})
        assert verify_identity(envelope) is True
        assert verify_identity(altered) is False


class TestConservation:
    """Pillar 1: delivered == sum of the six dispositions, always."""

    def test_every_delivery_receives_exactly_one_disposition(self) -> None:
        shared = boundary()
        payload = ais_payload()
        deliveries = [
            delivery(),  # accepted
            delivery(payload=payload),  # accepted
            delivery(payload=payload),  # duplicate
            delivery(payload=ais_payload(destination="X")),  # id collision
            delivery(payload=ais_payload(mmsi=0)),  # quarantined
            delivery(delay_minutes=40),  # deferred (new event time? no)
            RawDelivery(source="nope", payload=payload, received_ts_ms=T0_MS),  # policy
        ]
        outcomes = shared.offer_all(deliveries)
        assert len(outcomes) == len(deliveries)
        shared.counter.assert_conserved(context="mixed batch")
        assert shared.counter.delivered == len(deliveries)
        assert shared.counter.unaccounted == 0

    def test_all_six_dispositions_are_reachable(self) -> None:
        shared = boundary()
        payload = ais_payload()
        shared.offer(delivery(payload=payload, delay_minutes=1))
        shared.offer(delivery(payload=payload, delay_minutes=1))
        shared.offer(delivery(payload=ais_payload(destination="Z")))
        shared.offer(delivery(payload=ais_payload(mmsi=0)))
        shared.offer(delivery(payload=ais_payload(event_ts_ms=T0_MS + 600_000), delay_minutes=40))
        shared.offer(RawDelivery(source="nope", payload=payload, received_ts_ms=T0_MS))
        observed = {key for key, value in shared.counter.counts.items() if value}
        assert observed == set(ALL_DISPOSITIONS)

    def test_a_counter_that_loses_a_row_fails_loudly(self) -> None:
        counter = DispositionCounter()
        counter.observe_delivery(10)
        counter.observe(Disposition.ACCEPTED, 9)
        assert counter.unaccounted == 1
        with pytest.raises(ProofFailure, match="conservation violated"):
            counter.assert_conserved(context="deliberate")

    def test_counters_merge(self) -> None:
        left = DispositionCounter()
        left.observe_delivery(2)
        left.observe(Disposition.ACCEPTED, 2)
        right = DispositionCounter()
        right.observe_delivery(3)
        right.observe(Disposition.DUPLICATE, 3)
        merged = left.merge(right)
        assert merged.delivered == 5
        assert merged.counts[Disposition.DUPLICATE] == 3
        merged.assert_conserved()

    def test_the_equation_is_documented_in_full(self) -> None:
        equation = conservation_equation()
        for disposition in ALL_DISPOSITIONS:
            assert str(disposition).lower() in equation


class TestSeenIndex:
    """The dedup index must be bounded by event time, deterministically."""

    def test_entries_outside_the_window_are_evicted(self) -> None:
        index = SeenIndex(window_ms=10_000)
        index.add("a" * 32, SeenEntry("h", "d", T0_MS))
        index.add("b" * 32, SeenEntry("h", "d", T0_MS + 20_000))
        assert index.get("a" * 32) is None
        assert index.get("b" * 32) is not None

    def test_the_watermark_never_rewinds_on_late_data(self) -> None:
        index = SeenIndex(window_ms=60_000)
        index.add("a" * 32, SeenEntry("h", "d", T0_MS + 100_000))
        index.add("b" * 32, SeenEntry("h", "d", T0_MS))
        assert index.high_watermark_ms == T0_MS + 100_000

    def test_capacity_is_enforced_so_a_hot_key_cannot_exhaust_memory(self) -> None:
        index = SeenIndex(window_ms=10 * 60_000, capacity=3)
        for i in range(10):
            index.add(f"{i:032d}", SeenEntry("h", "d", T0_MS + i))
        assert len(index) == 3

    def test_invalid_configuration_is_refused(self) -> None:
        with pytest.raises(ValueError, match="window"):
            SeenIndex(window_ms=0)
        with pytest.raises(ValueError, match="capacity"):
            SeenIndex(capacity=0)

    def test_eviction_makes_an_old_duplicate_a_new_event_again(self) -> None:
        """Documented consequence of a bounded index: beyond the window, memory is gone."""
        shared = boundary(seen=SeenIndex(window_ms=60_000))
        payload = ais_payload()
        assert shared.offer(delivery(payload=payload)).disposition is Disposition.ACCEPTED
        shared.offer(delivery(payload=ais_payload(event_ts_ms=T0_MS + 300_000)))
        again = shared.offer(delivery(payload=payload))
        assert again.disposition is Disposition.ACCEPTED
