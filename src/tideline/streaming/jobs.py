"""Publishing vessel events to Gold as versioned effects.

The vessel processor decides *what happened* (module 5). This module decides *what is published*,
and it is where architecture rules 1, 2 and 5 meet: an effect is keyed on its business identity
and merged, never overwritten; a correction is a new version; and late data corrects Gold instead
of appending to it.

The piece that needs explaining is the correction of a dark window by data that arrives after it
was published.

The processor can withdraw a silence finding only while it still holds the hull's state. Once a
window has been closed - the hull came back - the processor has moved on, and a message that
arrives later still, from *inside* that window, can no longer reach it. That message is not
noise: a provider that goes down for two hours and then backfills one position from the middle of
the hole has just proved the vessel was never dark for two hours. Something has to withdraw the
published window, and it has to be something that knows what was published. That is this module.

So two rules decide a window's fate here:

* a window whose final span falls below the hull's threshold is **retracted**, not closed. It
  should never have been published, whether the shrinking happened before or after confirmation;
* a late position that lands inside a live window splits it, and each half is published only if it
  still exceeds the threshold.

Both are stated as transformations of the published set, so running them twice changes nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from tideline.common.errors import ProofFailure
from tideline.common.hashing import alert_id
from tideline.streaming.late_correction import Correction, CorrectionReason, LateCorrector
from tideline.streaming.silver import SilverRow
from tideline.streaming.sinks import Effect, InMemoryVersionedSink
from tideline.streaming.vessel_processor import ProcessorOutput, VesselEvent, VesselEventKind

#: Effect code for a dark-gap finding.
DARK_GAP_CODE: Final[str] = "DARK_GAP"

#: Rule version mixed into every effect identity. Bumping it republishes every finding, which is
#: what a changed detection rule should do.
PUBLISHER_VERSION: Final[str] = "gold_publisher/1"


def dark_gap_identity(*, vessel_key: str, window_start_ms: int) -> str:
    """Return the idempotent identity of a dark window (architecture rule 5).

    The window's *start* - the last position before the silence - is its identity. Its end is not:
    the end moves when the hull comes back, and when late data shortens the window, and an
    identity that moved with it would publish a second finding about the same silence instead of
    correcting the first.
    """
    return alert_id(
        vessel=vessel_key,
        event_window=f"{DARK_GAP_CODE}:{window_start_ms}",
        rule_version=PUBLISHER_VERSION,
    )


def window_start_of(event: VesselEvent) -> int | None:
    """Return the start of the silence window an event is about, if it is about one.

    The start is read from the event's context where the processor states it outright, and
    reconstructed from the span only where it does not. Both paths are needed, and using one alone
    was a real bug: a *confirmed* finding is stamped at ``start + threshold + L`` while carrying a
    gap of one threshold, so subtracting the gap from the event time lands one allowed-lateness
    past the true start - and published a second, phantom window for every gap.
    """
    if not event.kind.is_silence or event.gap_ms is None:
        return None
    stated = event.context.get("last_position_ts_ms")
    if isinstance(stated, int):
        return stated
    return event.event_ts_ms - event.gap_ms


@dataclass(frozen=True, slots=True)
class DarkWindow:
    """A published dark-gap window, as Gold currently states it."""

    effect_id: str
    vessel_key: str
    mmsi: int
    window_start_ms: int
    window_end_ms: int | None
    gap_ms: int
    threshold_ms: int
    confirmed: bool = False
    retracted: bool = False

    @property
    def qualifies(self) -> bool:
        """True when the window is still long enough to be a finding."""
        return self.gap_ms >= self.threshold_ms

    @property
    def is_open_ended(self) -> bool:
        """True while the hull has not come back."""
        return self.window_end_ms is None

    def contains(self, event_ts_ms: int) -> bool:
        """True when a position at this time falls strictly inside the window."""
        if event_ts_ms <= self.window_start_ms:
            return False
        return self.window_end_ms is None or event_ts_ms < self.window_end_ms

    def to_payload(self) -> dict[str, Any]:
        """Return the effect payload."""
        return {
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "window_start_ms": self.window_start_ms,
            "window_end_ms": self.window_end_ms,
            "gap_ms": self.gap_ms,
            "threshold_ms": self.threshold_ms,
            "confirmed": self.confirmed,
            "publisher_version": PUBLISHER_VERSION,
        }

    def to_row(self) -> dict[str, Any]:
        """Return the row form used by proof receipts and the oracle comparison."""
        return {
            "effect_id": self.effect_id,
            "subject_key": self.vessel_key,
            "mmsi": self.mmsi,
            "window_start_ms": self.window_start_ms,
            "window_end_ms": self.window_end_ms,
            "gap_ms": self.gap_ms,
            "threshold_ms": self.threshold_ms,
            "confirmed": self.confirmed,
            "retracted": self.retracted,
        }

    @classmethod
    def from_effect(cls, effect: Effect) -> DarkWindow:
        """Rebuild a window from its published effect."""
        payload = effect.payload
        end = payload.get("window_end_ms")
        return cls(
            effect_id=effect.effect_id,
            vessel_key=str(payload.get("vessel_key", effect.subject_key)),
            mmsi=int(payload.get("mmsi", 0)),
            window_start_ms=int(payload.get("window_start_ms", effect.event_ts_ms)),
            window_end_ms=None if end is None else int(end),
            gap_ms=int(payload.get("gap_ms", 0)),
            threshold_ms=int(payload.get("threshold_ms", 0)),
            confirmed=bool(payload.get("confirmed", False)),
            retracted=effect.retracted,
        )


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    """What one publish or correction pass did. Every event falls into exactly one count."""

    offered: int
    published: tuple[str, ...] = ()
    revised: tuple[str, ...] = ()
    retracted: tuple[str, ...] = ()
    ignored: int = 0
    corrections: tuple[Correction, ...] = ()

    @property
    def accounted(self) -> int:
        """How many offered events reached an outcome."""
        return len(self.published) + len(self.revised) + len(self.retracted) + self.ignored

    @property
    def unaccounted(self) -> int:
        """Offered events with no outcome. Must always be zero."""
        return self.offered - self.accounted

    @property
    def changed(self) -> int:
        """How many statements actually changed Gold."""
        return len(self.published) + len(self.revised) + len(self.retracted)

    def assert_conserved(self) -> None:
        """Check every offered event reached exactly one outcome (pillar 1, publish scope).

        Raises:
            ProofFailure: if an event was neither published, revised, retracted nor ignored.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "the publisher did not account for every event",
                offered=self.offered,
                accounted=self.accounted,
                unaccounted=self.unaccounted,
            )

    def __add__(self, other: PublishReceipt) -> PublishReceipt:
        """Combine two receipts."""
        return PublishReceipt(
            offered=self.offered + other.offered,
            published=self.published + other.published,
            revised=self.revised + other.revised,
            retracted=self.retracted + other.retracted,
            ignored=self.ignored + other.ignored,
            corrections=self.corrections + other.corrections,
        )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "offered": self.offered,
            "published": len(self.published),
            "revised": len(self.revised),
            "retracted": len(self.retracted),
            "ignored": self.ignored,
            "unaccounted": self.unaccounted,
        }


