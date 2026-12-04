"""Adapter base types (feature M1, D1, D2).

An adapter has exactly two jobs:

1. **Fetch** deliveries from a source — a file, an HTTP endpoint, a websocket — and yield
   :class:`~tideline.ingest.envelope.RawDelivery` objects with the payload *unaltered*.
2. **Extract** the canonical fields from one payload, as a pure function.

Everything else — identity, normalisation, validation, dispositions, provenance — happens once, in
the ingest boundary. That is deliberate: adding a source must never be an opportunity to
re-implement the rules slightly differently.

The split also makes adapters testable without a network: ``extract`` is pure, and ``fetch`` is
exercised against recorded fixtures.

Two non-obvious rules every adapter follows:

* **Never repair a payload.** If a field is malformed, pass it through and let the boundary
  quarantine it with a cause. A silently repaired MMSI is a lost piece of evidence.
* **Event time comes from the source's own timestamp, never from "now".** An adapter that stamps
  arrival time as event time destroys the only ordering TIDELINE trusts.
"""

from __future__ import annotations

import abc
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from tideline.common.licences import SourceRegistration, source_for
from tideline.common.timeutil import Clock, SystemClock
from tideline.ingest.envelope import EnvelopeFields, RawDelivery
from tideline.ingest.validate import FieldExtractor


class AdapterCapability(abc.ABC):
    """What an adapter can do, so the CLI and tests can choose the right one."""

    #: Registered source id (must exist in ``tideline.common.licences.SOURCES``).
    source: ClassVar[str]
    #: True when the adapter streams live data.
    live: ClassVar[bool] = False
    #: True when the adapter reads historical files suitable for replay and backfill.
    historical: ClassVar[bool] = False
    #: True when the source needs a credential that may be absent.
    needs_credential: ClassVar[bool] = False

    @property
    def registration(self) -> SourceRegistration:
        """The licence registration for this adapter's source."""
        return source_for(self.source)


class AisAdapter(AdapterCapability, FieldExtractor):
    """Base class for every AIS source adapter."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        """Create the adapter.

        Args:
            clock: used only to stamp ``received_ts_ms``, never event time.
        """
        self._clock = SystemClock() if clock is None else clock

    @property
    def clock(self) -> Clock:
        """The clock used for received timestamps."""
        return self._clock

    @abc.abstractmethod
    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Return canonical fields for one source payload.

        Must be pure: no I/O, no clock, no state. Raise ``KeyError``, ``TypeError`` or
        ``ValueError`` when the payload cannot be mapped — the boundary turns that into a
        ``parse`` quarantine rather than losing the row.
        """

    def received_ts_ms(self, event_ts_ms: int | None = None) -> int:
        """Return the received timestamp to stamp on a delivery.

        Live adapters use the clock. Historical adapters override this to return the event time
        plus a declared publication delay, so a replay reproduces the original lane decisions
        instead of marking a whole historical file as DEFERRED.
        """
        return self._clock.now_ms()

    def deliver(
        self,
        payload: Mapping[str, Any],
        *,
        receiver: str | None = None,
        sequence: int | None = None,
        received_ts_ms: int | None = None,
    ) -> RawDelivery:
        """Wrap one payload as a delivery, without altering it."""
        return RawDelivery(
            source=self.source,
            payload=dict(payload),
            received_ts_ms=(self.received_ts_ms() if received_ts_ms is None else received_ts_ms),
            receiver=receiver,
            sequence=sequence,
        )


