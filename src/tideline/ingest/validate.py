"""The ingest boundary: one disposition per delivery (features M1, architecture rules 1, 3, 4).

:class:`IngestBoundary` is the only door into TIDELINE. It takes a :class:`RawDelivery`, applies
the contract, checks identity, applies policy, routes to a lane, and returns exactly one
:class:`~tideline.ingest.dispositions.DispositionRecord` plus — when the delivery produced a fact
— the canonical :class:`~tideline.ingest.envelope.AisPosition`.

Order of checks is deliberate, because it decides which cause a bad delivery gets:

1. **parse** — the payload must be a mapping at all;
2. **policy** — the source must be registered with a licence (no provenance, no entry);
3. **schema / range** — the contract, field by field, collecting every failure;
4. **identity** — the recomputed ``event_id`` must match, and the same ``event_id`` with a
   different ``payload_hash`` is an ``ID_COLLISION``, never a merge and never a drop;
5. **duplicate** — the same ``event_id`` with the same ``payload_hash`` is one real event;
6. **lane** — ``received_ts - event_ts <= L - 2*trigger`` admits the HOT lane, otherwise DEFERRED.

Nothing in this module reads a wall clock or touches I/O: it is a pure function of the delivery
and the boundary's own state, which is what makes the conservation proof reproducible.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from pydantic import ValidationError as PydanticValidationError

from tideline.common.config import LanePolicy
from tideline.common.errors import LicenceError
from tideline.common.hashing import event_id as compute_event_id
from tideline.common.licences import source_for
from tideline.common.timeutil import MIN_EVENT_TIME, MS_PER_MINUTE, to_epoch_ms
from tideline.ingest.contracts import ContractSpec, FieldFailure, QuarantineCause, load_contract
from tideline.ingest.dispositions import Disposition, DispositionCounter, DispositionRecord, Lane
from tideline.ingest.envelope import (
    AisPosition,
    EnvelopeFields,
    RawDelivery,
    build_envelope,
)

#: How long the boundary remembers an ``event_id`` for duplicate detection, in event time.
#: Matches the stateful core's dedup ring (45 min) so the two agree on what "recent" means.
DEFAULT_DEDUP_WINDOW_MS: Final[int] = 45 * MS_PER_MINUTE

#: Upper bound on remembered ids, so a hot key cannot exhaust memory even inside the window.
DEFAULT_DEDUP_CAPACITY: Final[int] = 2_000_000

MIN_EVENT_TS_MS: Final[int] = to_epoch_ms(MIN_EVENT_TIME)


@dataclass(frozen=True, slots=True)
class SeenEntry:
    """What the boundary remembers about an ``event_id`` it has already dispositioned."""

    payload_hash: str
    delivery_id: str
    event_ts_ms: int


class SeenIndex:
    """Event-time-bounded index of seen ``event_id`` values.

    Eviction is by **event time**, not wall-clock time or insertion order alone, so a replay of
    the same data evicts the same entries in the same order and produces the same dispositions.
    The index also holds a hard capacity limit: a spoof flood on one key (chaos scenario 4) must
    not be able to grow it without bound.
    """

    __slots__ = ("_capacity", "_entries", "_high_watermark_ms", "_window_ms")

    def __init__(
        self,
        *,
        window_ms: int = DEFAULT_DEDUP_WINDOW_MS,
        capacity: int = DEFAULT_DEDUP_CAPACITY,
    ) -> None:
        if window_ms <= 0:
            raise ValueError("dedup window must be positive")
        if capacity <= 0:
            raise ValueError("dedup capacity must be positive")
        self._window_ms = window_ms
        self._capacity = capacity
        self._entries: OrderedDict[str, SeenEntry] = OrderedDict()
        self._high_watermark_ms = 0

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def window_ms(self) -> int:
        """The event-time window within which duplicates are detected."""
        return self._window_ms

    @property
    def high_watermark_ms(self) -> int:
        """The largest event time seen so far. Monotone; never rewound by late data."""
        return self._high_watermark_ms

    def get(self, event_id: str) -> SeenEntry | None:
        """Return the remembered entry for *event_id*, or None."""
        return self._entries.get(event_id)

    def add(self, event_id: str, entry: SeenEntry) -> None:
        """Remember *event_id*, then evict anything now outside the window."""
        self._entries[event_id] = entry
        self._entries.move_to_end(event_id)
        if entry.event_ts_ms > self._high_watermark_ms:
            self._high_watermark_ms = entry.event_ts_ms
        self._evict()

    def _evict(self) -> None:
        """Drop entries older than the window, then enforce the capacity limit."""
        cutoff = self._high_watermark_ms - self._window_ms
        stale = [
            event_id for event_id, entry in self._entries.items() if entry.event_ts_ms < cutoff
        ]
        for event_id in stale:
            del self._entries[event_id]
        while len(self._entries) > self._capacity:
            self._entries.popitem(last=False)


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    """The result of offering one delivery to the boundary.

    Exactly one :class:`DispositionRecord` is always present. ``envelope`` is present only when
    the delivery produced a fact for Bronze.
    """

    record: DispositionRecord
    envelope: AisPosition | None = None

    @property
    def disposition(self) -> Disposition:
        """Shorthand for ``record.disposition``."""
        return self.record.disposition

    @property
    def accepted(self) -> bool:
        """True when the delivery produced a Bronze row in the HOT lane."""
        return self.record.disposition is Disposition.ACCEPTED


class FieldExtractor:
    """Maps a source payload onto :class:`EnvelopeFields`.

    Each adapter supplies one of these. It is kept separate from the boundary so a new source is
    a mapping function plus a licence registration, with no change to validation or identity.
    """

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:  # pragma: no cover - protocol
        """Return the envelope fields for this payload."""
        raise NotImplementedError


class IngestBoundary:
    """Applies the contract, identity, policy and lane rules to each delivery.

    One instance per ingest worker. It is **stateful** (it remembers recent ``event_id`` values)
    but deterministic: feeding the same deliveries in the same order always yields the same
    dispositions.
    """

    __slots__ = ("_contract", "_counter", "_extractors", "_lanes", "_seen", "_strict_identity")

    def __init__(
        self,
        *,
        extractors: Mapping[str, FieldExtractor],
        lanes: LanePolicy | None = None,
        contract: ContractSpec | None = None,
        seen: SeenIndex | None = None,
        strict_identity: bool = True,
    ) -> None:
        """Create a boundary.

        Args:
            extractors: field extractor per source id.
            lanes: lane admission policy; defaults to the configured one.
            contract: the AIS contract; defaults to ``ais_position.v1``.
            seen: duplicate index; defaults to a fresh 45-minute index.
            strict_identity: recompute ``event_id`` from the envelope and quarantine a mismatch.
                Always True in production; tests use False to construct pathological rows.
        """
        self._extractors = dict(extractors)
        # Explicit `is None` checks, never `or`: an empty SeenIndex is falsy (it defines
        # __len__), so `seen or SeenIndex()` would silently throw away a configured index and
        # use the 45-minute default instead.
        policy = LanePolicy() if lanes is None else lanes
        policy.validate_consistency()
        self._lanes = policy
        self._contract = load_contract("ais_position", 1) if contract is None else contract
        self._seen = SeenIndex() if seen is None else seen
        self._counter = DispositionCounter()
        self._strict_identity = strict_identity

    @property
    def counter(self) -> DispositionCounter:
        """The running disposition tally (pillar 1)."""
        return self._counter

    @property
    def seen(self) -> SeenIndex:
        """The duplicate index, exposed for metrics and tests."""
        return self._seen

    @property
    def contract(self) -> ContractSpec:
        """The contract this boundary enforces."""
        return self._contract

    def offer(self, delivery: RawDelivery) -> IngestOutcome:
        """Offer one delivery and return its single disposition.

        This method never raises for bad data. It raises only for programming errors, such as an
        unknown source with no extractor, because that is a deployment fault rather than a
        delivery fault.
        """
        self._counter.observe_delivery()
        outcome = self._classify(delivery)
        self._counter.observe(outcome.record.disposition)
        return outcome

    def offer_all(self, deliveries: Iterable[RawDelivery]) -> list[IngestOutcome]:
        """Offer many deliveries in order and return their outcomes."""
        return [self.offer(delivery) for delivery in deliveries]

    # --- internals ---------------------------------------------------------------------

    def _classify(self, delivery: RawDelivery) -> IngestOutcome:
        """Run the ordered checks and produce one disposition."""
        # 1. parse
        if not isinstance(delivery.payload, Mapping):
            return self._quarantine(
                delivery,
                QuarantineCause.PARSE,
                [FieldFailure("<payload>", QuarantineCause.PARSE, "payload is not a mapping")],
            )

        # 2. policy: an unregistered source has no provenance, so it cannot be ingested
        try:
            source_for(delivery.source)
        except LicenceError as exc:
            return self._policy_reject(delivery, policy="source_registration", detail=exc.message)

        extractor = self._extractors.get(delivery.source)
        if extractor is None:
            raise KeyError(
                f"no field extractor registered for source {delivery.source!r}; "
                "this is a deployment fault, not a data fault"
            )

        # 3. extraction + schema/range against the contract
        try:
            fields = extractor.extract(delivery.payload)
        except (KeyError, TypeError, ValueError) as exc:
            return self._quarantine(
                delivery,
                QuarantineCause.PARSE,
                [
                    FieldFailure(
                        "<extract>",
                        QuarantineCause.PARSE,
                        f"adapter could not extract fields: {exc}",
                    )
                ],
            )

        known_event_ts = _plausible_event_ts(fields.event_ts_ms)

        pre_failures = self._prevalidate(fields)
        if pre_failures:
            cause = _dominant_cause(pre_failures)
            return self._quarantine(delivery, cause, pre_failures, event_ts_ms=known_event_ts)

        try:
            envelope = build_envelope(delivery, fields)
        except PydanticValidationError as exc:
            failures = [
                FieldFailure(
                    ".".join(str(part) for part in error["loc"]) or "<envelope>",
                    QuarantineCause.SCHEMA,
                    str(error["msg"]),
                    error.get("input"),
                )
                for error in exc.errors()
            ]
            return self._quarantine(
                delivery, _dominant_cause(failures), failures, event_ts_ms=known_event_ts
            )
        except LicenceError as exc:
            return self._policy_reject(delivery, policy="licence", detail=exc.message)

        contract_failures = self._contract.validate(envelope.model_dump(mode="json"))
        if contract_failures:
            cause = _dominant_cause(contract_failures)
            return self._quarantine(delivery, cause, contract_failures, envelope=envelope)

        # 4. identity
        if self._strict_identity:
            recomputed = envelope.recompute_event_id()
            if recomputed != envelope.event_id:
                return self._quarantine(
                    delivery,
                    QuarantineCause.IDENTITY,
                    [
                        FieldFailure(
                            "event_id",
                            QuarantineCause.IDENTITY,
                            f"recomputed identity {recomputed} does not match {envelope.event_id}",
                        )
                    ],
                    envelope=envelope,
                )

        previous = self._seen.get(envelope.event_id)
        if previous is not None:
            if previous.payload_hash != envelope.payload_hash:
                # Two different payloads claim the same identity. Keep both, flag the clash.
                return self._id_collision(delivery, envelope, previous.delivery_id)
            return self._duplicate(delivery, envelope, previous.delivery_id)

        self._seen.add(
            envelope.event_id,
            SeenEntry(
                payload_hash=envelope.payload_hash,
                delivery_id=delivery.delivery_id,
                event_ts_ms=envelope.event_ts_ms,
            ),
        )

        # 6. lane admission
        lane = self.route(envelope.delay_ms)
        disposition = Disposition.ACCEPTED if lane is Lane.HOT else Disposition.DEFERRED
        record = DispositionRecord(
            delivery_id=delivery.delivery_id,
            event_id=envelope.event_id,
            payload_hash=envelope.payload_hash,
            disposition=disposition,
            lane=lane,
            source=delivery.source,
            received_ts_ms=delivery.received_ts_ms,
            event_ts_ms=envelope.event_ts_ms,
            context={"delay_ms": envelope.delay_ms},
        )
        return IngestOutcome(record=record, envelope=envelope)

    def route(self, delay_ms: int) -> Lane:
        """Return the lane for a delivery with this ``received_ts - event_ts`` delay.

        Negative delays (an event time slightly in the future, which real receivers do emit) are
        HOT: they are not late, they are early, and clamping them to DEFERRED would delay live
        alerts for a clock-skewed station.
        """
        return Lane.HOT if delay_ms <= self._lanes.hot_lane_threshold_ms else Lane.DEFERRED

    def _prevalidate(self, fields: EnvelopeFields) -> list[FieldFailure]:
        """Catch the failures that must be reported before Pydantic coercion hides them.

        Pydantic would raise a generic error for an out-of-range MMSI; the quarantine record
        needs to say which field and why, and whether the cause is ``schema`` or ``range``.
        """
        failures: list[FieldFailure] = []

        if not isinstance(fields.mmsi, int) or isinstance(fields.mmsi, bool):
            failures.append(
                FieldFailure("mmsi", QuarantineCause.SCHEMA, "mmsi must be an integer", fields.mmsi)
            )
        elif not 1 <= fields.mmsi <= 999_999_999:
            failures.append(
                FieldFailure(
                    "mmsi", QuarantineCause.RANGE, "mmsi outside 1..999999999", fields.mmsi
                )
            )

        if not isinstance(fields.event_ts_ms, int) or isinstance(fields.event_ts_ms, bool):
            failures.append(
                FieldFailure(
                    "event_ts_ms",
                    QuarantineCause.SCHEMA,
                    "event_ts_ms must be an integer in epoch milliseconds",
                    fields.event_ts_ms,
                )
            )
        elif fields.event_ts_ms < MIN_EVENT_TS_MS:
            failures.append(
                FieldFailure(
                    "event_ts_ms",
                    QuarantineCause.RANGE,
                    "event time predates the first public AIS data",
                    fields.event_ts_ms,
                )
            )

        if (fields.lat is None) != (fields.lon is None):
            failures.append(
                FieldFailure(
                    "lat/lon",
                    QuarantineCause.SCHEMA,
                    "lat and lon must be supplied together",
                    (fields.lat, fields.lon),
                )
            )
        if fields.lat is not None and not -90.0 <= float(fields.lat) <= 90.0:
            failures.append(
                FieldFailure("lat", QuarantineCause.RANGE, "latitude outside -90..90", fields.lat)
            )
        if fields.lon is not None and not -180.0 <= float(fields.lon) <= 180.0:
            failures.append(
                FieldFailure(
                    "lon", QuarantineCause.RANGE, "longitude outside -180..180", fields.lon
                )
            )
        if fields.imo is not None and not 1_000_000 <= int(fields.imo) <= 9_999_999:
            failures.append(
                FieldFailure("imo", QuarantineCause.RANGE, "imo must be seven digits", fields.imo)
            )
        return failures

    def _quarantine(
        self,
        delivery: RawDelivery,
        cause: QuarantineCause,
        failures: list[FieldFailure],
        *,
        envelope: AisPosition | None = None,
        event_ts_ms: int | None = None,
    ) -> IngestOutcome:
        """Build a QUARANTINED outcome. The envelope is never returned to the pipeline.

        ``event_ts_ms`` is carried through even when no envelope could be built, because the
        quarantine partition is keyed on **event** time: a replayed historical file must land in
        the day its data is about, not the day someone re-ran the job. A range failure on
        latitude still knows when the transmission happened, and losing that would push the
        commonest quarantine cause onto the wrong time axis.
        """
        record = DispositionRecord(
            delivery_id=delivery.delivery_id,
            event_id=envelope.event_id if envelope else None,
            payload_hash=delivery.payload_hash,
            disposition=Disposition.QUARANTINED,
            lane=Lane.NONE,
            source=delivery.source,
            received_ts_ms=delivery.received_ts_ms,
            event_ts_ms=envelope.event_ts_ms if envelope else event_ts_ms,
            cause=cause,
            failures=tuple(failures),
        )
        return IngestOutcome(record=record)

    def _policy_reject(self, delivery: RawDelivery, *, policy: str, detail: str) -> IngestOutcome:
        """Build a POLICY_REJECTED outcome."""
        record = DispositionRecord(
            delivery_id=delivery.delivery_id,
            event_id=None,
            payload_hash=delivery.payload_hash,
            disposition=Disposition.POLICY_REJECTED,
            lane=Lane.NONE,
            source=delivery.source,
            received_ts_ms=delivery.received_ts_ms,
            policy=policy,
            context={"detail": detail},
        )
        return IngestOutcome(record=record)

    def _duplicate(
        self, delivery: RawDelivery, envelope: AisPosition, conflicts_with: str
    ) -> IngestOutcome:
        """Build a DUPLICATE outcome: one real event delivered twice."""
        record = DispositionRecord(
            delivery_id=delivery.delivery_id,
            event_id=envelope.event_id,
            payload_hash=envelope.payload_hash,
            disposition=Disposition.DUPLICATE,
            lane=Lane.NONE,
            source=delivery.source,
            received_ts_ms=delivery.received_ts_ms,
            event_ts_ms=envelope.event_ts_ms,
            conflicts_with=conflicts_with,
            context={"receiver": delivery.receiver},
        )
        return IngestOutcome(record=record)

    def _id_collision(
        self, delivery: RawDelivery, envelope: AisPosition, conflicts_with: str
    ) -> IngestOutcome:
        """Build an ID_COLLISION outcome.

        The row is kept — it produces a fact — because discarding it would hide a real conflict,
        and keeping only the first would make the result depend on arrival order.
        """
        record = DispositionRecord(
            delivery_id=delivery.delivery_id,
            event_id=envelope.event_id,
            payload_hash=envelope.payload_hash,
            disposition=Disposition.ID_COLLISION,
            lane=self.route(envelope.delay_ms),
            source=delivery.source,
            received_ts_ms=delivery.received_ts_ms,
            event_ts_ms=envelope.event_ts_ms,
            conflicts_with=conflicts_with,
        )
        return IngestOutcome(record=record, envelope=envelope)


def _plausible_event_ts(value: object) -> int | None:
    """Return *value* as an event timestamp when it could plausibly be one, else None.

    Used so a quarantined delivery keeps its event time for partitioning even though it never
    produced an envelope. A value that is not an in-range integer is not usable as a time axis,
    and guessing would put rows in the wrong partition.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if not MIN_EVENT_TS_MS <= value <= 4_102_444_800_000:
        return None
    return value


def _dominant_cause(failures: Iterable[FieldFailure]) -> QuarantineCause:
    """Return the cause a quarantine record should carry when several kinds co-occur.

    Priority: parse beats identity beats schema beats range beats policy. The most structural
    failure is the one an operator must fix first, so it decides the partition.
    """
    priority = {
        QuarantineCause.PARSE: 0,
        QuarantineCause.IDENTITY: 1,
        QuarantineCause.SCHEMA: 2,
        QuarantineCause.RANGE: 3,
        QuarantineCause.POLICY: 4,
    }
    causes = [failure.cause for failure in failures]
    if not causes:
        return QuarantineCause.SCHEMA
    return min(causes, key=lambda cause: priority[cause])


def verify_identity(envelope: AisPosition) -> bool:
    """Return True when the envelope's ``event_id`` matches its own fields.

    Used by the oracle and by the Bronze reader: a row whose identity does not reproduce has been
    altered, and must not be trusted.
    """
    return envelope.event_id == compute_event_id(
        source=envelope.source,
        mmsi=envelope.mmsi,
        event_ts_ms=envelope.event_ts_ms,
        lat=envelope.lat,
        lon=envelope.lon,
        sog=envelope.sog,
        cog=envelope.cog,
    )
