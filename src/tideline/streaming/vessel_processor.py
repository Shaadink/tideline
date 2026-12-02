"""The per-vessel stateful core: memory, event-time timers and the silence lifecycle.

This is the decision core the Spark ``StatefulProcessor`` shell drives, and the same object the
pure-Python runtime drives directly (ADR 0003, ADR 0004). It holds no Spark types, reads no clock
and performs no IO, so the whole correctness suite — chaos scenarios included — exercises the real
production logic rather than a reimplementation of it.

It does two things.

**It remembers.** For each hull it keeps a bounded, event-time-ordered window of recent positions,
the last draught, and the identity fields as last reported. Every detector in module 7 is a
predicate over that window, so the window is maintained once, here, and the detectors stay pure
functions of it.

**It keeps time.** A vessel going dark is the absence of data, and absence cannot be detected by a
record arriving — only by event time passing without one. That needs timers on event time, which is
what :class:`TimerTable` provides: a timer is due when the *watermark* reaches it, never when the
wall clock does. A replay of last week's data fires exactly the timers the live run fired, in
exactly the same order.

The silence lifecycle is deliberately three-stage, because "the vessel went dark" and "we have not
received anything yet" are different statements and a product that confuses them will cry wolf:

1. **OPENED** — the watermark has passed ``last_position + threshold``. The gap is real in event
   time, but data that is merely slow could still fill it, so this is a provisional finding.
2. **CONFIRMED** — the watermark has passed ``last_position + threshold + L``. Nothing in window
   can arrive to fill the gap any more. This is the finding an analyst should see.
3. **RETRACTED** — a position arrived inside a provisional gap. The finding is withdrawn, with the
   row that withdrew it named. A gap that has already been confirmed is *not* retracted by late
   data: it is closed by a correction (``streaming/late_correction.py``), because withdrawing a
   published finding and correcting it are different acts with different audit consequences.

Every emitted event carries a deterministic id derived from the hull, the event window and the
processor version, so a sink can MERGE on it and a re-run produces no second effect (pillar 2).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from tideline.common.config import LanePolicy
from tideline.common.errors import ProofFailure
from tideline.common.hashing import alert_id
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.reference.geo import Point
from tideline.reference.zones_h3 import OPEN_SEA_GAP_HOURS
from tideline.streaming.silver import SILVER_SCHEMA_VERSION, SilverRow, Suppression

#: Version of the processor's own logic, folded into every emitted event id so that a logic change
#: produces new ids rather than silently altering the meaning of existing ones.
PROCESSOR_VERSION: Final[str] = "vessel_processor/1"

#: How many recent positions are kept per hull. Enough for the widest detector window in use (the
#: six-hour loiter test at a one-minute reporting rate), and bounded so one chatty transmitter
#: cannot grow the state without limit.
POSITION_WINDOW: Final[int] = 400

#: Event-time span of the retained position window. Positions older than this are dropped even if
#: the count limit has not been reached.
POSITION_WINDOW_MS: Final[int] = 8 * MS_PER_HOUR

#: Hard cap on tracked hulls, mirroring the Silver normaliser's bound.
VESSEL_CAPACITY: Final[int] = 250_000

#: Event-time horizon after which a hull with no timers is forgotten.
VESSEL_HORIZON_MS: Final[int] = 24 * MS_PER_HOUR

#: How many times the due-timer set is re-read within one watermark advance before the
#: processor declares the timer logic non-terminating. Two rounds is all the silence lifecycle
#: needs; the margin exists so a future timer kind fails loudly rather than spinning.
MAX_TIMER_ROUNDS: Final[int] = 8

#: Minimum gap, in milliseconds, that a closed silence must have had to be worth reporting. Below
#: this it is a reporting hiccup, not a dark period.
MIN_REPORTABLE_GAP_MS: Final[int] = 10 * MS_PER_MINUTE


class TimerKind(StrEnum):
    """What a due timer means."""

    DARK_GAP_OPEN = "DARK_GAP_OPEN"
    DARK_GAP_CONFIRM = "DARK_GAP_CONFIRM"


class VesselEventKind(StrEnum):
    """What the processor emitted."""

    POSITION = "POSITION"
    SILENCE_OPENED = "SILENCE_OPENED"
    SILENCE_CONFIRMED = "SILENCE_CONFIRMED"
    SILENCE_RETRACTED = "SILENCE_RETRACTED"
    SILENCE_CLOSED = "SILENCE_CLOSED"

    @property
    def is_silence(self) -> bool:
        """True for the four events of the silence lifecycle."""
        return self is not VesselEventKind.POSITION

    @property
    def is_provisional(self) -> bool:
        """True when the event may still be withdrawn by data that has not arrived yet."""
        return self is VesselEventKind.SILENCE_OPENED


@dataclass(frozen=True, slots=True)
class TrackPoint:
    """One retained position for a hull.

    A narrow projection of :class:`~tideline.streaming.silver.SilverRow`: the detectors need
    kinematics and context, not provenance, and keeping the window narrow is what makes a
    four-hundred-point window per hull affordable.
    """

    event_id: str
    event_ts_ms: int
    lat: float
    lon: float
    sog: float | None
    cog: float | None
    draught: float | None
    nav_status: int | None
    h3_sts: str
    zone_ids: tuple[str, ...]
    port_locode: str | None
    in_anchorage: bool
    moored: bool
    implied_speed_knots: float | None
    distance_km: float | None
    gap_ms: int | None

    @property
    def point(self) -> Point:
        """The position."""
        return Point(self.lat, self.lon)

    @classmethod
    def from_row(cls, row: SilverRow) -> TrackPoint | None:
        """Project a Silver row, or None when it carries no position."""
        if row.lat is None or row.lon is None or row.h3_sts is None:
            return None
        return cls(
            event_id=row.event_id,
            event_ts_ms=row.event_ts_ms,
            lat=row.lat,
            lon=row.lon,
            sog=row.sog,
            cog=row.cog,
            draught=row.draught,
            nav_status=row.nav_status,
            h3_sts=row.h3_sts,
            zone_ids=row.zone_ids,
            port_locode=row.port_locode,
            in_anchorage=row.in_anchorage,
            moored=row.is_moored_or_anchored,
            implied_speed_knots=row.implied_speed_knots,
            distance_km=row.distance_km,
            gap_ms=row.gap_ms,
        )


@dataclass(frozen=True, slots=True)
class Timer:
    """An event-time timer for one hull."""

    vessel_key: str
    mmsi: int
    kind: TimerKind
    due_ms: int
    opened_from_ts_ms: int
    threshold_ms: int

    @property
    def sort_key(self) -> tuple[int, str, str]:
        """Deterministic firing order: by due time, then hull, then kind."""
        return (self.due_ms, self.vessel_key, str(self.kind))


@dataclass(frozen=True, slots=True)
class VesselEvent:
    """One thing the processor decided, ready for the detectors and for a sink."""

    event_key: str
    kind: VesselEventKind
    vessel_key: str
    mmsi: int
    event_ts_ms: int
    watermark_ms: int
    gap_ms: int | None = None
    threshold_ms: int | None = None
    from_event_id: str | None = None
    to_event_id: str | None = None
    context: dict[str, Any] = field(default_factory=dict)

    @property
    def is_provisional(self) -> bool:
        """True when this event may still be withdrawn."""
        return self.kind.is_provisional

    def to_row(self) -> dict[str, Any]:
        """Return the sink row form."""
        return {
            "event_key": self.event_key,
            "kind": str(self.kind),
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "event_ts_ms": self.event_ts_ms,
            "watermark_ms": self.watermark_ms,
            "gap_ms": self.gap_ms,
            "threshold_ms": self.threshold_ms,
            "from_event_id": self.from_event_id,
            "to_event_id": self.to_event_id,
            "processor_version": PROCESSOR_VERSION,
            "context": dict(self.context),
        }


def position_event_key(*, vessel_key: str, event_id: str) -> str:
    """Return the deterministic id for a position event.

    Keyed on the Bronze row's own ``event_id`` rather than on the hull and the event time, because
    a hull can legitimately have two distinct facts at the same instant — two receivers, or a
    transmitter reporting twice in one second with different positions. Keying those on time alone
    would merge them into one event in the sink, and a finding would disappear with no error
    anywhere.
    """
    return alert_id(
        vessel=vessel_key,
        event_window=f"{VesselEventKind.POSITION}:{event_id}",
        rule_version=PROCESSOR_VERSION,
    )


def vessel_event_key(
    *, vessel_key: str, kind: VesselEventKind, window_start_ms: int, window_end_ms: int | None
) -> str:
    """Return the deterministic id for one emitted event.

    Built from the hull, the event window and the processor version, so two runs over the same data
    produce identical ids and a sink that MERGEs on this key cannot create a second effect.
    """
    window = f"{window_start_ms}:{window_end_ms if window_end_ms is not None else '-'}"
    return alert_id(
        vessel=vessel_key, event_window=f"{kind}:{window}", rule_version=PROCESSOR_VERSION
    )


@dataclass(slots=True)
class VesselMemory:
    """Everything the processor remembers about one hull."""

    vessel_key: str
    mmsi: int
    last_event_ts_ms: int
    positions: deque[TrackPoint] = field(default_factory=lambda: deque(maxlen=POSITION_WINDOW))
    last_position_ts_ms: int | None = None
    gap_threshold_ms: int = int(OPEN_SEA_GAP_HOURS * MS_PER_HOUR)
    imo: int | None = None
    vessel_name: str | None = None
    call_sign: str | None = None
    flag: str | None = None
    ship_type: int | None = None
    last_draught: float | None = None
    silence_open_from_ms: int | None = None
    silence_confirmed: bool = False
    ever_eligible: bool = False
    rows_seen: int = 0

    @property
    def last_point(self) -> TrackPoint | None:
        """The most recent retained position."""
        return self.positions[-1] if self.positions else None

    @property
    def has_open_silence(self) -> bool:
        """True while a silence finding is outstanding, provisional or confirmed."""
        return self.silence_open_from_ms is not None

    def window(self, *, since_ms: int | None = None) -> tuple[TrackPoint, ...]:
        """Return the retained positions, optionally only those at or after *since_ms*."""
        if since_ms is None:
            return tuple(self.positions)
        return tuple(point for point in self.positions if point.event_ts_ms >= since_ms)

    def prune(self, now_event_ts_ms: int) -> None:
        """Drop positions older than the retained event-time span."""
        horizon = now_event_ts_ms - POSITION_WINDOW_MS
        while self.positions and self.positions[0].event_ts_ms < horizon:
            self.positions.popleft()


class TimerTable:
    """Event-time timers, at most one per hull and kind.

    Re-registering a timer for the same hull and kind replaces it, which is what makes the common
    case — every new position pushing the silence deadline out — a constant-cost update rather than
    a growing pile of stale deadlines.
    """

    __slots__ = ("_timers",)

    def __init__(self) -> None:
        self._timers: dict[tuple[str, TimerKind], Timer] = {}

    def __len__(self) -> int:
        return len(self._timers)

    def __iter__(self) -> Iterator[Timer]:
        return iter(sorted(self._timers.values(), key=lambda timer: timer.sort_key))

    def set(self, timer: Timer) -> None:
        """Register or replace a timer."""
        self._timers[(timer.vessel_key, timer.kind)] = timer

    def get(self, vessel_key: str, kind: TimerKind) -> Timer | None:
        """Return a hull's timer of one kind, or None."""
        return self._timers.get((vessel_key, kind))

    def clear(self, vessel_key: str, kind: TimerKind) -> Timer | None:
        """Remove a timer and return it, or None if there was none."""
        return self._timers.pop((vessel_key, kind), None)

    def clear_vessel(self, vessel_key: str) -> tuple[Timer, ...]:
        """Remove every timer for one hull and return them."""
        removed = [
            self._timers.pop(key)
            for key in [item for item in self._timers if item[0] == vessel_key]
        ]
        return tuple(removed)

    def due(self, watermark_ms: int) -> tuple[Timer, ...]:
        """Return the timers the watermark has reached, in deterministic firing order."""
        return tuple(
            sorted(
                (timer for timer in self._timers.values() if timer.due_ms <= watermark_ms),
                key=lambda timer: timer.sort_key,
            )
        )


