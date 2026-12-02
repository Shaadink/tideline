"""The canonical AIS envelope (feature M1, architecture rules 4 and 10).

Every adapter produces a :class:`RawDelivery` — the source payload plus the minimum metadata
needed to identify it. :func:`build_envelope` then turns that into an :class:`AisPosition`, the
one shape the rest of TIDELINE understands, computing ``event_id``, ``payload_hash`` and the three
provenance columns on the way.

Two details carry a lot of weight:

* **AIS "not available" sentinels are mapped to null, once, here.** A vessel reporting speed
  102.3 kn is not moving at 102.3 kn, it is reporting nothing; 511 is not a heading; 360.0 is not
  a course. Left alone they poison the spoof detector and every average. Mapped at the boundary,
  no downstream module has to remember them.
* **Nothing is rewritten in place.** A malformed MMSI is kept as reported and quarantined if it
  fails the contract, because rewriting a reported identifier would destroy the evidence that the
  transmission was malformed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tideline.common.hashing import event_id as compute_event_id
from tideline.common.hashing import payload_hash as compute_payload_hash
from tideline.common.hashing import stable_key
from tideline.common.licences import SourceFidelity, provenance_for, source_for
from tideline.common.timeutil import SENTINEL_END_MS

#: AIS values that mean "not available" rather than a measurement.
SOG_NOT_AVAILABLE: Final[float] = 102.3
COG_NOT_AVAILABLE: Final[float] = 360.0
HEADING_NOT_AVAILABLE: Final[int] = 511
ROT_NOT_AVAILABLE: Final[float] = -128.0
DRAUGHT_NOT_AVAILABLE: Final[float] = 0.0

#: Navigational status codes that mean the vessel is stationary at a berth or anchorage.
MOORED_STATUSES: Final[frozenset[int]] = frozenset({1, 5})

#: ITU-R M.1371 ship type ranges that matter to the detectors.
TANKER_TYPE_RANGE: Final[range] = range(80, 90)
CARGO_TYPE_RANGE: Final[range] = range(70, 80)


@dataclass(frozen=True, slots=True)
class RawDelivery:
    """What an adapter hands to the ingest boundary.

    ``delivery_id`` is the identity of *this delivery*, not of the event: two receivers delivering
    the same transmission produce two deliveries and one event. It is derived from the source,
    the receiver and the payload so that replaying a file produces the same delivery ids and the
    conservation proof is reproducible.
    """

    source: str
    payload: Mapping[str, Any]
    received_ts_ms: int
    receiver: str | None = None
    #: Offset or line number within the source batch, so replay is deterministic.
    sequence: int | None = None
    context: Mapping[str, Any] = field(default_factory=dict)

    @property
    def delivery_id(self) -> str:
        """Deterministic identity of this delivery."""
        return stable_key(
            self.source,
            self.receiver or "",
            self.sequence if self.sequence is not None else "",
            compute_payload_hash(self.payload),
        )

    @property
    def payload_hash(self) -> str:
        """sha256 of the canonical payload (architecture rule 4)."""
        return compute_payload_hash(self.payload)


class AisPosition(BaseModel):
    """The canonical AIS position envelope.

    Field semantics are defined by ``contracts/ais_position.v1.yaml``; this model is the in-memory
    representation of that contract and is validated against it in
    ``tests/contract/test_contract_compat.py``.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )

    # --- identity and provenance ---
    event_id: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    payload_hash: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    source: str
    source_fidelity: SourceFidelity
    licence: str
    receiver: str | None = Field(default=None, max_length=64)

    # --- time, in epoch milliseconds ---
    event_ts_ms: int = Field(ge=946_684_800_000, le=4_102_444_800_000)
    received_ts_ms: int = Field(ge=946_684_800_000, le=4_102_444_800_000)
    ingest_ts_ms: int | None = None

    # --- vessel identity as reported ---
    mmsi: int = Field(ge=1, le=999_999_999)
    imo: int | None = Field(default=None, ge=1_000_000, le=9_999_999)
    call_sign: str | None = Field(default=None, max_length=16)
    vessel_name: str | None = Field(default=None, max_length=120)
    ship_type: int | None = Field(default=None, ge=0, le=255)
    flag: str | None = Field(default=None, max_length=3)

    # --- kinematics ---
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    sog: float | None = Field(default=None, ge=0.0, le=102.3)
    cog: float | None = Field(default=None, ge=0.0, le=360.0)
    heading: int | None = Field(default=None, ge=0, le=359)
    rot: float | None = Field(default=None, ge=-720.0, le=720.0)
    nav_status: int | None = Field(default=None, ge=0, le=15)

    # --- voyage ---
    draught: float | None = Field(default=None, ge=0.0, le=25.5)
    destination: str | None = Field(default=None, max_length=40)
    eta_ts_ms: int | None = None

    # --- bookkeeping ---
    message_type: int | None = Field(default=None, ge=1, le=27)
    raw_payload: dict[str, Any] | None = None

    @field_validator("source")
    @classmethod
    def _source_must_be_registered(cls, value: str) -> str:
        """Reject sources with no licence registration (architecture rule 10)."""
        source_for(value)  # raises LicenceError when unknown
        return value

    @field_validator("flag")
    @classmethod
    def _upper_flag(cls, value: str | None) -> str | None:
        """Normalise the flag code to upper case; it is a code, not a name."""
        return value.upper() if value else value

    @model_validator(mode="after")
    def _check_position_completeness(self) -> Self:
        """A position must have both coordinates or neither."""
        if (self.lat is None) != (self.lon is None):
            raise ValueError("lat and lon must be supplied together")
        return self

    # --- derived helpers used by the detectors -------------------------------------------

    @property
    def vessel_key(self) -> str:
        """The stable vessel key: IMO when known, otherwise the MMSI.

        IMO is hull-anchored and survives an identity change; MMSI does not. Alerts are keyed on
        this value so an identity change does not fragment a vessel's history
        (feature M5).
        """
        return f"imo:{self.imo}" if self.imo else f"mmsi:{self.mmsi}"

    @property
    def has_position(self) -> bool:
        """True when the envelope carries coordinates."""
        return self.lat is not None and self.lon is not None

    @property
    def is_tanker(self) -> bool:
        """True for ITU ship types in the tanker range."""
        return self.ship_type is not None and self.ship_type in TANKER_TYPE_RANGE

    @property
    def is_cargo(self) -> bool:
        """True for ITU ship types in the cargo range."""
        return self.ship_type is not None and self.ship_type in CARGO_TYPE_RANGE

    @property
    def is_moored_or_anchored(self) -> bool:
        """True when the reported navigational status means the vessel is stationary."""
        return self.nav_status is not None and self.nav_status in MOORED_STATUSES

    @property
    def is_synthetic(self) -> bool:
        """True when this row came from the chaos engine or the demo seeder."""
        return self.source_fidelity is SourceFidelity.SYNTHETIC

    @property
    def delay_ms(self) -> int:
        """``received_ts - event_ts``: the delay used for lane admission (architecture rule 1)."""
        return self.received_ts_ms - self.event_ts_ms

    def recompute_event_id(self) -> str:
        """Recompute ``event_id`` from the envelope's own fields.

        Used by the identity check at the boundary and by the oracle: if this does not equal
        ``event_id``, the row was altered after identification and is an ``identity`` quarantine.
        """
        return compute_event_id(
            source=self.source,
            mmsi=self.mmsi,
            event_ts_ms=self.event_ts_ms,
            lat=self.lat,
            lon=self.lon,
            sog=self.sog,
            cog=self.cog,
        )

    def to_bronze_row(self) -> dict[str, Any]:
        """Return the immutable Bronze row for this envelope.

        Bronze is append-only (architecture rule 2), so this is the full envelope plus the
        partition keys the lake needs.
        """
        row = self.model_dump(mode="json")
        row["dt"] = _date_partition(self.event_ts_ms)
        row["hour"] = _hour_partition(self.event_ts_ms)
        return row


