"""Tests for deterministic fault injection.

Two things are being checked throughout: that each fault does what it claims, and that it does it
reproducibly. A chaos harness whose faults drift between runs cannot support a proof - a failure
you cannot reproduce is a failure you will eventually re-roll until it passes.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from tests.factories import T0_MS
from tideline.chaos.faults import (
    CORRUPTIONS,
    UNREGISTERED_SOURCE_ID,
    FaultInjector,
    FaultKind,
    FaultSpec,
    PlannedDelivery,
)
from tideline.common.timeutil import MS_PER_MINUTE

pytestmark = pytest.mark.unit

SCENARIO = "t02"
SEED = 20261202


def planned(
    *, count: int = 20, mmsi: int = 219000001, protected: int = 0, step_minutes: float = 1.0
) -> list[PlannedDelivery]:
    """Return a clean delivery stream of *count* positions, one per step."""
    stream: list[PlannedDelivery] = []
    for index in range(count):
        event_ts_ms = T0_MS + int(index * step_minutes * MS_PER_MINUTE)
        stream.append(
            PlannedDelivery(
                fact_id=f"fact-{index:04d}",
                mmsi=mmsi,
                event_ts_ms=event_ts_ms,
                received_ts_ms=event_ts_ms + 45_000,
                payload={
                    "mmsi": mmsi,
                    "event_ts_ms": event_ts_ms,
                    "lat": 55.0 + index * 0.01,
                    "lon": 12.0,
                    "sog": 11.4,
                    "cog": 183.0,
                    "heading": 183,
                },
                source="chaos",
                protected=index < protected,
            )
        )
    return stream


def inject(specs: Sequence[FaultSpec], stream: list[PlannedDelivery] | None = None):
    """Apply specs to a default stream and return the result and report."""
    items = planned() if stream is None else stream
    injector = FaultInjector(specs, scenario=SCENARIO, seed=SEED, start_ts_ms=T0_MS)
    return injector.apply(items)


class TestSpec:
    """Scenario files are validated, not trusted."""

    def test_an_unknown_kind_names_the_known_ones(self) -> None:
        with pytest.raises(ValueError, match="unknown fault kind"):
            FaultSpec.from_mapping({"kind": "EARTHQUAKE"})

    def test_an_unknown_key_is_refused(self) -> None:
        # A typo in a scenario file would otherwise be a fault that silently never fires.
        with pytest.raises(ValueError, match="unknown keys"):
            FaultSpec.from_mapping({"kind": "DROP", "probabilty": 0.5})

    @pytest.mark.parametrize(
        "payload",
        [
            {"kind": "DROP", "probability": 1.5},
            {"kind": "DUPLICATE", "copies": 0},
            {"kind": "REORDER", "window": 1},
            {"kind": "OUTAGE", "backfill": "sometimes"},
        ],
    )
    def test_out_of_range_knobs_are_refused(self, payload: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            FaultSpec.from_mapping(payload)

    def test_a_valid_spec_round_trips_to_a_row(self) -> None:
        spec = FaultSpec.from_mapping({"kind": "LATE", "probability": 0.5, "note": "slow"})
        row = spec.to_row()
        assert row["kind"] == "LATE"
        assert row["probability"] == 0.5
        assert row["note"] == "slow"


class TestDeterminism:
    """The same scenario must produce the same faults everywhere."""

    def test_two_injectors_with_the_same_seed_agree(self) -> None:
        specs = [
            FaultSpec(kind=FaultKind.DUPLICATE, probability=0.4, copies=3),
            FaultSpec(kind=FaultKind.DROP, probability=0.2),
            FaultSpec(kind=FaultKind.LATE, probability=0.3),
        ]
        first, _ = inject(specs)
        second, _ = inject(specs)
        assert [(item.fact_id, item.copy_index, item.received_ts_ms) for item in first] == [
            (item.fact_id, item.copy_index, item.received_ts_ms) for item in second
        ]

    def test_a_different_seed_produces_different_faults(self) -> None:
        specs = [FaultSpec(kind=FaultKind.DROP, probability=0.5)]
        first, _ = inject(specs)
        other = FaultInjector(specs, scenario=SCENARIO, seed=SEED + 1, start_ts_ms=T0_MS)
        second, _ = other.apply(planned())
        assert [item.fact_id for item in first] != [item.fact_id for item in second]

    def test_the_arrival_stream_is_ordered_by_received_time(self) -> None:
        stream, _ = inject([FaultSpec(kind=FaultKind.LATE, probability=0.5)])
        assert [item.received_ts_ms for item in stream] == sorted(
            item.received_ts_ms for item in stream
        )


class TestProtection:
    """Warm-up deliveries are out of bounds for every fault."""

    @pytest.mark.parametrize(
        "kind",
        [
            FaultKind.DROP,
            FaultKind.DUPLICATE,
            FaultKind.CORRUPT,
            FaultKind.LATE,
            FaultKind.ID_COLLISION,
            FaultKind.UNREGISTERED_SOURCE,
            FaultKind.OUTAGE,
        ],
    )
    def test_no_fault_touches_a_protected_delivery(self, kind: FaultKind) -> None:
        stream, _ = inject([FaultSpec(kind=kind, probability=1.0)], planned(count=10, protected=3))
        warmup = [item for item in stream if item.protected]
        assert len(warmup) == 3
        assert all(not item.faults for item in warmup)
        assert all(item.source == "chaos" for item in warmup)


class TestEachFault:
    """One class of misbehaviour at a time."""

    def test_duplicate_adds_copies_with_the_same_payload_hash(self) -> None:
        stream, report = inject([FaultSpec(kind=FaultKind.DUPLICATE, probability=1.0, copies=3)])
        assert len(stream) == 60
        assert report.counts[str(FaultKind.DUPLICATE)] == 40
        by_fact: dict[str, list[PlannedDelivery]] = {}
        for item in stream:
            by_fact.setdefault(item.fact_id, []).append(item)
        for copies in by_fact.values():
            assert len(copies) == 3
            assert len({item.delivered_payload_hash for item in copies}) == 1
            assert len({item.delivered_event_id for item in copies}) == 1

    def test_drop_removes_deliveries_and_records_it(self) -> None:
        stream, report = inject([FaultSpec(kind=FaultKind.DROP, probability=1.0)])
        assert stream == []
        assert report.counts[str(FaultKind.DROP)] == 20
        assert report.dropped == 20

    def test_late_pushes_arrival_past_the_hot_threshold(self) -> None:
        stream, _ = inject([FaultSpec(kind=FaultKind.LATE, probability=1.0, extra_minutes=25.0)])
        for item in stream:
            assert item.received_ts_ms - item.event_ts_ms == 45_000 + 25 * MS_PER_MINUTE
            assert str(FaultKind.LATE) in item.faults

    def test_id_collision_keeps_the_identity_and_changes_the_hash(self) -> None:
        # The only way to construct a genuine collision: change a field that does not feed
        # event_id (architecture rule 4) and leave the ones that do alone.
        stream, _ = inject([FaultSpec(kind=FaultKind.ID_COLLISION, probability=1.0)])
        assert len(stream) == 40
        originals = {item.fact_id: item for item in stream if item.copy_index == 0}
        clashes = [item for item in stream if item.copy_index >= 100]
        assert len(clashes) == 20
        for clash in clashes:
            original = originals[clash.fact_id]
            assert clash.delivered_event_id == original.delivered_event_id
            assert clash.delivered_payload_hash != original.delivered_payload_hash
            assert clash.mutated

    def test_corrupt_damages_a_field_the_contract_checks(self) -> None:
        stream, report = inject([FaultSpec(kind=FaultKind.CORRUPT, probability=1.0)])
        assert report.counts[str(FaultKind.CORRUPT)] == 20
        for item in stream:
            payload = item.payload
            damaged = (
                "mmsi" not in payload
                or abs(float(payload.get("lat", 0.0))) > 90.0
                or float(payload.get("sog", 0.0)) > 102.3
                or int(payload.get("event_ts_ms", T0_MS)) < 1_000_000
            )
            assert damaged, payload

    def test_every_corruption_variant_is_reachable(self) -> None:
        # With twenty deliveries and four variants, a variant that never fires would mean the
        # chaos suite silently stopped testing a rejection path.
        stream, _ = inject([FaultSpec(kind=FaultKind.CORRUPT, probability=1.0)], planned(count=200))
        seen: set[str] = set()
        for item in stream:
            payload = item.payload
            if "mmsi" not in payload:
                seen.add("missing_mmsi")
            elif abs(float(payload.get("lat", 0.0))) > 90.0:
                seen.add("latitude_out_of_range")
            elif float(payload.get("sog", 0.0)) > 102.3:
                seen.add("speed_out_of_range")
            else:
                seen.add("impossible_event_time")
        assert seen == set(CORRUPTIONS)

    def test_unregistered_source_reroutes_the_delivery(self) -> None:
        stream, _ = inject([FaultSpec(kind=FaultKind.UNREGISTERED_SOURCE, probability=1.0)])
        assert all(item.source == UNREGISTERED_SOURCE_ID for item in stream)

    def test_a_damaged_payload_has_no_computable_identity(self) -> None:
        item = planned(count=1)[0]
        broken = item.with_fault(FaultKind.CORRUPT, payload={"lat": 55.0})
        assert broken.delivered_event_id == ""


class TestOutage:
    """A provider that goes down, and what it does on the way back."""

    def test_an_outage_withholds_its_whole_window(self) -> None:
        stream, report = inject(
            [FaultSpec(kind=FaultKind.OUTAGE, probability=1.0, from_minute=5, to_minute=9)]
        )
        minutes = sorted((item.event_ts_ms - T0_MS) // MS_PER_MINUTE for item in stream)
        assert minutes == [0, 1, 2, 3, 4, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19]
        assert report.counts[str(FaultKind.OUTAGE)] == 5

    @pytest.mark.parametrize(
        ("backfill", "expected_minute"),
        [("first", 5), ("middle", 7), ("last", 9)],
    )
    def test_backfill_returns_one_withheld_message_late(
        self, backfill: str, expected_minute: int
    ) -> None:
        stream, _ = inject(
            [
                FaultSpec(
                    kind=FaultKind.OUTAGE,
                    probability=1.0,
                    from_minute=5,
                    to_minute=9,
                    backfill=backfill,
                    backfill_delay_minutes=40.0,
                )
            ]
        )
        recovered = [item for item in stream if str(FaultKind.OUTAGE) in item.faults]
        assert len(recovered) == 1
        only = recovered[0]
        assert (only.event_ts_ms - T0_MS) // MS_PER_MINUTE == expected_minute
        assert only.received_ts_ms == only.event_ts_ms + 40 * MS_PER_MINUTE
        assert str(FaultKind.LATE) in only.faults

    def test_an_outage_restricted_to_one_hull_spares_the_others(self) -> None:
        stream = planned(count=10, mmsi=219000001) + planned(count=10, mmsi=538000202)
        result, _ = inject(
            [FaultSpec(kind=FaultKind.OUTAGE, probability=1.0, mmsi=219000001)], stream
        )
        assert {item.mmsi for item in result} == {538000202}


class TestReorder:
    """Arrival order, scrambled on purpose."""

    def test_reorder_changes_the_order_but_not_the_contents(self) -> None:
        stream, _ = inject([FaultSpec(kind=FaultKind.REORDER, window=5)])
        assert len(stream) == 20
        assert {item.fact_id for item in stream} == {f"fact-{index:04d}" for index in range(20)}
        assert [item.fact_id for item in stream] != sorted(item.fact_id for item in stream)

    def test_reorder_is_deterministic(self) -> None:
        first, _ = inject([FaultSpec(kind=FaultKind.REORDER, window=4)])
        second, _ = inject([FaultSpec(kind=FaultKind.REORDER, window=4)])
        assert [item.fact_id for item in first] == [item.fact_id for item in second]


class TestReport:
    """What the injector hands to the proof receipt."""

    def test_the_report_accounts_for_every_offered_delivery(self) -> None:
        _, report = inject(
            [
                FaultSpec(kind=FaultKind.DROP, probability=0.5),
                FaultSpec(kind=FaultKind.DUPLICATE, probability=0.5, copies=2),
            ]
        )
        assert report.offered == 20
        assert report.accounted >= report.offered
        assert set(report.to_row()) == {"offered", "delivered", "dropped", "counts"}

    def test_no_faults_means_an_untouched_stream(self) -> None:
        stream, report = inject([])
        assert [item.faults for item in stream] == [()] * 20
        assert report.counts == {}
        assert report.dropped == 0