class GoldPublisher:
    """Turns vessel events into versioned effects, and corrects them when late data lands.

    Holds the published window set so a correction can be expressed as a change to it. The sink
    remains the system of record: the window set is a projection of what was merged, and
    :meth:`reload` rebuilds it from the sink alone.
    """

    __slots__ = ("_corrector", "_windows")

    def __init__(self, corrector: LateCorrector) -> None:
        """Create a publisher over a late corrector and its sink."""
        self._corrector = corrector
        self._windows: dict[str, DarkWindow] = {}
        self.reload()

    @property
    def corrector(self) -> LateCorrector:
        """The corrector that versions and logs every statement."""
        return self._corrector

    @property
    def sink(self) -> InMemoryVersionedSink:
        """The sink holding the published effects."""
        return self._corrector.sink

    def reload(self) -> None:
        """Rebuild the window projection from the sink's live effects."""
        self._windows = {
            effect.effect_id: DarkWindow.from_effect(effect)
            for effect in self.sink.by_code(DARK_GAP_CODE)
            if not effect.superseded
        }

    def windows(self) -> tuple[DarkWindow, ...]:
        """Every window Gold has ever stated, in start order."""
        return tuple(
            sorted(self._windows.values(), key=lambda item: (item.vessel_key, item.window_start_ms))
        )

    def live_windows(self) -> tuple[DarkWindow, ...]:
        """The windows Gold currently asserts: published, not withdrawn."""
        return tuple(window for window in self.windows() if not window.retracted)

    def window_for(self, effect_id: str) -> DarkWindow | None:
        """Return one window by effect id."""
        return self._windows.get(effect_id)

    # --- publishing -----------------------------------------------------------------------

    def apply(self, output: ProcessorOutput, *, late: bool = False) -> PublishReceipt:
        """Publish everything one processor output decided."""
        return self.apply_events(output.events, late=late)

    def apply_events(self, events: Sequence[VesselEvent], *, late: bool = False) -> PublishReceipt:
        """Publish a sequence of vessel events in order.

        Args:
            events: the events to publish. Position events are ignored here: they are detector
                input, not findings, and publishing one per position would make Gold a copy of
                Silver.
            late: whether these events came from rows behind the watermark, which is recorded in
                the correction trail so the control tower can tell a slow feed from a broken one.
        """
        receipt = PublishReceipt(offered=0)
        for event in events:
            receipt = receipt + self._apply_one(event, late=late)
        return receipt

    def correct_for_late_rows(self, rows: Iterable[SilverRow]) -> PublishReceipt:
        """Correct published windows that late positions have disproved.

        A position inside a live window splits it. Each half is published only if it still exceeds
        the hull's threshold, so a backfilled message from the middle of a two-hour hole withdraws
        the finding, while one near the edge merely shortens it.
        """
        receipt = PublishReceipt(offered=0)
        for row in rows:
            if row.lat is None:
                continue
            for window in self._live_for(row.vessel_key):
                if not window.contains(row.event_ts_ms):
                    continue
                receipt = receipt + self._split(window, row)
        return receipt

    def verify(self) -> int:
        """Verify the correction log and the sink together, and return entries checked."""
        return self._corrector.verify()

    # --- internals ------------------------------------------------------------------------

    def _live_for(self, vessel_key: str) -> tuple[DarkWindow, ...]:
        """Live windows for one hull, oldest first."""
        return tuple(
            window
            for window in sorted(self._windows.values(), key=lambda item: item.window_start_ms)
            if window.vessel_key == vessel_key and not window.retracted
        )

    def _apply_one(self, event: VesselEvent, *, late: bool) -> PublishReceipt:
        """Publish one vessel event."""
        start_ms = window_start_of(event)
        if start_ms is None or event.threshold_ms is None:
            return PublishReceipt(offered=1, ignored=1)

        effect_id = dark_gap_identity(vessel_key=event.vessel_key, window_start_ms=start_ms)
        match event.kind:
            case VesselEventKind.SILENCE_OPENED:
                window = DarkWindow(
                    effect_id=effect_id,
                    vessel_key=event.vessel_key,
                    mmsi=event.mmsi,
                    window_start_ms=start_ms,
                    window_end_ms=None,
                    gap_ms=event.gap_ms or 0,
                    threshold_ms=event.threshold_ms,
                    confirmed=False,
                )
                return PublishReceipt(offered=1) + self._state(
                    window, late=late, reason=_reason(late)
                )
            case VesselEventKind.SILENCE_CONFIRMED:
                existing = self._windows.get(effect_id)
                window = DarkWindow(
                    effect_id=effect_id,
                    vessel_key=event.vessel_key,
                    mmsi=event.mmsi,
                    window_start_ms=start_ms,
                    window_end_ms=None if existing is None else existing.window_end_ms,
                    gap_ms=event.gap_ms or 0,
                    threshold_ms=event.threshold_ms,
                    confirmed=True,
                )
                return PublishReceipt(offered=1) + self._state(
                    window, late=late, reason=_reason(late)
                )
            case VesselEventKind.SILENCE_RETRACTED:
                return PublishReceipt(offered=1) + self._withdraw(effect_id, late=late)
            case VesselEventKind.SILENCE_CLOSED:
                gap_ms = event.gap_ms or 0
                if gap_ms < event.threshold_ms:
                    # The hull came back sooner than the finding claimed: the silence was never
                    # long enough to report. Withdraw it rather than publish a shorter one.
                    return PublishReceipt(offered=1) + self._withdraw(effect_id, late=late)
                existing = self._windows.get(effect_id)
                window = DarkWindow(
                    effect_id=effect_id,
                    vessel_key=event.vessel_key,
                    mmsi=event.mmsi,
                    window_start_ms=start_ms,
                    window_end_ms=event.event_ts_ms,
                    gap_ms=gap_ms,
                    threshold_ms=event.threshold_ms,
                    confirmed=True if existing is None else existing.confirmed,
                )
                return PublishReceipt(offered=1) + self._state(
                    window, late=late, reason=_reason(late)
                )
            case _:
                return PublishReceipt(offered=1, ignored=1)

    def _state(self, window: DarkWindow, *, late: bool, reason: CorrectionReason) -> PublishReceipt:
        """Publish or revise one window."""
        existed = window.effect_id in self._windows
        effect = Effect(
            effect_id=window.effect_id,
            code=DARK_GAP_CODE,
            subject_key=window.vessel_key,
            event_ts_ms=window.window_start_ms,
            system_ts_ms=0,
            payload=window.to_payload(),
        )
        result = self._corrector.publish([effect], reason=reason, detail=_detail(late))
        self._windows[window.effect_id] = replace(window, retracted=False)
        if existed:
            return PublishReceipt(
                offered=0, revised=(window.effect_id,), corrections=result.corrections
            )
        return PublishReceipt(
            offered=0, published=(window.effect_id,), corrections=result.corrections
        )

    def _withdraw(self, effect_id: str, *, late: bool) -> PublishReceipt:
        """Retract a published window, if it is still standing."""
        window = self._windows.get(effect_id)
        if window is None or window.retracted:
            # Nothing was published, or it has already been withdrawn. Retracting again would add
            # a version that says nothing new.
            return PublishReceipt(offered=0, ignored=1)
        result = self._corrector.retract(effect_id, DARK_GAP_CODE, detail=_detail(late))
        self._windows[effect_id] = replace(window, retracted=True)
        return PublishReceipt(offered=0, retracted=(effect_id,), corrections=result.corrections)

    def _split(self, window: DarkWindow, row: SilverRow) -> PublishReceipt:
        """Apply a late position that lands inside *window*, splitting it in two.

        Each half is one offered item in the receipt, so the accounting stays a real check: the
        leading half always reaches an outcome, and the trailing half exists only when the hull
        had already come back.
        """
        receipt = PublishReceipt(offered=1 if window.is_open_ended else 2)

        left_ms = row.event_ts_ms - window.window_start_ms
        if left_ms >= window.threshold_ms:
            receipt = receipt + self._state(
                replace(window, window_end_ms=row.event_ts_ms, gap_ms=left_ms, retracted=False),
                late=True,
                reason=CorrectionReason.LATE_ARRIVAL,
            )
        else:
            receipt = receipt + self._withdraw(window.effect_id, late=True)

        if window.window_end_ms is None:
            return receipt

        right_ms = window.window_end_ms - row.event_ts_ms
        if right_ms < window.threshold_ms:
            return receipt + PublishReceipt(offered=0, ignored=1)
        tail = DarkWindow(
            effect_id=dark_gap_identity(
                vessel_key=window.vessel_key, window_start_ms=row.event_ts_ms
            ),
            vessel_key=window.vessel_key,
            mmsi=window.mmsi,
            window_start_ms=row.event_ts_ms,
            window_end_ms=window.window_end_ms,
            gap_ms=right_ms,
            threshold_ms=window.threshold_ms,
            confirmed=window.confirmed,
        )
        return receipt + self._state(tail, late=True, reason=CorrectionReason.LATE_ARRIVAL)