def _date_partition(epoch_ms: int) -> str:
    """Return the ``YYYY-MM-DD`` event-date partition for a timestamp."""
    from tideline.common.timeutil import from_epoch_ms

    return from_epoch_ms(epoch_ms).strftime("%Y-%m-%d")


def _hour_partition(epoch_ms: int) -> int:
    """Return the event hour (0-23) for a timestamp."""
    from tideline.common.timeutil import from_epoch_ms

    return from_epoch_ms(epoch_ms).hour


def normalise_sog(value: float | None) -> float | None:
    """Map the AIS speed sentinel to null, and clamp negative noise to zero."""
    if value is None:
        return None
    if value >= SOG_NOT_AVAILABLE:
        return None
    return 0.0 if value < 0 else float(value)


def normalise_cog(value: float | None) -> float | None:
    """Map the AIS course sentinel to null and fold 360 degrees onto 0."""
    if value is None:
        return None
    if value >= COG_NOT_AVAILABLE:
        return None
    if value < 0:
        return None
    return float(value % 360.0)


def normalise_heading(value: int | float | None) -> int | None:
    """Map the AIS heading sentinel (511) to null."""
    if value is None:
        return None
    heading = int(value)
    if heading == HEADING_NOT_AVAILABLE or not 0 <= heading <= 359:
        return None
    return heading


