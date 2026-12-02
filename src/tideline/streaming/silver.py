"""Silver: normalised, enriched, per-vessel position facts.

Bronze records what arrived. Silver records what it means, in the form the detectors consume. The
enrichment is deliberately modest and entirely deterministic — reference-data joins and arithmetic
on the previous position of the same hull. No model, no clock, no network.

What Silver adds, and why each one exists:

* **Per-vessel continuity.** Gap since the previous position, distance run, bearing and the speed
  that movement implies. Every movement detector in the product is a predicate over these four
  numbers, so they are computed once, here, rather than re-derived in each detector from a
  different definition of distance.
* **Geographic context.** Zone ids, the dark-gap threshold that applies at this position, the port
  or terminal the vessel is in, and whether it is in an anchorage. The threshold rides on the row
  because the dark-gap detector must use the threshold that applied *where the vessel went silent*,
  not where it is now.
* **Two admission gates**, both of which mark rather than drop. A row that fails a gate still
  becomes a Silver fact, carrying the reason it is not eligible for detection. Dropping it would
  break the conservation equation; hiding the reason would make an investigator's "why was there no
  alert?" unanswerable.

  - **Rate cap**: at most 40 positions per vessel per event-minute after de-duplication. A
    transmitter reporting faster than that is either faulty or being used to flood the pipeline,
    and either way the excess adds no information while it does add cost.
  - **MMSI probation**: a previously unseen MMSI is provisional until it has produced two positions
    at least 30 seconds apart. A single ping from a new MMSI is the signature of both a decoding
    artefact and an identity-cloning probe, and alerting on one would make the clone detector
    unusable. Probation lapses after 30 minutes of silence, because MMSI values are recycled and a
    long-dormant number reappearing deserves the same scepticism as a new one.

De-duplication is **not** done here: identity and duplicates are settled at the ingest boundary
(``ingest/validate.py``), and doing it twice with two definitions is how two components come to
disagree about how many events there were.

Per-vessel state is bounded. It is evicted on event time, never on wall-clock time, so a replay of
historical data behaves exactly as the live stream did, and it has a hard capacity so a flood of
spoofed MMSI values cannot exhaust memory.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from tideline.common.hashing import multiset_digest
from tideline.common.timeutil import (
    MS_PER_HOUR,
    MS_PER_MINUTE,
    from_epoch_ms,
    minute_bucket_ms,
)
from tideline.ingest.envelope import AisPosition
from tideline.reference.geo import (
    H3_RES_PORT,
    H3_RES_STS,
    H3_RES_ZONE,
    Point,
    haversine_km,
    implied_speed_knots,
    initial_bearing_deg,
)
from tideline.reference.ports import Port, PortRegistry, port_registry
from tideline.reference.zones_h3 import ZoneRegistry, zone_registry

#: Version of the Silver row layout, carried on every row so a reader can tell what it is holding.
SILVER_SCHEMA_VERSION: Final[int] = 1

#: Positions admitted per vessel per event-minute after de-duplication (CLAUDE.md).
RATE_CAP_PER_VESSEL_MINUTE: Final[int] = 40

#: Positions a new MMSI must produce before it leaves probation.
PROBATION_MIN_PINGS: Final[int] = 2

#: Minimum separation between those positions.
PROBATION_MIN_SEPARATION_MS: Final[int] = 30 * 1_000

#: Silence after which an MMSI returns to probation, because MMSI values are recycled.
PROBATION_TTL_MS: Final[int] = 30 * MS_PER_MINUTE

#: Event-time horizon beyond which per-vessel state is forgotten.
STATE_HORIZON_MS: Final[int] = 12 * MS_PER_HOUR

#: Hard cap on tracked vessels, so a flood of spoofed MMSI values cannot exhaust memory.
STATE_CAPACITY: Final[int] = 250_000


class Suppression(StrEnum):
    """Why a Silver row is not eligible for detection.

    A row always exists; this records what it may not be used for and why.
    """

    RATE_CAPPED = "RATE_CAPPED"
    MMSI_PROBATION = "MMSI_PROBATION"
    NO_POSITION = "NO_POSITION"

    @property
    def is_quality_gate(self) -> bool:
        """True for the two admission gates, as opposed to a row that simply has no position."""
        return self in (Suppression.RATE_CAPPED, Suppression.MMSI_PROBATION)


@dataclass(slots=True)
class VesselState:
    """Per-vessel state needed to normalise the next position for that hull.

    Mutable by design and owned by exactly one :class:`SilverNormaliser`, which is itself owned by
    one partition. Kafka keys by MMSI as reported, so every position for a hull reaches the same
    partition and therefore the same instance of this state.
    """

    mmsi: int
    last_event_ts_ms: int
    last_lat: float | None = None
    last_lon: float | None = None
    last_sog: float | None = None
    last_position_ts_ms: int | None = None
    first_ping_ts_ms: int | None = None
    pings: int = 0
    confirmed: bool = False
    minute_bucket_ms: int = -1
    minute_count: int = 0
    rows: int = 0

    @property
    def last_point(self) -> Point | None:
        """The previous position for this hull, if there was one."""
        if self.last_lat is None or self.last_lon is None:
            return None
        return Point(self.last_lat, self.last_lon)


@dataclass(frozen=True, slots=True)
class SilverRow:
    """One normalised, enriched position fact."""

    # identity and provenance
    event_id: str
    payload_hash: str
    vessel_key: str
    mmsi: int
    imo: int | None
    vessel_name: str | None
    call_sign: str | None
    flag: str | None
    ship_type: int | None
    source: str
    source_fidelity: str
    licence: str

    # time
    event_ts_ms: int
    received_ts_ms: int
    dt: str
    hour: int

    # kinematics as reported
    lat: float | None
    lon: float | None
    sog: float | None
    cog: float | None
    heading: int | None
    nav_status: int | None
    draught: float | None
    destination: str | None

    # derived continuity
    gap_ms: int | None
    distance_km: float | None
    bearing_deg: float | None
    implied_speed_knots: float | None
    out_of_order: bool

    # geographic context
    h3_sts: str | None
    h3_port: str | None
    h3_zone: str | None
    zone_ids: tuple[str, ...]
    dark_gap_threshold_hours: float | None
    in_elevated_risk_zone: bool
    port_locode: str | None
    port_kind: str | None
    in_anchorage: bool

    # classification
    is_tanker: bool
    is_cargo: bool
    is_moored_or_anchored: bool
    is_synthetic: bool

    # admission
    eligible_for_detection: bool
    suppressions: tuple[Suppression, ...]
    provisional: bool
    silver_schema_version: int = SILVER_SCHEMA_VERSION

    def to_row(self) -> dict[str, Any]:
        """Return the Delta/Postgres row form, with enum and tuple fields rendered plainly."""
        return {
            "event_id": self.event_id,
            "payload_hash": self.payload_hash,
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "imo": self.imo,
            "vessel_name": self.vessel_name,
            "call_sign": self.call_sign,
            "flag": self.flag,
            "ship_type": self.ship_type,
            "source": self.source,
            "source_fidelity": self.source_fidelity,
            "licence": self.licence,
            "event_ts_ms": self.event_ts_ms,
            "received_ts_ms": self.received_ts_ms,
            "dt": self.dt,
            "hour": self.hour,
            "lat": self.lat,
            "lon": self.lon,
            "sog": self.sog,
            "cog": self.cog,
            "heading": self.heading,
            "nav_status": self.nav_status,
            "draught": self.draught,
            "destination": self.destination,
            "gap_ms": self.gap_ms,
            "distance_km": self.distance_km,
            "bearing_deg": self.bearing_deg,
            "implied_speed_knots": self.implied_speed_knots,
            "out_of_order": self.out_of_order,
            "h3_sts": self.h3_sts,
            "h3_port": self.h3_port,
            "h3_zone": self.h3_zone,
            "zone_ids": list(self.zone_ids),
            "dark_gap_threshold_hours": self.dark_gap_threshold_hours,
            "in_elevated_risk_zone": self.in_elevated_risk_zone,
            "port_locode": self.port_locode,
            "port_kind": self.port_kind,
            "in_anchorage": self.in_anchorage,
            "is_tanker": self.is_tanker,
            "is_cargo": self.is_cargo,
            "is_moored_or_anchored": self.is_moored_or_anchored,
            "is_synthetic": self.is_synthetic,
            "eligible_for_detection": self.eligible_for_detection,
            "suppressions": [str(reason) for reason in self.suppressions],
            "provisional": self.provisional,
            "silver_schema_version": self.silver_schema_version,
        }


@dataclass(frozen=True, slots=True)
class SilverBatch:
    """A normalised batch and the counters that account for it."""

    rows: tuple[SilverRow, ...]
    offered: int
    suppressed_by: Mapping[str, int] = field(default_factory=dict)

    @property
    def eligible(self) -> tuple[SilverRow, ...]:
        """The rows the detectors may act on."""
        return tuple(row for row in self.rows if row.eligible_for_detection)

    @property
    def suppressed(self) -> tuple[SilverRow, ...]:
        """The rows that exist but are not eligible for detection."""
        return tuple(row for row in self.rows if not row.eligible_for_detection)

    @property
    def unaccounted(self) -> int:
        """Rows offered but not produced. Must always be zero: Silver marks, never drops."""
        return self.offered - len(self.rows)


class SilverNormaliser:
    """Turns envelopes into Silver rows, carrying bounded per-vessel state.

    Deterministic: the same envelopes in the same order always produce the same rows, including the
    same suppressions. It reads no clock — every time comparison is between event times carried by
    the data.
    """

    __slots__ = (
        "_capacity",
        "_horizon",
        "_ports",
        "_rate_cap",
        "_state",
        "_suppressed_by",
        "_zones",
    )

    def __init__(
        self,
        *,
        ports: PortRegistry | None = None,
        zones: ZoneRegistry | None = None,
        rate_cap_per_minute: int = RATE_CAP_PER_VESSEL_MINUTE,
        state_horizon_ms: int = STATE_HORIZON_MS,
        state_capacity: int = STATE_CAPACITY,
    ) -> None:
        """Create a normaliser.

        Args:
            ports: port registry; the shared bundled one by default.
            zones: zone registry; the shared bundled one by default.
            rate_cap_per_minute: positions admitted per vessel per event-minute.
            state_horizon_ms: event-time horizon beyond which per-vessel state is forgotten.
            state_capacity: hard cap on tracked vessels.

        Raises:
            ValueError: if any bound is not positive.
        """
        if rate_cap_per_minute <= 0:
            raise ValueError("rate cap must be positive")
        if state_horizon_ms <= 0:
            raise ValueError("state horizon must be positive")
        if state_capacity <= 0:
            raise ValueError("state capacity must be positive")
        # Explicit `is None`, never `or`: an empty registry is falsy and would be replaced by the
        # bundled one, silently re-enriching rows a caller meant to leave unenriched.
        self._ports = port_registry() if ports is None else ports
        self._zones = zone_registry() if zones is None else zones
        self._rate_cap = rate_cap_per_minute
        self._horizon = state_horizon_ms
        self._capacity = state_capacity
        self._state: dict[int, VesselState] = {}
        self._suppressed_by: dict[str, int] = {}

    @property
    def tracked_vessels(self) -> int:
        """How many hulls currently have state."""
        return len(self._state)

    @property
    def suppressed_by(self) -> dict[str, int]:
        """Running totals of suppression reasons."""
        return dict(self._suppressed_by)

    def state_for(self, mmsi: int) -> VesselState | None:
        """Return the state for one hull, or None."""
        return self._state.get(mmsi)

    def normalise(self, envelope: AisPosition) -> SilverRow:
        """Normalise and enrich one envelope into exactly one Silver row."""
        state = self._state.get(envelope.mmsi)
        out_of_order = state is not None and envelope.event_ts_ms < state.last_event_ts_ms

        suppressions: list[Suppression] = []
        # The envelope validator guarantees both coordinates or neither, so this is the same
        # test as `has_position` written in a form the type checker can follow.
        point: Point | None = None
        if envelope.lat is not None and envelope.lon is not None:
            point = Point(envelope.lat, envelope.lon)
        if point is None:
            suppressions.append(Suppression.NO_POSITION)

        gap_ms, distance_km, bearing_deg, implied_knots = self._continuity(
            state, envelope, point, out_of_order=out_of_order
        )

        context = self._context(point, envelope)

        if state is None:
            state = VesselState(mmsi=envelope.mmsi, last_event_ts_ms=envelope.event_ts_ms)
            self._state[envelope.mmsi] = state
            self._evict(envelope.event_ts_ms)

        if not self._admit_rate(state, envelope.event_ts_ms, out_of_order=out_of_order):
            suppressions.append(Suppression.RATE_CAPPED)

        provisional = not self._advance_probation(state, envelope, has_position=point is not None)
        if provisional:
            suppressions.append(Suppression.MMSI_PROBATION)

        if not out_of_order:
            self._advance_position(state, envelope, point)

        for reason in suppressions:
            self._suppressed_by[str(reason)] = self._suppressed_by.get(str(reason), 0) + 1

        return SilverRow(
            event_id=envelope.event_id,
            payload_hash=envelope.payload_hash,
            vessel_key=envelope.vessel_key,
            mmsi=envelope.mmsi,
            imo=envelope.imo,
            vessel_name=envelope.vessel_name,
            call_sign=envelope.call_sign,
            flag=envelope.flag,
            ship_type=envelope.ship_type,
            source=envelope.source,
            source_fidelity=str(envelope.source_fidelity),
            licence=envelope.licence,
            event_ts_ms=envelope.event_ts_ms,
            received_ts_ms=envelope.received_ts_ms,
            dt=_date_partition(envelope),
            hour=_hour_partition(envelope),
            lat=envelope.lat,
            lon=envelope.lon,
            sog=envelope.sog,
            cog=envelope.cog,
            heading=envelope.heading,
            nav_status=envelope.nav_status,
            draught=envelope.draught,
            destination=envelope.destination,
            gap_ms=gap_ms,
            distance_km=distance_km,
            bearing_deg=bearing_deg,
            implied_speed_knots=implied_knots,
            out_of_order=out_of_order,
            h3_sts=context.h3_sts,
            h3_port=context.h3_port,
            h3_zone=context.h3_zone,
            zone_ids=context.zone_ids,
            dark_gap_threshold_hours=context.dark_gap_threshold_hours,
            in_elevated_risk_zone=context.in_elevated_risk_zone,
            port_locode=context.port_locode,
            port_kind=context.port_kind,
            in_anchorage=context.in_anchorage,
            is_tanker=envelope.is_tanker,
            is_cargo=envelope.is_cargo,
            is_moored_or_anchored=envelope.is_moored_or_anchored,
            is_synthetic=envelope.is_synthetic,
            eligible_for_detection=not suppressions,
            suppressions=tuple(suppressions),
            provisional=provisional,
        )

    def normalise_all(self, envelopes: Sequence[AisPosition]) -> SilverBatch:
        """Normalise a batch, preserving input order, and account for every row."""
        rows = tuple(self.normalise(envelope) for envelope in envelopes)
        return SilverBatch(rows=rows, offered=len(envelopes), suppressed_by=self.suppressed_by)

    # --- internals -------------------------------------------------------------------------

    def _continuity(
        self,
        state: VesselState | None,
        envelope: AisPosition,
        point: Point | None,
        *,
        out_of_order: bool,
    ) -> tuple[int | None, float | None, float | None, float | None]:
        """Return gap, distance, bearing and implied speed against the previous position.

        An out-of-order row gets none of them: measuring a run against a position recorded *after*
        it would produce a negative gap and an implied speed with no physical meaning, and the
        spoof detector would read that as a teleport.
        """
        if state is None or out_of_order:
            return (None, None, None, None)
        gap_ms: int | None = envelope.event_ts_ms - state.last_event_ts_ms
        previous = state.last_point
        if point is None or previous is None or state.last_position_ts_ms is None:
            return (gap_ms, None, None, None)
        position_gap_ms = envelope.event_ts_ms - state.last_position_ts_ms
        distance_km = haversine_km(previous, point)
        bearing = initial_bearing_deg(previous, point) if distance_km > 0 else None
        knots = implied_speed_knots(previous, point, position_gap_ms / 1000.0)
        return (gap_ms, distance_km, bearing, knots)

    def _context(self, point: Point | None, envelope: AisPosition) -> _GeoContext:
        """Join the reference data for one position."""
        if point is None:
            return _GeoContext()
        zones = self._zones.at(point)
        harbour = self._ports.harbour_at(point)
        anchorage = self._ports.anchorage_at(point)
        place: Port | None = harbour if harbour is not None else anchorage
        return _GeoContext(
            h3_sts=point.cell(H3_RES_STS),
            h3_port=point.cell(H3_RES_PORT),
            h3_zone=point.cell(H3_RES_ZONE),
            zone_ids=tuple(zone.zone_id for zone in zones),
            dark_gap_threshold_hours=self._zones.dark_gap_hours(
                point, moored=envelope.is_moored_or_anchored
            ),
            in_elevated_risk_zone=any(zone.kind.is_elevated_risk for zone in zones),
            port_locode=place.locode if place is not None else None,
            port_kind=str(place.kind) if place is not None else None,
            in_anchorage=anchorage is not None,
        )

    def _admit_rate(self, state: VesselState, event_ts_ms: int, *, out_of_order: bool) -> bool:
        """Count this row against the vessel's event-minute budget and say whether it fits.

        Out-of-order rows are not counted: they belong to a minute whose budget was spent long ago,
        and charging them to the current minute would let one late burst suppress live positions.
        """
        if out_of_order:
            return True
        bucket = minute_bucket_ms(event_ts_ms)
        if bucket != state.minute_bucket_ms:
            state.minute_bucket_ms = bucket
            state.minute_count = 0
        state.minute_count += 1
        return state.minute_count <= self._rate_cap

    def _advance_probation(
        self, state: VesselState, envelope: AisPosition, *, has_position: bool
    ) -> bool:
        """Update probation and return True when the MMSI is confirmed.

        Only positions count towards leaving probation: a static message carries no evidence that
        a transmitter is really there.
        """
        if state.last_position_ts_ms is not None:
            silence = envelope.event_ts_ms - state.last_position_ts_ms
            if silence > PROBATION_TTL_MS:
                state.confirmed = False
                state.pings = 0
                state.first_ping_ts_ms = None
        if state.confirmed:
            return True
        if not has_position:
            return False
        if state.first_ping_ts_ms is None:
            state.first_ping_ts_ms = envelope.event_ts_ms
            state.pings = 1
            return False
        state.pings += 1
        separation = envelope.event_ts_ms - state.first_ping_ts_ms
        if state.pings >= PROBATION_MIN_PINGS and separation >= PROBATION_MIN_SEPARATION_MS:
            state.confirmed = True
        return state.confirmed

    def _advance_position(
        self, state: VesselState, envelope: AisPosition, point: Point | None
    ) -> None:
        """Move the vessel's state forward to this row."""
        state.last_event_ts_ms = max(state.last_event_ts_ms, envelope.event_ts_ms)
        state.rows += 1
        if point is not None:
            state.last_lat = point.lat
            state.last_lon = point.lon
            state.last_sog = envelope.sog
            state.last_position_ts_ms = envelope.event_ts_ms

    def _evict(self, now_event_ts_ms: int) -> None:
        """Forget vessels that have gone quiet, on event time, and enforce the hard capacity."""
        horizon = now_event_ts_ms - self._horizon
        stale = [mmsi for mmsi, state in self._state.items() if state.last_event_ts_ms < horizon]
        for mmsi in stale:
            del self._state[mmsi]
        if len(self._state) <= self._capacity:
            return
        # Over capacity: drop the oldest hulls first. Deterministic on (event time, MMSI) so a
        # replay evicts exactly the same vessels as the live run did.
        ordered = sorted(self._state.items(), key=lambda item: (item[1].last_event_ts_ms, item[0]))
        for mmsi, _ in ordered[: len(self._state) - self._capacity]:
            del self._state[mmsi]


@dataclass(frozen=True, slots=True)
class _GeoContext:
    """Reference-data fields for one position; all empty when there is no position."""

    h3_sts: str | None = None
    h3_port: str | None = None
    h3_zone: str | None = None
    zone_ids: tuple[str, ...] = ()
    dark_gap_threshold_hours: float | None = None
    in_elevated_risk_zone: bool = False
    port_locode: str | None = None
    port_kind: str | None = None
    in_anchorage: bool = False


def _date_partition(envelope: AisPosition) -> str:
    """Return the ``YYYY-MM-DD`` event-date partition for an envelope."""
    return from_epoch_ms(envelope.event_ts_ms).strftime("%Y-%m-%d")


def _hour_partition(envelope: AisPosition) -> int:
    """Return the event hour (0-23) for an envelope."""
    return from_epoch_ms(envelope.event_ts_ms).hour


def silver_fingerprint(rows: Iterable[SilverRow]) -> str:
    """Return one order-independent digest over a set of Silver rows, for the proof receipts."""
    return multiset_digest(f"{row.event_id}:{row.payload_hash}" for row in rows)