def _reason(late: bool) -> CorrectionReason:
    """Return the correction reason for a statement from this lane."""
    return CorrectionReason.LATE_ARRIVAL if late else CorrectionReason.RESTATEMENT


def _detail(late: bool) -> dict[str, Any]:
    """Return the correction detail recorded with a statement."""
    return {"source": "late_lane" if late else "stream", "publisher": PUBLISHER_VERSION}


@dataclass(frozen=True, slots=True)
class GoldState:
    """A snapshot of what Gold asserts, for the proof receipt and the oracle comparison."""

    windows: tuple[DarkWindow, ...] = ()
    effects_digest: str = ""
    corrections: int = 0
    log_digest: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def live(self) -> tuple[DarkWindow, ...]:
        """The windows Gold currently asserts."""
        return tuple(window for window in self.windows if not window.retracted)

    def to_rows(self) -> list[dict[str, Any]]:
        """Return the live windows as comparison rows."""
        return [window.to_row() for window in self.live]


def snapshot(publisher: GoldPublisher) -> GoldState:
    """Capture what Gold asserts right now."""
    return GoldState(
        windows=publisher.windows(),
        effects_digest=publisher.sink.effects_digest(),
        corrections=len(publisher.corrector.log),
        log_digest=publisher.corrector.log.digest(),
    )
