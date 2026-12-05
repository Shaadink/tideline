"""The chaos generator: scripted vessel traffic with deterministic faults.

A scenario is a YAML file describing a handful of hulls, what each one does over a few hours, and
how the feed misbehaves while it happens. This module turns that description into two things:

* a :class:`~tideline.chaos.truth_ledger.TruthLedger` recording every fact the simulated world
  contained and every delivery the pipeline was given;
* the deliveries themselves, as ordinary :class:`~tideline.ingest.envelope.RawDelivery` objects
  that go through the real ingest boundary. The pipeline is never told it is being tested.

Tracks are dead-reckoned: a hull has a position, a course and a speed, and each step moves it
along a great circle. A ``DARK_GAP`` segment moves the hull without emitting anything - the
transmitter is off, so those facts never existed. A ``PROVIDER_OUTAGE`` segment is the opposite:
the hull transmits normally and the facts exist, but an outage fault withholds them, so the ledger
records facts the pipeline never saw. Telling those two apart is the whole reason the ledger is
separate from the delivery stream.

Everything is deterministic. The same scenario file and seed produce byte-identical deliveries, so
a failing chaos run is reproducible from its scenario id alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml

from tideline.chaos.faults import (
    FaultInjector,
    FaultKind,
    FaultSpec,
    InjectionReport,
    PlannedDelivery,
)
from tideline.chaos.tenants import TenantBook
from tideline.chaos.truth_ledger import (
    BehaviourKind,
    TruthBehaviour,
    TruthDelivery,
    TruthFact,
    TruthLedger,
    TruthSource,
    TruthVessel,
    fact_identity,
)
from tideline.common.config import LanePolicy
from tideline.common.errors import ConfigError, LicenceError
from tideline.common.hashing import event_id as compute_event_id
from tideline.common.hashing import payload_hash as compute_payload_hash
from tideline.common.hashing import sha256_text
from tideline.common.licences import source_for
from tideline.common.timeutil import (
    MS_PER_HOUR,
    MS_PER_MINUTE,
    MS_PER_SECOND,
    parse_iso,
    to_epoch_ms,
)
from tideline.ingest.envelope import AisPosition, RawDelivery
from tideline.ingest.validate import DEFAULT_DEDUP_CAPACITY, DEFAULT_DEDUP_WINDOW_MS
from tideline.reference.geo import Point, destination_point
from tideline.reference.zones_h3 import OPEN_SEA_GAP_HOURS, zone_registry
from tideline.streaming.silver import (
    PROBATION_MIN_SEPARATION_MS,
    RATE_CAP_PER_VESSEL_MINUTE,
)
from tideline.streaming.vessel_processor import MIN_REPORTABLE_GAP_MS

#: Where the bundled scenario files live.
SCENARIO_DIR: Final[Path] = Path(__file__).resolve().parent / "scenarios"

#: Default event time a scenario starts at: the project's reference instant, 2026-12-02T00:00:00Z.
DEFAULT_START_ISO: Final[str] = "2026-12-02T00:00:00Z"

#: Default feed the chaos engine delivers from. Registered as SYNTHETIC fidelity.
DEFAULT_SOURCE: Final[str] = "chaos"

#: How long after its event time a well-behaved delivery arrives.
DEFAULT_DELIVERY_DELAY_SECONDS: Final[float] = 45.0

#: Positions at the start of a hull's track that no fault may touch, so the hull leaves MMSI
#: probation (two valid pings at least thirty seconds apart) before anything interesting happens.
DEFAULT_WARMUP_FACTS: Final[int] = 3

#: Micro-batch size the runner feeds the streaming stage in.
DEFAULT_BATCH_SIZE: Final[int] = 40


@dataclass(frozen=True, slots=True)
class SegmentSpec:
    """One stretch of a hull's scripted track."""

    behaviour: BehaviourKind
    minutes: float
    speed_knots: float | None = None
    course_deg: float | None = None
    draught: float | None = None
    nav_status: int | None = None
    #: SPOOF_JUMP: how far the hull is teleported at the start of the segment.
    jump_km: float = 0.0
    #: PROVIDER_OUTAGE: whether the provider backfills one withheld message on recovery,
    #: and which one: none, first, middle or last.
    backfill: str = "none"
    backfill_delay_minutes: float = 40.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SegmentSpec:
        """Build a segment from a scenario file entry."""
        data = dict(raw)
        behaviour = BehaviourKind(str(data.pop("behaviour", "UNDERWAY")).upper())
        allowed = {
            "minutes",
            "speed_knots",
            "course_deg",
            "draught",
            "nav_status",
            "jump_km",
            "backfill",
            "backfill_delay_minutes",
        }
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ConfigError(
                "unknown keys in scenario segment", behaviour=str(behaviour), keys=unknown
            )
        try:
            return cls(behaviour=behaviour, **data)
        except TypeError as exc:
            # A missing or misspelled value in a YAML file is a configuration fault, and the
            # person fixing it needs to be told which segment, not handed a constructor error.
            raise ConfigError(
                "a scenario segment is incomplete", behaviour=str(behaviour), detail=str(exc)
            ) from exc


