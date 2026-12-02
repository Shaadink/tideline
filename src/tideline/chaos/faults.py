"""Deterministic fault injection for chaos scenarios.

Real feeds misbehave in a small number of recognisable ways: they send the same message twice,
they deliver out of order, they fall behind, they go down for half an hour and then backfill, they
emit a message with a latitude of 200, and occasionally two different payloads arrive claiming the
same identity. Those are the faults modelled here.

Two properties matter more than the realism of any one fault.

**Determinism.** Every random choice is drawn from a generator seeded from the scenario id, the
run seed, the fault kind and the fault's ordinal, so the same scenario always produces the same
faults on any machine - which is what makes a chaos failure something you can reproduce rather
than something you re-roll until it passes.

**Honesty about what was done.** Each delivery carries the faults applied to it, and the injector
never changes a delivery without recording it. The truth ledger stores that record, and the oracle
derives its expectations from it, so a fault the injector forgot to write down would show up as a
parity failure rather than as a silently weaker test.

Warm-up deliveries are never faulted. A hull is on MMSI probation until it has reported twice at
least thirty seconds apart, so perturbing its first few positions would stop it ever becoming
trusted and would make the scenario prove nothing about the behaviour under test.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Final

from tideline.common.hashing import event_id as compute_event_id
from tideline.common.hashing import payload_hash as compute_payload_hash
from tideline.common.hashing import sha256_text
from tideline.common.timeutil import MS_PER_MINUTE
from tideline.ingest.envelope import normalise_cog, normalise_sog

#: Source id used by the UNREGISTERED_SOURCE fault. Deliberately absent from the licence registry.
UNREGISTERED_SOURCE_ID: Final[str] = "rogue-feed"

#: How the CORRUPT fault damages a payload. Each variant is visible in the ledger's own columns,
#: so the oracle can judge validity from data rather than from a flag the generator set.
CORRUPTIONS: Final[tuple[str, ...]] = (
    "latitude_out_of_range",
    "speed_out_of_range",
    "missing_mmsi",
    "impossible_event_time",
)


class FaultKind(StrEnum):
    """A way a feed can misbehave."""

    #: The same payload delivered more than once.
    DUPLICATE = "DUPLICATE"
    #: Deliveries shuffled within a small window of arrival order.
    REORDER = "REORDER"
    #: A delivery that arrives well after its event time.
    LATE = "LATE"
    #: A delivery that never arrives.
    DROP = "DROP"
    #: A payload damaged so the contract must reject it.
    CORRUPT = "CORRUPT"
    #: A second payload claiming an identity that has already been seen.
    ID_COLLISION = "ID_COLLISION"
    #: A delivery from a feed with no licence registration.
    UNREGISTERED_SOURCE = "UNREGISTERED_SOURCE"
    #: The provider stops delivering for a stretch of event time, optionally backfilling after.
    OUTAGE = "OUTAGE"

    @property
    def removes_deliveries(self) -> bool:
        """True when the fault can stop the pipeline seeing a fact at all."""
        return self in (FaultKind.DROP, FaultKind.OUTAGE)


@dataclass(frozen=True, slots=True)
class PlannedDelivery:
    """One delivery on its way to the pipeline, before and after faults are applied."""

    fact_id: str
    mmsi: int
    event_ts_ms: int
    received_ts_ms: int
    payload: Mapping[str, Any]
    source: str
    receiver: str | None = None
    copy_index: int = 0
    faults: tuple[str, ...] = ()
    mutated: bool = False
    structural: bool = True
    #: Warm-up deliveries, which no fault may touch.
    protected: bool = False

    @property
    def delivered_event_id(self) -> str:
        """The identity of the payload as delivered, or ``""`` when it cannot be computed.

        Speed and course are normalised first, because the identity rule applies to normalised
        values (``build_envelope``): two feeds that encode "no speed" differently - one omitting
        it, one sending the 1023-tenths sentinel - describe the same transmission and must hash
        alike. Hashing the raw values here made a corrupted speed produce one identity in the
        ledger and another in the pipeline, which showed up as Bronze holding rows nobody
        expected.

        A payload damaged past the point of having an mmsi or an event time has no identity. The
        empty string records that honestly; such a delivery is quarantined long before identity
        matters.
        """
        mmsi = self.payload.get("mmsi")
        event_ts = self.payload.get("event_ts_ms")
        if not isinstance(mmsi, int) or not isinstance(event_ts, int):
            return ""
        return compute_event_id(
            source=self.source,
            mmsi=mmsi,
            event_ts_ms=event_ts,
            lat=_number(self.payload.get("lat")),
            lon=_number(self.payload.get("lon")),
            sog=normalise_sog(_number(self.payload.get("sog"))),
            cog=normalise_cog(_number(self.payload.get("cog"))),
        )

    @property
    def delivered_payload_hash(self) -> str:
        """The canonical hash of the payload as delivered."""
        return compute_payload_hash(self.payload)

    def with_fault(self, kind: FaultKind, **changes: Any) -> PlannedDelivery:
        """Return a copy carrying *kind* in its fault list."""
        faults = tuple(sorted({*self.faults, str(kind)}))
        return replace(self, faults=faults, **changes)


@dataclass(frozen=True, slots=True)
class FaultSpec:
    """One fault to inject, and the knobs that shape it."""

    kind: FaultKind
    #: Chance of applying the fault to any one eligible delivery, 0.0 to 1.0.
    probability: float = 0.0
    #: DUPLICATE: how many times the payload arrives in total.
    copies: int = 2
    #: LATE: how much later than its normal delivery the payload arrives.
    extra_minutes: float = 25.0
    #: REORDER: size of the arrival-order window that gets shuffled.
    window: int = 5
    #: Restrict the fault to one hull.
    mmsi: int | None = None
    #: Restrict the fault to an event-time window, in minutes from the scenario start.
    from_minute: float | None = None
    to_minute: float | None = None
    #: OUTAGE: deliver the first, middle or last withheld message once the provider
    #: recovers. A middle backfill is the interesting one: it lands inside a published dark
    #: window and splits it, which is what forces a retraction rather than a closure.
    backfill: str = "none"
    #: OUTAGE: how late the backfilled message arrives, in minutes after its event time.
    backfill_delay_minutes: float = 40.0
    #: UNREGISTERED_SOURCE: the feed id to deliver from.
    source: str = UNREGISTERED_SOURCE_ID
    #: Free-form note kept in the ledger and the proof receipt.
    note: str = ""

    def __post_init__(self) -> None:
        if not 0.0 <= self.probability <= 1.0:
            raise ValueError(f"probability must be in [0, 1]: {self.probability}")
        if self.copies < 1:
            raise ValueError(f"copies must be at least 1: {self.copies}")
        if self.window < 2:
            raise ValueError(f"reorder window must be at least 2: {self.window}")
        if self.backfill not in ("none", "first", "middle", "last"):
            raise ValueError(f"backfill must be none, first, middle or last: {self.backfill!r}")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> FaultSpec:
        """Build a spec from a scenario file's ``faults`` entry.

        Raises:
            ValueError: on an unknown fault kind or an unknown key, so a typo in a scenario file
                is a loud failure rather than a fault that silently never fires.
        """
        data = dict(raw)
        kind_name = str(data.pop("kind", "")).upper()
        try:
            kind = FaultKind(kind_name)
        except ValueError as exc:
            known = ", ".join(sorted(str(item) for item in FaultKind))
            raise ValueError(f"unknown fault kind {kind_name!r}; known kinds: {known}") from exc
        allowed = {
            "probability",
            "copies",
            "extra_minutes",
            "window",
            "mmsi",
            "from_minute",
            "to_minute",
            "backfill",
            "backfill_delay_minutes",
            "source",
            "note",
        }
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError(f"unknown keys in fault {kind_name}: {', '.join(unknown)}")
        return cls(kind=kind, **data)

    def to_row(self) -> dict[str, Any]:
        """Return the spec as a receipt row."""
        return {
            "kind": str(self.kind),
            "probability": self.probability,
            "copies": self.copies,
            "extra_minutes": self.extra_minutes,
            "window": self.window,
            "mmsi": self.mmsi,
            "from_minute": self.from_minute,
            "to_minute": self.to_minute,
            "backfill": self.backfill,
            "backfill_delay_minutes": self.backfill_delay_minutes,
            "source": self.source,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class InjectionReport:
    """What the injector did, for the proof receipt."""

    offered: int
    delivered: int
    dropped: int
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def accounted(self) -> int:
        """Deliveries that either arrived or were deliberately dropped."""
        return self.delivered + self.dropped

    def to_row(self) -> dict[str, Any]:
        """Return the report as a receipt row."""
        return {
            "offered": self.offered,
            "delivered": self.delivered,
            "dropped": self.dropped,
            "counts": dict(self.counts),
        }


class FaultInjector:
    """Applies a scenario's faults to a planned delivery stream, deterministically.

    The order faults are applied in is fixed and deliberate: outages and drops decide what exists,
    duplication and collision decide how many copies there are, corruption and mis-routing damage
    individual copies, lateness decides when they arrive, and reordering is last because arrival
    order is a consequence of everything else.
    """

    __slots__ = ("_counts", "_scenario", "_seed", "_specs", "_start_ts_ms")

    #: The fixed order faults are applied in.
    ORDER: Final[tuple[FaultKind, ...]] = (
        FaultKind.OUTAGE,
        FaultKind.DROP,
        FaultKind.DUPLICATE,
        FaultKind.ID_COLLISION,
        FaultKind.CORRUPT,
        FaultKind.UNREGISTERED_SOURCE,
        FaultKind.LATE,
        FaultKind.REORDER,
    )

    def __init__(
        self,
        specs: Sequence[FaultSpec],
        *,
        scenario: str,
        seed: int,
        start_ts_ms: int,
    ) -> None:
        """Create an injector.

        Args:
            specs: the faults to inject.
            scenario: scenario id, mixed into every seed.
            seed: the run seed.
            start_ts_ms: event time the scenario starts at, for the minute-window filters.
        """
        self._specs = tuple(specs)
        self._scenario = scenario
        self._seed = seed
        self._start_ts_ms = start_ts_ms
        self._counts: dict[str, int] = {}

    @property
    def specs(self) -> tuple[FaultSpec, ...]:
        """The faults this injector applies."""
        return self._specs

    def apply(
        self, planned: Sequence[PlannedDelivery]
    ) -> tuple[list[PlannedDelivery], InjectionReport]:
        """Return the perturbed arrival stream and a report of what was done."""
        self._counts = {}
        offered = len(planned)
        current = list(planned)
        for kind in self.ORDER:
            for ordinal, spec in enumerate(self._specs):
                if spec.kind is not kind:
                    continue
                current = self._apply_one(spec, ordinal, current)
        delivered = sorted(
            current, key=lambda item: (item.received_ts_ms, item.fact_id, item.copy_index)
        )
        delivered = self._reorder_all(delivered)
        report = InjectionReport(
            offered=offered,
            delivered=len(delivered),
            dropped=max(offered - sum(1 for item in delivered if item.copy_index == 0), 0),
            counts=dict(self._counts),
        )
        return delivered, report

    # --- internals ------------------------------------------------------------------------

    def _apply_one(
        self, spec: FaultSpec, ordinal: int, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Apply one spec to the stream."""
        rng = self._rng(spec, ordinal)
        match spec.kind:
            case FaultKind.OUTAGE:
                return self._outage(spec, stream)
            case FaultKind.DROP:
                return self._drop(spec, rng, stream)
            case FaultKind.DUPLICATE:
                return self._duplicate(spec, rng, stream)
            case FaultKind.ID_COLLISION:
                return self._collide(spec, rng, stream)
            case FaultKind.CORRUPT:
                return self._corrupt(spec, rng, stream)
            case FaultKind.UNREGISTERED_SOURCE:
                return self._misroute(spec, rng, stream)
            case FaultKind.LATE:
                return self._late(spec, rng, stream)
            case FaultKind.REORDER:
                return self._reorder(spec, rng, stream)

    def _rng(self, spec: FaultSpec, ordinal: int) -> random.Random:
        """Return the generator for one spec: a pure function of the run and the spec."""
        material = f"{self._scenario}|{self._seed}|{spec.kind}|{ordinal}"
        return random.Random(int(sha256_text(material)[:16], 16))

    def _eligible(self, spec: FaultSpec, item: PlannedDelivery) -> bool:
        """True when this delivery is in scope for the spec."""
        if item.protected:
            return False
        if spec.mmsi is not None and item.mmsi != spec.mmsi:
            return False
        minute = (item.event_ts_ms - self._start_ts_ms) / MS_PER_MINUTE
        if spec.from_minute is not None and minute < spec.from_minute:
            return False
        return not (spec.to_minute is not None and minute > spec.to_minute)

    def _count(self, kind: FaultKind, n: int = 1) -> None:
        """Tally a fault application."""
        self._counts[str(kind)] = self._counts.get(str(kind), 0) + n

    def _outage(self, spec: FaultSpec, stream: list[PlannedDelivery]) -> list[PlannedDelivery]:
        """Withhold everything in the window, optionally backfilling one message late."""
        withheld = [item for item in stream if self._eligible(spec, item)]
        if not withheld:
            return stream
        kept = [item for item in stream if not self._eligible(spec, item)]
        self._count(FaultKind.OUTAGE, len(withheld))
        if spec.backfill == "none":
            return kept
        ordered = sorted(withheld, key=lambda item: item.event_ts_ms)
        if spec.backfill == "last":
            chosen = ordered[-1]
        elif spec.backfill == "middle":
            chosen = ordered[len(ordered) // 2]
        else:
            chosen = ordered[0]
        recovered = chosen.with_fault(
            FaultKind.OUTAGE,
            received_ts_ms=chosen.event_ts_ms + int(spec.backfill_delay_minutes * MS_PER_MINUTE),
        )
        kept.append(recovered.with_fault(FaultKind.LATE))
        return kept

    def _drop(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Lose individual deliveries."""
        kept: list[PlannedDelivery] = []
        for item in stream:
            if self._eligible(spec, item) and rng.random() < spec.probability:
                self._count(FaultKind.DROP)
                continue
            kept.append(item)
        return kept

    def _duplicate(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Deliver the same payload more than once, a few seconds apart."""
        out: list[PlannedDelivery] = []
        for item in stream:
            out.append(item)
            if not self._eligible(spec, item) or rng.random() >= spec.probability:
                continue
            for copy_index in range(1, spec.copies):
                self._count(FaultKind.DUPLICATE)
                out.append(
                    item.with_fault(
                        FaultKind.DUPLICATE,
                        copy_index=copy_index,
                        received_ts_ms=item.received_ts_ms + copy_index * 3_000,
                    )
                )
        return out

    def _collide(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Deliver a second payload claiming an identity already seen.

        The mutation deliberately misses every field that feeds ``event_id`` (architecture rule 4)
        and changes one that does not, so the copy keeps the original's identity while hashing
        differently. That is the only way a genuine ID collision can be constructed: a payload
        that differs in a position field would simply be a different event.
        """
        out: list[PlannedDelivery] = []
        for item in stream:
            out.append(item)
            if (
                item.copy_index != 0
                or not self._eligible(spec, item)
                or rng.random() >= spec.probability
            ):
                continue
            payload = dict(item.payload)
            heading = payload.get("heading")
            payload["heading"] = (int(heading) + 7) % 360 if isinstance(heading, int) else 7
            self._count(FaultKind.ID_COLLISION)
            out.append(
                item.with_fault(
                    FaultKind.ID_COLLISION,
                    payload=payload,
                    copy_index=item.copy_index + 100,
                    mutated=True,
                    received_ts_ms=item.received_ts_ms + 5_000,
                )
            )
        return out

    def _corrupt(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Damage payloads so the contract must reject them."""
        out: list[PlannedDelivery] = []
        for item in stream:
            if not self._eligible(spec, item) or rng.random() >= spec.probability:
                out.append(item)
                continue
            variant = CORRUPTIONS[rng.randrange(len(CORRUPTIONS))]
            payload = dict(item.payload)
            match variant:
                case "latitude_out_of_range":
                    payload["lat"] = 200.0
                case "speed_out_of_range":
                    payload["sog"] = 500.0
                case "missing_mmsi":
                    payload.pop("mmsi", None)
                case _:
                    payload["event_ts_ms"] = 1
            self._count(FaultKind.CORRUPT)
            out.append(item.with_fault(FaultKind.CORRUPT, payload=payload, mutated=True))
        return out

    def _misroute(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Deliver from a feed that has no licence registration."""
        out: list[PlannedDelivery] = []
        for item in stream:
            if not self._eligible(spec, item) or rng.random() >= spec.probability:
                out.append(item)
                continue
            self._count(FaultKind.UNREGISTERED_SOURCE)
            out.append(item.with_fault(FaultKind.UNREGISTERED_SOURCE, source=spec.source))
        return out

    def _late(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Hold deliveries back so they arrive well after their event time."""
        out: list[PlannedDelivery] = []
        for item in stream:
            if not self._eligible(spec, item) or rng.random() >= spec.probability:
                out.append(item)
                continue
            self._count(FaultKind.LATE)
            out.append(
                item.with_fault(
                    FaultKind.LATE,
                    received_ts_ms=item.received_ts_ms + int(spec.extra_minutes * MS_PER_MINUTE),
                )
            )
        return out

    def _reorder(
        self, spec: FaultSpec, rng: random.Random, stream: list[PlannedDelivery]
    ) -> list[PlannedDelivery]:
        """Mark deliveries for shuffling within windows of arrival order.

        The shuffle itself happens once, in :meth:`_reorder_all`, after every other fault has
        settled the arrival times - otherwise a later lateness fault would undo it.
        """
        out: list[PlannedDelivery] = []
        for item in stream:
            if not self._eligible(spec, item):
                out.append(item)
                continue
            self._count(FaultKind.REORDER)
            out.append(item.with_fault(FaultKind.REORDER))
        return out

    def _reorder_all(self, stream: list[PlannedDelivery]) -> list[PlannedDelivery]:
        """Shuffle marked deliveries inside fixed windows of the arrival stream."""
        specs = [spec for spec in self._specs if spec.kind is FaultKind.REORDER]
        if not specs:
            return stream
        window = max(spec.window for spec in specs)
        rng = self._rng(specs[0], 0)
        out: list[PlannedDelivery] = []
        for start in range(0, len(stream), window):
            chunk = stream[start : start + window]
            if all(str(FaultKind.REORDER) in item.faults for item in chunk):
                rng.shuffle(chunk)
            out.extend(chunk)
        return out


def _number(value: object) -> float | None:
    """Return *value* as a float when it is numeric, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None