class HistoricalAisAdapter(AisAdapter):
    """Base class for file-based historical adapters (feature D1).

    Historical files are replayed, so ``received_ts_ms`` is derived from event time plus a
    declared :attr:`publication_delay_ms`. Stamping "now" instead would classify an entire
    backfill as DEFERRED and make a replay produce different alerts from the original run, which
    would destroy reproducibility (ADR 0001).
    """

    historical: ClassVar[bool] = True

    #: How long after the event the source publishes, used to reconstruct lane decisions.
    publication_delay_ms: ClassVar[int] = 60_000

    def received_ts_ms(self, event_ts_ms: int | None = None) -> int:
        """Return event time plus the declared publication delay."""
        if event_ts_ms is None:
            return self._clock.now_ms()
        return event_ts_ms + self.publication_delay_ms

    @abc.abstractmethod
    def read_rows(self, handle: Any) -> Iterator[Mapping[str, Any]]:
        """Yield raw payload mappings from an open file-like object."""

    def read_file(self, path: Path, *, receiver: str | None = None) -> Iterator[RawDelivery]:
        """Yield deliveries from a historical file on disk.

        ``utf-8-sig`` because both national publishers ship a byte-order mark, and a BOM left in
        place renames the first column - which silently loses every timestamp in the file.
        """
        with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
            yield from self.deliveries_from_rows(self.read_rows(handle), receiver=receiver)

    def deliveries_from_rows(
        self,
        rows: Iterator[Mapping[str, Any]],
        *,
        receiver: str | None = None,
        start_sequence: int = 0,
    ) -> Iterator[RawDelivery]:
        """Turn raw rows into deliveries, numbering them so replay is deterministic.

        A row whose event time cannot be read still becomes a delivery: the boundary must see it
        and quarantine it, because a row dropped here would never appear in any count and pillar 1
        could not detect the loss.
        """
        for offset, row in enumerate(rows, start=start_sequence):
            try:
                event_ts_ms: int | None = self.extract(row).event_ts_ms
            except (KeyError, TypeError, ValueError):
                event_ts_ms = None
            yield RawDelivery(
                source=self.source,
                payload=dict(row),
                received_ts_ms=self.received_ts_ms(event_ts_ms),
                receiver=receiver,
                sequence=offset,
            )


class LiveAisAdapter(AisAdapter):
    """Base class for live stream adapters (feature D2)."""

    live: ClassVar[bool] = True

    #: Seconds to wait before reconnecting after a stream error, doubling to a cap.
    reconnect_base_seconds: ClassVar[float] = 1.0
    reconnect_max_seconds: ClassVar[float] = 60.0

    def reconnect_delay_seconds(self, attempt: int) -> float:
        """Return the backoff delay for a reconnect attempt, capped.

        Deterministic (no jitter) so a provider-outage scenario is reproducible; the live CLI adds
        jitter at the call site where non-determinism is harmless.
        """
        if attempt <= 0:
            return 0.0
        delay = self.reconnect_base_seconds * 2.0 ** (attempt - 1)
        return min(delay, self.reconnect_max_seconds)


@dataclass(frozen=True, slots=True)
class FeedHealth:
    """What the coverage banner needs to know about a live feed (feature K5).

    Scenario 8 requires that a provider outage never produces false dark-gap alerts. That is only
    possible if the system knows the difference between "this vessel went silent" and "this feed
    went silent", which is what these counters are for.
    """

    source: str
    last_message_ts_ms: int | None
    messages_in_window: int
    window_ms: int
    distinct_vessels: int
    connected: bool

    @property
    def is_degraded(self) -> bool:
        """True when the feed is connected but delivering nothing."""
        return self.connected and self.messages_in_window == 0

    @property
    def is_down(self) -> bool:
        """True when the feed is not connected at all."""
        return not self.connected

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable form for the coverage banner and metrics."""
        return {
            "source": self.source,
            "last_message_ts_ms": self.last_message_ts_ms,
            "messages_in_window": self.messages_in_window,
            "window_ms": self.window_ms,
            "distinct_vessels": self.distinct_vessels,
            "connected": self.connected,
            "degraded": self.is_degraded,
            "down": self.is_down,
        }


def as_int(value: Any, *, field: str) -> int:
    """Parse an integer from a source field, rejecting anything lossy.

    Raises:
        ValueError: if the value is absent, empty, or not an exact integer. Adapters call this so
            the boundary receives a clean ``parse`` failure instead of a silently truncated number.
    """
    if value is None or value == "":
        raise ValueError(f"{field} is missing")
    if isinstance(value, bool):
        raise ValueError(f"{field} is a boolean, not an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != int(value):
            raise ValueError(f"{field} is not an exact integer: {value!r}")
        return int(value)
    text = str(value).strip()
    try:
        return int(text)
    except ValueError as exc:
        if "." in text:
            try:
                number = float(text)
            except ValueError:
                raise ValueError(f"{field} is not an integer: {value!r}") from exc
            if number == int(number):
                return int(number)
        raise ValueError(f"{field} is not an integer: {value!r}") from exc


def as_float(value: Any, *, field: str) -> float | None:
    """Parse an optional float from a source field, mapping blanks to None.

    Raises:
        ValueError: if a present value is not numeric.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} is a boolean, not a number")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"{field} is not a number: {value!r}") from exc


def as_optional_int(value: Any, *, field: str) -> int | None:
    """Parse an optional integer, mapping blanks to None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return as_int(value, field=field)


def as_text(value: Any) -> str | None:
    """Return a trimmed string, or None for a blank."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None