@dataclass(frozen=True, slots=True)
class VesselSpec:
    """One hull in a scenario."""

    mmsi: int
    segments: tuple[SegmentSpec, ...]
    name: str | None = None
    imo: int | None = None
    call_sign: str | None = None
    flag: str | None = None
    ship_type: int = 80
    destination: str | None = None
    tenant: str | None = None
    lat: float = 55.6761
    lon: float = 12.5683
    course_deg: float = 183.0
    speed_knots: float = 11.4
    draught: float = 9.6
    nav_status: int = 0
    step_seconds: int = 60
    dark_gap_threshold_hours: float = OPEN_SEA_GAP_HOURS
    warmup_facts: int = DEFAULT_WARMUP_FACTS

    @property
    def vessel_key(self) -> str:
        """The stable vessel key, derived exactly as ``AisPosition.vessel_key`` derives it."""
        return f"imo:{self.imo}" if self.imo else f"mmsi:{self.mmsi}"

    @property
    def dark_gap_threshold_ms(self) -> int:
        """The declared dark-gap threshold in milliseconds."""
        return int(self.dark_gap_threshold_hours * MS_PER_HOUR)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> VesselSpec:
        """Build a vessel from a scenario file entry."""
        data = dict(raw)
        segments = tuple(
            SegmentSpec.from_mapping(entry) for entry in data.pop("segments", []) or []
        )
        if not segments:
            raise ConfigError("a scenario vessel needs at least one segment", mmsi=data.get("mmsi"))
        known = {field_name for field_name in cls.__dataclass_fields__ if field_name != "segments"}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ConfigError(
                "unknown keys in scenario vessel", mmsi=data.get("mmsi"), keys=unknown
            )
        try:
            return cls(segments=segments, **data)
        except TypeError as exc:
            raise ConfigError(
                "a scenario vessel is incomplete", mmsi=data.get("mmsi"), detail=str(exc)
            ) from exc


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """A whole chaos scenario, as loaded from its YAML file."""

    scenario: str
    title: str
    vessels: tuple[VesselSpec, ...]
    description: str = ""
    seed: int = 20261202
    source: str = DEFAULT_SOURCE
    receiver: str | None = "chaos-station"
    start_iso: str = DEFAULT_START_ISO
    delivery_delay_seconds: float = DEFAULT_DELIVERY_DELAY_SECONDS
    batch_size: int = DEFAULT_BATCH_SIZE
    faults: tuple[FaultSpec, ...] = ()
    tenants: TenantBook = field(default_factory=TenantBook)
    proves: tuple[str, ...] = ()

    @property
    def start_ts_ms(self) -> int:
        """Event time the scenario begins at."""
        return to_epoch_ms(parse_iso(self.start_iso))

    @property
    def delivery_delay_ms(self) -> int:
        """How long after its event time a well-behaved delivery arrives."""
        return int(self.delivery_delay_seconds * MS_PER_SECOND)

    def digest(self) -> str:
        """A stable digest of the scenario definition, for the proof receipt."""
        return sha256_text(
            "|".join(
                [
                    self.scenario,
                    str(self.seed),
                    self.start_iso,
                    str(len(self.vessels)),
                    ",".join(sorted(str(spec.kind) for spec in self.faults)),
                ]
            )
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ScenarioSpec:
        """Build a scenario from a parsed YAML document.

        Raises:
            ConfigError: on an unknown key or a missing scenario id, so a scenario file that has
                drifted from the loader fails loudly instead of running a weaker test.
        """
        data = dict(raw)
        try:
            scenario = str(data.pop("scenario"))
        except KeyError as exc:
            raise ConfigError("a scenario file needs a scenario id") from exc
        vessels = tuple(VesselSpec.from_mapping(entry) for entry in data.pop("vessels", []) or [])
        if not vessels:
            raise ConfigError("a scenario needs at least one vessel", scenario=scenario)
        faults = tuple(FaultSpec.from_mapping(entry) for entry in data.pop("faults", []) or [])
        data.pop("scenario_faults", None)
        tenants = TenantBook.from_mappings(data.pop("tenants", []) or [])
        proves = tuple(str(item) for item in data.pop("proves", []) or [])
        allowed = {
            "title",
            "description",
            "seed",
            "source",
            "receiver",
            "start_iso",
            "delivery_delay_seconds",
            "batch_size",
        }
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ConfigError("unknown keys in scenario file", scenario=scenario, keys=unknown)
        title = str(data.pop("title", scenario))
        try:
            return cls(
                scenario=scenario,
                title=title,
                vessels=vessels,
                faults=faults,
                tenants=tenants,
                proves=proves,
                **data,
            )
        except TypeError as exc:
            raise ConfigError(
                "a scenario file is incomplete", scenario=scenario, detail=str(exc)
            ) from exc


@dataclass(frozen=True, slots=True)
class GeneratedScenario:
    """A generated scenario: the truth, and the deliveries the pipeline will be given."""

    spec: ScenarioSpec
    ledger: TruthLedger
    deliveries: tuple[RawDelivery, ...]
    injection: InjectionReport

    @property
    def scenario(self) -> str:
        """The scenario id."""
        return self.spec.scenario

    def batches(self, size: int | None = None) -> list[tuple[RawDelivery, ...]]:
        """Split the arrival stream into micro-batches, as a streaming trigger would."""
        width = size or self.spec.batch_size
        return [
            tuple(self.deliveries[start : start + width])
            for start in range(0, len(self.deliveries), width)
        ]


def scenario_path(name: str) -> Path:
    """Return the path of a bundled scenario file.

    Raises:
        ConfigError: if there is no such scenario, naming the ones that exist.
    """
    path = SCENARIO_DIR / f"{name}.yaml"
    if not path.is_file():
        raise ConfigError(
            "unknown chaos scenario",
            scenario=name,
            known=sorted(item.stem for item in SCENARIO_DIR.glob("*.yaml")),
        )
    return path


def available_scenarios() -> tuple[str, ...]:
    """Return the ids of every bundled scenario, in order."""
    return tuple(sorted(item.stem for item in SCENARIO_DIR.glob("*.yaml")))


def load_scenario(name: str) -> ScenarioSpec:
    """Load and validate one bundled scenario by id."""
    document = yaml.safe_load(scenario_path(name).read_text(encoding="utf-8"))
    if not isinstance(document, Mapping):
        raise ConfigError("a scenario file must contain a mapping", scenario=name)
    spec = ScenarioSpec.from_mapping(document)
    if spec.scenario != name:
        raise ConfigError(
            "scenario id does not match its file name", declared=spec.scenario, file=name
        )
    return spec


def generate(spec: ScenarioSpec, *, lanes: LanePolicy | None = None) -> GeneratedScenario:
    """Generate a scenario: build the truth ledger, then the faulted delivery stream."""
    policy = LanePolicy() if lanes is None else lanes
    ledger = TruthLedger(
        scenario=spec.scenario,
        seed=spec.seed,
        params=_params(spec, policy),
    )
    _record_sources(spec, ledger)

    planned: list[PlannedDelivery] = []
    derived_faults: list[FaultSpec] = []
    for vessel in spec.vessels:
        tenant = spec.tenants.assign(vessel.mmsi, declared=vessel.tenant)
        ledger.record_vessel(
            TruthVessel(
                vessel_key=vessel.vessel_key,
                mmsi=vessel.mmsi,
                tenant=tenant.tenant_id,
                dark_gap_threshold_ms=vessel.dark_gap_threshold_ms,
                warmup_facts=vessel.warmup_facts,
                name=vessel.name,
                imo=vessel.imo,
                ship_type=vessel.ship_type,
            )
        )
        planned.extend(_build_vessel(spec, vessel, tenant.tenant_id, ledger, derived_faults))

    injector = FaultInjector(
        [*spec.faults, *derived_faults],
        scenario=spec.scenario,
        seed=spec.seed,
        start_ts_ms=spec.start_ts_ms,
    )
    delivered, injection = injector.apply(planned)

    raw: list[RawDelivery] = []
    for arrival, item in enumerate(delivered):
        delivery = RawDelivery(
            source=item.source,
            payload=dict(item.payload),
            received_ts_ms=item.received_ts_ms,
            receiver=item.receiver,
            sequence=arrival,
        )
        raw.append(delivery)
        ledger.record_delivery(
            TruthDelivery(
                delivery_seq=arrival,
                fact_id=item.fact_id,
                delivery_id=delivery.delivery_id,
                source=item.source,
                receiver=item.receiver,
                sequence=arrival,
                received_ts_ms=item.received_ts_ms,
                copy_index=item.copy_index,
                faults=item.faults,
                delivered_event_id=item.delivered_event_id,
                delivered_payload_hash=item.delivered_payload_hash,
                payload=item.payload,
                mutated=item.mutated,
                payload_structural=item.structural,
            )
        )

    _assert_declared_thresholds(spec, ledger)
    ledger.assert_consistent()
    ledger.verify()
    return GeneratedScenario(spec=spec, ledger=ledger, deliveries=tuple(raw), injection=injection)


def generate_scenario(name: str, *, lanes: LanePolicy | None = None) -> GeneratedScenario:
    """Load a bundled scenario by id and generate it."""
    return generate(load_scenario(name), lanes=lanes)


# --- internals ----------------------------------------------------------------------------


def _assert_declared_thresholds(spec: ScenarioSpec, ledger: TruthLedger) -> None:
    """Check each hull's declared dark-gap threshold holds everywhere on its track.

    The oracle derives its expectations from the *declared* threshold, while the pipeline derives
    the threshold from the zone registry at each position. If a scripted track drifts out of the
    zone its author had in mind - a hull at eleven knots leaves the Danish Straits in four hours -
    the two would disagree and the parity failure would look like a pipeline bug instead of a
    broken scenario. So the generator refuses to build such a scenario.

    Raises:
        ConfigError: naming every hull whose track crosses a threshold boundary.
    """
    zones = zone_registry()
    problems: list[str] = []
    for vessel in spec.vessels:
        declared = vessel.dark_gap_threshold_hours
        seen: set[float] = set()
        for fact in ledger.facts_for(vessel.vessel_key):
            if fact.lat is None or fact.lon is None:
                continue
            seen.add(
                zones.dark_gap_hours(Point(fact.lat, fact.lon), moored=fact.nav_status in (1, 5))
            )
        if seen != {declared}:
            problems.append(
                f"hull {vessel.vessel_key} declares a {declared} h dark-gap threshold but its "
                f"track passes through thresholds {sorted(seen)}"
            )
    if problems:
        raise ConfigError(
            "a scenario declares a dark-gap threshold its track does not hold",
            scenario=spec.scenario,
            problems=problems,
        )


def _field_bound(name: str, bound: str) -> float:
    """Return one declared bound of a canonical envelope field.

    Read from the envelope model rather than written out here, so the oracle judges payload
    validity by the contract that is actually enforced. A widened range in
    ``contracts/ais_position.v1.yaml`` reaches the oracle without anyone remembering to copy it.

    Args:
        name: the field, for example ``lat``.
        bound: ``ge`` or ``le``.

    Raises:
        ConfigError: if the field has no such bound, which would leave the oracle guessing.
    """
    for constraint in AisPosition.model_fields[name].metadata:
        value = getattr(constraint, bound, None)
        if value is not None:
            return float(value)
    raise ConfigError("envelope field declares no such bound", field=name, bound=bound)


def _params(spec: ScenarioSpec, policy: LanePolicy) -> dict[str, int]:
    """Return the rule constants the oracle needs, recorded in the ledger."""
    return {
        "event_ts_min_ms": int(_field_bound("event_ts_ms", "ge")),
        "event_ts_max_ms": int(_field_bound("event_ts_ms", "le")),
        "mmsi_min": int(_field_bound("mmsi", "ge")),
        "mmsi_max": int(_field_bound("mmsi", "le")),
        "lat_abs_max_deg": int(_field_bound("lat", "le")),
        "lon_abs_max_deg": int(_field_bound("lon", "le")),
        "imo_min": int(_field_bound("imo", "ge")),
        "imo_max": int(_field_bound("imo", "le")),
        "nav_status_max": int(_field_bound("nav_status", "le")),
        "message_type_min": int(_field_bound("message_type", "ge")),
        "message_type_max": int(_field_bound("message_type", "le")),
        "lateness_ms": policy.lateness_ms,
        "hot_threshold_ms": policy.hot_lane_threshold_ms,
        "dedup_window_ms": DEFAULT_DEDUP_WINDOW_MS,
        "dedup_capacity": DEFAULT_DEDUP_CAPACITY,
        "rate_cap_per_minute": RATE_CAP_PER_VESSEL_MINUTE,
        "probation_min_separation_ms": PROBATION_MIN_SEPARATION_MS,
        "min_reportable_gap_ms": MIN_REPORTABLE_GAP_MS,
        "open_sea_gap_ms": int(OPEN_SEA_GAP_HOURS * MS_PER_HOUR),
        "start_ts_ms": spec.start_ts_ms,
        "delivery_delay_ms": spec.delivery_delay_ms,
        "batch_size": spec.batch_size,
        "seed": spec.seed,
    }


def _source_row(source: str) -> TruthSource:
    """Describe a feed for the ledger, registered or not."""
    try:
        registration = source_for(source)
    except LicenceError:
        # An unregistered feed is a legitimate thing for a scenario to deliver from: the pipeline
        # must reject it on policy. So this is data, not an error.
        return TruthSource(source=source, registered=False)
    return TruthSource(
        source=source,
        registered=True,
        fidelity=str(registration.fidelity),
        licence=registration.licence_id,
    )


def _record_sources(spec: ScenarioSpec, ledger: TruthLedger) -> None:
    """Record the scenario's own feed and every feed its faults will deliver from."""
    ledger.record_source(_source_row(spec.source))
    for fault in spec.faults:
        if fault.kind is FaultKind.UNREGISTERED_SOURCE:
            ledger.record_source(_source_row(fault.source))


def _build_vessel(
    spec: ScenarioSpec,
    vessel: VesselSpec,
    tenant_id: str,
    ledger: TruthLedger,
    derived_faults: list[FaultSpec],
) -> list[PlannedDelivery]:
    """Walk one hull's script, recording facts and behaviours and planning deliveries."""
    planned: list[PlannedDelivery] = []
    position = Point(vessel.lat, vessel.lon)
    course = vessel.course_deg
    speed = vessel.speed_knots
    draught = vessel.draught
    nav_status = vessel.nav_status
    ts_ms = spec.start_ts_ms
    sequence = 0

    for index, segment in enumerate(vessel.segments):
        span_ms = int(segment.minutes * MS_PER_MINUTE)
        segment_start_ms = ts_ms
        course = segment.course_deg if segment.course_deg is not None else course
        speed = segment.speed_knots if segment.speed_knots is not None else speed
        draught = segment.draught if segment.draught is not None else draught
        nav_status = segment.nav_status if segment.nav_status is not None else nav_status
        if segment.jump_km:
            position = destination_point(position, course, segment.jump_km)

        if segment.behaviour is BehaviourKind.DARK_GAP:
            # The transmitter is off. The hull still moves, so when it reappears its position is
            # consistent with the time that passed - which is what makes the gap plausible rather
            # than an obvious hole in the data.
            position = _advance(position, course, speed, span_ms)
            ts_ms = segment_start_ms + span_ms
        else:
            step_ms = vessel.step_seconds * MS_PER_SECOND
            while ts_ms < segment_start_ms + span_ms:
                fact = _make_fact(
                    spec=spec,
                    vessel=vessel,
                    tenant_id=tenant_id,
                    sequence=sequence,
                    event_ts_ms=ts_ms,
                    position=position,
                    course=course,
                    speed=speed,
                    draught=draught,
                    nav_status=nav_status,
                    behaviour=segment.behaviour,
                )
                ledger.record_fact(fact)
                planned.append(
                    PlannedDelivery(
                        fact_id=fact.fact_id,
                        mmsi=vessel.mmsi,
                        event_ts_ms=ts_ms,
                        received_ts_ms=ts_ms + spec.delivery_delay_ms,
                        payload=fact.payload,
                        source=spec.source,
                        receiver=spec.receiver,
                        protected=sequence < vessel.warmup_facts,
                    )
                )
                sequence += 1
                position = _advance(position, course, speed, step_ms)
                ts_ms += step_ms

        ledger.record_behaviour(
            TruthBehaviour(
                behaviour_id=f"{spec.scenario}:{vessel.mmsi}:{index}",
                scenario=spec.scenario,
                vessel_key=vessel.vessel_key,
                mmsi=vessel.mmsi,
                kind=segment.behaviour,
                from_ts_ms=segment_start_ms,
                to_ts_ms=segment_start_ms + span_ms,
                expect_finding=_expects_finding(segment, vessel),
                detail={
                    "speed_knots": speed,
                    "course_deg": course,
                    "threshold_ms": vessel.dark_gap_threshold_ms,
                    "backfill": segment.backfill,
                },
            )
        )

        if segment.behaviour is BehaviourKind.PROVIDER_OUTAGE:
            # The hull transmits throughout; the provider is what fails. Deriving the outage fault
            # from the declared segment keeps intent and injection from drifting apart - a
            # scenario cannot claim an outage and then forget to withhold the messages.
            derived_faults.append(
                FaultSpec(
                    kind=FaultKind.OUTAGE,
                    probability=1.0,
                    mmsi=vessel.mmsi,
                    from_minute=(segment_start_ms - spec.start_ts_ms) / MS_PER_MINUTE,
                    # One millisecond short of the segment end: the fact at exactly the boundary
                    # belongs to the next segment and must still be delivered.
                    to_minute=(segment_start_ms + span_ms - 1 - spec.start_ts_ms) / MS_PER_MINUTE,
                    backfill=segment.backfill,
                    backfill_delay_minutes=segment.backfill_delay_minutes,
                    note=f"derived from the PROVIDER_OUTAGE segment of {vessel.mmsi}",
                )
            )

    return planned


def _expects_finding(segment: SegmentSpec, vessel: VesselSpec) -> bool:
    """Say whether this segment should still leave a dark-gap finding standing.

    The span alone is not enough, and assuming it was is a mistake this check caught in s04. A
    provider that backfills one withheld message from the *middle* of the hole splits it into two
    halves, and if neither half reaches the hull's threshold then the correct final answer is no
    finding at all - the platform must publish one and then withdraw it. Backfilling an edge
    message leaves the hole essentially intact.
    """
    if not segment.behaviour.produces_silence:
        return False
    span_ms = int(segment.minutes * MS_PER_MINUTE)
    if segment.behaviour is BehaviourKind.PROVIDER_OUTAGE and segment.backfill == "middle":
        span_ms //= 2
    return span_ms >= vessel.dark_gap_threshold_ms


def _advance(position: Point, course_deg: float, speed_knots: float, span_ms: int) -> Point:
    """Dead-reckon a hull forward along its course."""
    if speed_knots <= 0 or span_ms <= 0:
        return position
    distance_km = speed_knots * 1.852 * (span_ms / MS_PER_HOUR)
    return destination_point(position, course_deg, distance_km)


def _make_fact(
    *,
    spec: ScenarioSpec,
    vessel: VesselSpec,
    tenant_id: str,
    sequence: int,
    event_ts_ms: int,
    position: Point,
    course: float,
    speed: float,
    draught: float,
    nav_status: int,
    behaviour: BehaviourKind,
) -> TruthFact:
    """Build one fact and its canonical payload."""
    lat = round(position.lat, 5)
    lon = round(position.lon, 5)
    sog = round(speed, 1)
    cog = round(course % 360.0, 1)
    payload: dict[str, Any] = {
        "mmsi": vessel.mmsi,
        "event_ts_ms": event_ts_ms,
        "lat": lat,
        "lon": lon,
        "sog": sog,
        "cog": cog,
        "heading": int(cog) % 360,
        "nav_status": nav_status,
        "ship_type": vessel.ship_type,
        "draught": round(draught, 1),
        "message_type": 1,
    }
    if vessel.imo is not None:
        payload["imo"] = vessel.imo
    if vessel.name is not None:
        payload["vessel_name"] = vessel.name
    if vessel.call_sign is not None:
        payload["call_sign"] = vessel.call_sign
    if vessel.flag is not None:
        payload["flag"] = vessel.flag
    if vessel.destination is not None:
        payload["destination"] = vessel.destination

    return TruthFact(
        fact_id=fact_identity(scenario=spec.scenario, mmsi=vessel.mmsi, sequence=sequence),
        scenario=spec.scenario,
        vessel_key=vessel.vessel_key,
        mmsi=vessel.mmsi,
        tenant=tenant_id,
        sequence=sequence,
        event_ts_ms=event_ts_ms,
        behaviour=behaviour,
        event_id=compute_event_id(
            source=spec.source,
            mmsi=vessel.mmsi,
            event_ts_ms=event_ts_ms,
            lat=lat,
            lon=lon,
            sog=sog,
            cog=cog,
        ),
        payload_hash=compute_payload_hash(payload),
        payload=payload,
        lat=lat,
        lon=lon,
        sog=sog,
        cog=cog,
        nav_status=nav_status,
        draught=round(draught, 1),
    )