@dataclass(frozen=True, slots=True)
class ProcessorOutput:
    """What one call to the processor produced."""

    events: tuple[VesselEvent, ...]
    timers_set: tuple[Timer, ...] = ()
    timers_cleared: tuple[Timer, ...] = ()

    def of_kind(self, kind: VesselEventKind) -> tuple[VesselEvent, ...]:
        """Return the emitted events of one kind."""
        return tuple(event for event in self.events if event.kind is kind)

    def __add__(self, other: ProcessorOutput) -> ProcessorOutput:
        """Concatenate two outputs, preserving order."""
        return ProcessorOutput(
            events=self.events + other.events,
            timers_set=self.timers_set + other.timers_set,
            timers_cleared=self.timers_cleared + other.timers_cleared,
        )


class VesselProcessor:
    """Per-vessel state and the silence lifecycle.

    Stateful and deterministic. Fed Silver rows in the order the stream delivered them, and told
    where the watermark has reached, it produces the same events every time. It never reads a
    clock: the only times it compares are event times carried by the data and the watermark it is
    given.
    """

    __slots__ = ("_capacity", "_horizon_ms", "_lateness_ms", "_memory", "_timers", "_watermark_ms")

    def __init__(
        self,
        *,
        policy: LanePolicy | None = None,
        capacity: int = VESSEL_CAPACITY,
        horizon_ms: int = VESSEL_HORIZON_MS,
    ) -> None:
        """Create a processor.

        Args:
            policy: lane policy, read for the allowed lateness ``L`` that sets the confirmation
                delay. Defaults to the configured one and is checked for consistency.
            capacity: hard cap on tracked hulls.
            horizon_ms: event-time horizon after which a quiet hull with no timers is forgotten.

        Raises:
            ValueError: if a bound is not positive.
        """
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        if horizon_ms <= 0:
            raise ValueError("horizon must be positive")
        resolved = LanePolicy() if policy is None else policy
        resolved.validate_consistency()
        self._lateness_ms = resolved.lateness_ms
        self._capacity = capacity
        self._horizon_ms = horizon_ms
        self._memory: dict[str, VesselMemory] = {}
        self._timers = TimerTable()
        self._watermark_ms = 0

    @property
    def lateness_ms(self) -> int:
        """The allowed lateness used as the confirmation delay."""
        return self._lateness_ms

    @property
    def watermark_ms(self) -> int:
        """The watermark as last reported to the processor."""
        return self._watermark_ms

    @property
    def timers(self) -> TimerTable:
        """The timer table, exposed for metrics and tests."""
        return self._timers

    @property
    def tracked_vessels(self) -> int:
        """How many hulls currently have memory."""
        return len(self._memory)

    def memory_for(self, vessel_key: str) -> VesselMemory | None:
        """Return a hull's memory, or None."""
        return self._memory.get(vessel_key)

    # --- ingestion ------------------------------------------------------------------------

    def handle(self, row: SilverRow) -> ProcessorOutput:
        """Fold one Silver row into the hull's memory and return what it caused.

        Two different notions of "usable" meet here, and keeping them apart matters.

        A **rate-capped** position is excess: the hull already reported forty times this minute, so
        this row adds no information. It updates memory but moves nothing — a burst must not be
        able to withdraw a published finding.

        A position from an MMSI **on probation** is different. It is a real, singular observation;
        probation only says it is not yet trusted enough to raise alerts on. So it can close or
        retract an outstanding silence finding — the dark period demonstrably ended — but it cannot
        arm the *first* timer for a hull that has never been trusted, because one ping from a
        never-before-seen MMSI is as likely to be a decoding artefact as a vessel. A hull that has
        been trusted once and returns after a long silence is back on probation by
        :data:`~tideline.streaming.silver.PROBATION_TTL_MS`, and it does arm again: otherwise a
        vessel that went dark for five hours could never have that gap closed.
        """
        memory = self._memory.get(row.vessel_key)
        if memory is None:
            memory = VesselMemory(
                vessel_key=row.vessel_key, mmsi=row.mmsi, last_event_ts_ms=row.event_ts_ms
            )
            self._memory[row.vessel_key] = memory
            self._enforce_capacity()

        self._remember_identity(memory, row)
        point = TrackPoint.from_row(row)
        events: list[VesselEvent] = []
        timers_set: list[Timer] = []
        timers_cleared: list[Timer] = []

        if point is not None:
            events.append(self._position_event(row))
            observation = Suppression.RATE_CAPPED not in row.suppressions
            resolution = self._resolve_silence(memory, row, timers_cleared) if observation else None
            if resolution is not None:
                events.append(resolution)
            memory.positions.append(point)
            memory.prune(max(memory.last_event_ts_ms, row.event_ts_ms))
            memory.ever_eligible = memory.ever_eligible or row.eligible_for_detection
            if row.event_ts_ms >= (memory.last_position_ts_ms or 0):
                memory.last_position_ts_ms = row.event_ts_ms
                if row.draught is not None:
                    memory.last_draught = row.draught
                if row.dark_gap_threshold_hours is not None:
                    memory.gap_threshold_ms = int(row.dark_gap_threshold_hours * MS_PER_HOUR)
                if observation and memory.ever_eligible:
                    timers_set.append(self._arm_silence(memory))

        memory.last_event_ts_ms = max(memory.last_event_ts_ms, row.event_ts_ms)
        memory.rows_seen += 1
        return ProcessorOutput(
            events=tuple(events),
            timers_set=tuple(timers_set),
            timers_cleared=tuple(timers_cleared),
        )

    def handle_all(self, rows: Iterable[SilverRow]) -> ProcessorOutput:
        """Fold many rows in order."""
        output = ProcessorOutput(events=())
        for row in rows:
            output = output + self.handle(row)
        return output

    # --- time ----------------------------------------------------------------------------

    def advance_watermark(self, watermark_ms: int) -> ProcessorOutput:
        """Move the watermark forward and fire every timer it has reached.

        Raises:
            ValueError: if the watermark would move backwards. The caller owns a monotone
                watermark (``streaming/lanes.py``); accepting a lower value here would let a
                replayed batch re-fire timers that have already fired.
        """
        if watermark_ms < self._watermark_ms:
            raise ValueError(f"watermark moved backwards: {watermark_ms} < {self._watermark_ms}")
        self._watermark_ms = watermark_ms
        events: list[VesselEvent] = []
        timers_set: list[Timer] = []
        timers_cleared: list[Timer] = []

        # Firing a timer can arm another that is *already* due — opening a gap arms its
        # confirmation, and a watermark that jumped a whole backlog may be past both. So the due
        # set is re-read until it is empty, rather than snapshotted once: otherwise a catch-up
        # batch would open every gap and confirm none, and a replay would disagree with the live
        # run about how many findings there were.
        for _ in range(MAX_TIMER_ROUNDS):
            due = self._timers.due(watermark_ms)
            if not due:
                break
            for timer in due:
                memory = self._memory.get(timer.vessel_key)
                fired = self._timers.clear(timer.vessel_key, timer.kind)
                if memory is None:  # pragma: no cover - memory is dropped with its timers
                    continue
                if fired is not None:
                    timers_cleared.append(fired)
                if timer.kind is TimerKind.DARK_GAP_OPEN:
                    events.append(self._open_silence(memory, timer))
                    timers_set.append(self._arm_confirmation(memory, timer))
                else:
                    confirmed = self._confirm_silence(memory, timer)
                    if confirmed is not None:
                        events.append(confirmed)
        else:
            raise ProofFailure(
                "timer firing did not settle; a timer is re-arming itself at or before its own "
                "deadline",
                watermark_ms=watermark_ms,
                outstanding=len(self._timers),
            )

        self._evict(watermark_ms)
        return ProcessorOutput(
            events=tuple(events),
            timers_set=tuple(timers_set),
            timers_cleared=tuple(timers_cleared),
        )

    # --- internals ------------------------------------------------------------------------

    def _position_event(self, row: SilverRow) -> VesselEvent:
        """Emit the position event the detectors consume."""
        return VesselEvent(
            event_key=position_event_key(vessel_key=row.vessel_key, event_id=row.event_id),
            kind=VesselEventKind.POSITION,
            vessel_key=row.vessel_key,
            mmsi=row.mmsi,
            event_ts_ms=row.event_ts_ms,
            watermark_ms=self._watermark_ms,
            gap_ms=row.gap_ms,
            from_event_id=row.event_id,
            context={
                "eligible": row.eligible_for_detection,
                "out_of_order": row.out_of_order,
                "silver_schema_version": SILVER_SCHEMA_VERSION,
            },
        )

    def _remember_identity(self, memory: VesselMemory, row: SilverRow) -> None:
        """Record the identity fields as last reported.

        Values are only ever filled in, never cleared: a message that omits the ship's name is
        silent about it rather than asserting it has none, and forgetting the name on every
        position report would make the identity-change detector fire on message type alone.
        """
        if row.imo is not None:
            memory.imo = row.imo
        if row.vessel_name is not None:
            memory.vessel_name = row.vessel_name
        if row.call_sign is not None:
            memory.call_sign = row.call_sign
        if row.flag is not None:
            memory.flag = row.flag
        if row.ship_type is not None:
            memory.ship_type = row.ship_type

    def _arm_silence(self, memory: VesselMemory) -> Timer:
        """Arm or re-arm the hull's silence timer from its latest position."""
        anchor = memory.last_position_ts_ms or memory.last_event_ts_ms
        timer = Timer(
            vessel_key=memory.vessel_key,
            mmsi=memory.mmsi,
            kind=TimerKind.DARK_GAP_OPEN,
            due_ms=anchor + memory.gap_threshold_ms,
            opened_from_ts_ms=anchor,
            threshold_ms=memory.gap_threshold_ms,
        )
        self._timers.set(timer)
        return timer

    def _arm_confirmation(self, memory: VesselMemory, opened: Timer) -> Timer:
        """Arm the confirmation timer one allowed-lateness after the gap opened.

        Until the watermark passes this point, in-window data could still fill the gap, so the
        finding stays provisional.
        """
        timer = Timer(
            vessel_key=memory.vessel_key,
            mmsi=memory.mmsi,
            kind=TimerKind.DARK_GAP_CONFIRM,
            due_ms=opened.due_ms + self._lateness_ms,
            opened_from_ts_ms=opened.opened_from_ts_ms,
            threshold_ms=opened.threshold_ms,
        )
        self._timers.set(timer)
        return timer

    def _open_silence(self, memory: VesselMemory, timer: Timer) -> VesselEvent:
        """Emit the provisional silence finding."""
        memory.silence_open_from_ms = timer.opened_from_ts_ms
        memory.silence_confirmed = False
        return VesselEvent(
            event_key=vessel_event_key(
                vessel_key=memory.vessel_key,
                kind=VesselEventKind.SILENCE_OPENED,
                window_start_ms=timer.opened_from_ts_ms,
                window_end_ms=timer.due_ms,
            ),
            kind=VesselEventKind.SILENCE_OPENED,
            vessel_key=memory.vessel_key,
            mmsi=memory.mmsi,
            event_ts_ms=timer.due_ms,
            watermark_ms=self._watermark_ms,
            gap_ms=timer.threshold_ms,
            threshold_ms=timer.threshold_ms,
            from_event_id=memory.last_point.event_id if memory.last_point else None,
            context={"provisional": True, "last_position_ts_ms": timer.opened_from_ts_ms},
        )

    def _confirm_silence(self, memory: VesselMemory, timer: Timer) -> VesselEvent | None:
        """Emit the confirmed silence finding, if the gap is still open."""
        if memory.silence_open_from_ms != timer.opened_from_ts_ms:
            # A position arrived and retracted the provisional finding before confirmation. The
            # confirmation timer is stale; firing it would confirm a gap that no longer exists.
            return None
        memory.silence_confirmed = True
        return VesselEvent(
            event_key=vessel_event_key(
                vessel_key=memory.vessel_key,
                kind=VesselEventKind.SILENCE_CONFIRMED,
                window_start_ms=timer.opened_from_ts_ms,
                window_end_ms=timer.due_ms - self._lateness_ms,
            ),
            kind=VesselEventKind.SILENCE_CONFIRMED,
            vessel_key=memory.vessel_key,
            mmsi=memory.mmsi,
            event_ts_ms=timer.due_ms,
            watermark_ms=self._watermark_ms,
            gap_ms=timer.threshold_ms,
            threshold_ms=timer.threshold_ms,
            from_event_id=memory.last_point.event_id if memory.last_point else None,
            context={"provisional": False, "last_position_ts_ms": timer.opened_from_ts_ms},
        )

    def _resolve_silence(
        self, memory: VesselMemory, row: SilverRow, timers_cleared: list[Timer]
    ) -> VesselEvent | None:
        """Close or retract an outstanding silence finding when a position arrives.

        A provisional finding is **retracted**: it should never have been published. A confirmed
        finding is **closed**: it was true, and the arriving position ends the dark period. The two
        are different acts with different audit consequences, so they are different events.

        The caller has already established that this row is a real observation rather than
        rate-capped excess.
        """
        opened_from = memory.silence_open_from_ms
        if opened_from is None:
            return self._close_untimed_gap(memory, row)
        if row.event_ts_ms <= opened_from:
            # The position predates the silence window, so it cannot fill it. Out-of-order data
            # from before the hull went quiet must not withdraw a finding about the quiet that
            # followed it: the gap from the last position onwards is still unbroken.
            return None

        confirmed = memory.silence_confirmed
        memory.silence_open_from_ms = None
        memory.silence_confirmed = False
        for timer_kind in (TimerKind.DARK_GAP_OPEN, TimerKind.DARK_GAP_CONFIRM):
            cleared = self._timers.clear(memory.vessel_key, timer_kind)
            if cleared is not None:
                timers_cleared.append(cleared)

        outcome = VesselEventKind.SILENCE_CLOSED if confirmed else VesselEventKind.SILENCE_RETRACTED
        return VesselEvent(
            event_key=vessel_event_key(
                vessel_key=memory.vessel_key,
                kind=outcome,
                window_start_ms=opened_from,
                window_end_ms=row.event_ts_ms,
            ),
            kind=outcome,
            vessel_key=memory.vessel_key,
            mmsi=memory.mmsi,
            event_ts_ms=row.event_ts_ms,
            watermark_ms=self._watermark_ms,
            gap_ms=row.event_ts_ms - opened_from,
            threshold_ms=memory.gap_threshold_ms,
            from_event_id=memory.last_point.event_id if memory.last_point else None,
            to_event_id=row.event_id,
            context={"was_confirmed": confirmed},
        )

    def _close_untimed_gap(self, memory: VesselMemory, row: SilverRow) -> VesselEvent | None:
        """Report a gap that passed without a timer firing.

        This is the backfill and catch-up case: a batch that jumps the watermark past a whole dark
        period in one step would otherwise produce no silence event at all, because the timer's
        deadline and the position that ends it arrive together. The gap is reported as closed
        rather than as opened-then-closed, since it was never provisional.
        """
        last = memory.last_position_ts_ms
        if last is None or row.event_ts_ms <= last:
            return None
        gap_ms = row.event_ts_ms - last
        if gap_ms < max(memory.gap_threshold_ms, MIN_REPORTABLE_GAP_MS):
            return None
        return VesselEvent(
            event_key=vessel_event_key(
                vessel_key=memory.vessel_key,
                kind=VesselEventKind.SILENCE_CLOSED,
                window_start_ms=last,
                window_end_ms=row.event_ts_ms,
            ),
            kind=VesselEventKind.SILENCE_CLOSED,
            vessel_key=memory.vessel_key,
            mmsi=memory.mmsi,
            event_ts_ms=row.event_ts_ms,
            watermark_ms=self._watermark_ms,
            gap_ms=gap_ms,
            threshold_ms=memory.gap_threshold_ms,
            to_event_id=row.event_id,
            context={"was_confirmed": False, "timer_fired": False},
        )

    def _evict(self, watermark_ms: int) -> None:
        """Forget hulls whose story has finished and which have been quiet past the horizon.

        "Finished" means two things, and both are needed. There must be no armed timer, because a
        timer with no memory behind it can produce nothing. And there must be no *provisional*
        silence finding, because withdrawing one later requires knowing what was published —
        whereas a finding that has already been confirmed is settled, and holding the hull in
        memory after that adds nothing a downstream sink does not already hold.
        """
        horizon = watermark_ms - self._horizon_ms
        for vessel_key in [
            key
            for key, memory in self._memory.items()
            if memory.last_event_ts_ms < horizon
            and not (memory.has_open_silence and not memory.silence_confirmed)
            and self._timers.get(key, TimerKind.DARK_GAP_OPEN) is None
            and self._timers.get(key, TimerKind.DARK_GAP_CONFIRM) is None
        ]:
            del self._memory[vessel_key]

    def _enforce_capacity(self) -> None:
        """Drop the oldest hulls once the hard cap is exceeded.

        Deterministic on ``(last event time, vessel key)``, so a replay drops exactly the hulls the
        live run dropped. Their timers go with them: a timer for a hull with no memory could never
        produce a meaningful finding.
        """
        if len(self._memory) <= self._capacity:
            return
        ordered = sorted(self._memory.items(), key=lambda item: (item[1].last_event_ts_ms, item[0]))
        for vessel_key, _ in ordered[: len(self._memory) - self._capacity]:
            del self._memory[vessel_key]
            self._timers.clear_vessel(vessel_key)


def run(
    processor: VesselProcessor,
    rows: Sequence[SilverRow],
    *,
    watermark_ms: int | None = None,
) -> ProcessorOutput:
    """Feed a batch of Silver rows and then advance the watermark, as the drivers do.

    The watermark defaults to the batch's own ``max(event_ts) - L``, matching what
    ``streaming/lanes.py`` would compute, so a caller that just wants the batch processed does not
    have to restate the rule.
    """
    output = processor.handle_all(rows)
    if watermark_ms is None:
        if not rows:
            return output
        watermark_ms = max(row.event_ts_ms for row in rows) - processor.lateness_ms
    return output + processor.advance_watermark(max(watermark_ms, processor.watermark_ms))