def normalise_rot(value: float | None) -> float | None:
    """Map the AIS rate-of-turn sentinel (-128) to null."""
    if value is None:
        return None
    if value == ROT_NOT_AVAILABLE:
        return None
    return float(value)


def normalise_draught(value: float | None) -> float | None:
    """Map a reported draught of exactly 0.0 to null.

    AIS encodes "not available" as 0, and no laden or ballast vessel has a zero draught, so a
    zero is an absent reading. Treating it as a measurement would fire the draught-shift detector
    on every vessel whose crew never set the field.
    """
    if value is None:
        return None
    if value <= DRAUGHT_NOT_AVAILABLE:
        return None
    return float(value)


def normalise_text(value: str | None, *, max_length: int) -> str | None:
    """Trim AIS text padding and return None for an empty result.

    AIS pads static text with ``@`` and spaces; those are padding, not a name.
    """
    if value is None:
        return None
    cleaned = value.replace("@", " ").strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


def normalise_eta(value: int | None) -> int | None:
    """Drop an ETA that is the open sentinel or obviously unset."""
    if value is None or value <= 0 or value == SENTINEL_END_MS:
        return None
    return value


@dataclass(frozen=True, slots=True)
class EnvelopeFields:
    """Source-agnostic field values extracted by an adapter, before normalisation.

    Adapters produce this rather than a finished :class:`AisPosition` so that normalisation,
    identity computation and provenance stamping happen in exactly one place for every source.
    """

    mmsi: int
    event_ts_ms: int
    lat: float | None = None
    lon: float | None = None
    sog: float | None = None
    cog: float | None = None
    heading: int | None = None
    rot: float | None = None
    nav_status: int | None = None
    imo: int | None = None
    call_sign: str | None = None
    vessel_name: str | None = None
    ship_type: int | None = None
    flag: str | None = None
    draught: float | None = None
    destination: str | None = None
    eta_ts_ms: int | None = None
    message_type: int | None = None


def build_envelope(
    delivery: RawDelivery,
    fields: EnvelopeFields,
    *,
    ingest_ts_ms: int | None = None,
    keep_raw_payload: bool = True,
) -> AisPosition:
    """Build the canonical envelope from an adapter's extracted fields.

    Normalisation happens first, then identity, so ``event_id`` is computed from the *normalised*
    values. That matters: two sources that encode "no speed" differently (one omitting ``sog``,
    one sending 102.3) must produce the same ``event_id`` for the same transmission.

    Args:
        delivery: the raw delivery, carrying source, receiver and received time.
        fields: the values the adapter extracted.
        ingest_ts_ms: system time of the Bronze write; defaults to the received time.
        keep_raw_payload: keep the source payload in the envelope. True everywhere except where
            a licence forbids retaining raw rows.

    Returns:
        A validated, frozen :class:`AisPosition`.
    """
    provenance = provenance_for(delivery.source)

    sog = normalise_sog(fields.sog)
    cog = normalise_cog(fields.cog)
    lat = None if fields.lat is None else float(fields.lat)
    lon = None if fields.lon is None else float(fields.lon)

    identity = compute_event_id(
        source=delivery.source,
        mmsi=fields.mmsi,
        event_ts_ms=fields.event_ts_ms,
        lat=lat,
        lon=lon,
        sog=sog,
        cog=cog,
    )

    return AisPosition(
        event_id=identity,
        payload_hash=delivery.payload_hash,
        source=provenance["source"],
        source_fidelity=SourceFidelity(provenance["source_fidelity"]),
        licence=provenance["licence"],
        receiver=normalise_text(delivery.receiver, max_length=64),
        event_ts_ms=fields.event_ts_ms,
        received_ts_ms=delivery.received_ts_ms,
        ingest_ts_ms=ingest_ts_ms if ingest_ts_ms is not None else delivery.received_ts_ms,
        mmsi=fields.mmsi,
        imo=fields.imo,
        call_sign=normalise_text(fields.call_sign, max_length=16),
        vessel_name=normalise_text(fields.vessel_name, max_length=120),
        ship_type=fields.ship_type,
        flag=fields.flag,
        lat=lat,
        lon=lon,
        sog=sog,
        cog=cog,
        heading=normalise_heading(fields.heading),
        rot=normalise_rot(fields.rot),
        nav_status=fields.nav_status,
        draught=normalise_draught(fields.draught),
        destination=normalise_text(fields.destination, max_length=40),
        eta_ts_ms=normalise_eta(fields.eta_ts_ms),
        message_type=fields.message_type,
        raw_payload=dict(delivery.payload) if keep_raw_payload else None,
    )
