"""Time discipline for TIDELINE.

Three rules, enforced here so no other module has to think about them:

1. **Every instant is timezone-aware UTC.** A naive ``datetime`` is a bug and is rejected, not
   silently localised.
2. **The wire and lake format is epoch milliseconds** (``int``). Milliseconds are enough for AIS
   and keep ``event_id`` hashing exact — see :mod:`tideline.common.hashing`.
3. **Business logic never reads the wall clock.** It takes a :class:`Clock`. Production passes
   :class:`SystemClock`; tests and chaos scenarios pass :class:`FixedClock` or
   :class:`ManualClock` and advance it explicitly (no ``sleep`` anywhere).

The bitemporal ledger's "still open" sentinel is :data:`SENTINEL_END` (9999-12-31T00:00:00Z),
chosen because it is representable in every target system (Python, Postgres ``timestamptz``,
Delta, DuckDB) and sorts after any real timestamp.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final, Protocol, runtime_checkable

from tideline.common.errors import TidelineError

MS_PER_SECOND: Final[int] = 1_000
MS_PER_MINUTE: Final[int] = 60_000
MS_PER_HOUR: Final[int] = 3_600_000
MS_PER_DAY: Final[int] = 86_400_000

#: Open-ended interval marker for bitemporal rows (architecture rule 2).
SENTINEL_END: Final[datetime] = datetime(9999, 12, 31, tzinfo=UTC)

#: The epoch itself, used to convert without going through the platform's own clock library.
EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)
SENTINEL_END_MS: Final[int] = 253_402_214_400_000

#: Earliest instant TIDELINE accepts for an AIS event. AIS predates this, but a position older
#: than the first public AIS data set is a parse error, not history.
MIN_EVENT_TIME: Final[datetime] = datetime(2000, 1, 1, tzinfo=UTC)


class TimeError(TidelineError):
    """A timestamp was naive, out of range, or otherwise unusable."""

    code = "time_error"


def ensure_utc(value: datetime) -> datetime:
    """Return *value* as an aware UTC datetime, rejecting naive input.

    Raises:
        TimeError: if *value* has no tzinfo.
    """
    if value.tzinfo is None:
        raise TimeError(
            "naive datetime rejected: every TIDELINE instant must be timezone-aware UTC",
            value=value.isoformat(),
        )
    return value.astimezone(UTC)


def to_epoch_ms(value: datetime) -> int:
    """Convert an aware datetime to epoch milliseconds, truncating toward the past.

    Truncation (floor) rather than rounding keeps ``to_epoch_ms`` monotone: a later instant can
    never map to an earlier millisecond.
    """
    aware = ensure_utc(value)
    seconds = aware.timestamp()
    # floor() on the millisecond, not round(), so monotonicity holds for negative epochs too.
    return int(seconds * 1000 // 1)


def from_epoch_ms(value: int) -> datetime:
    """Convert epoch milliseconds to an aware UTC datetime.

    Computed as an offset from the epoch rather than through ``datetime.fromtimestamp``, which
    delegates to the platform and raises ``OSError`` on Windows for instants beyond roughly the
    year 3000 - including the ledger's own open-interval sentinel. A number a caller sent us
    must never be able to turn a response into a 500, and a conversion whose range depends on
    which operating system is running it is not a conversion this product can rely on.

    Raises:
        TimeError: if the instant is outside what a datetime can hold at all. The bound belongs
            to the type, not to the platform.
    """
    if value == SENTINEL_END_MS:
        return SENTINEL_END
    try:
        return EPOCH + timedelta(milliseconds=value)
    except (OverflowError, OSError, ValueError) as exc:
        raise TimeError(
            "this instant is outside the range a timestamp can represent",
            epoch_ms=value,
        ) from exc


def is_sentinel(value: datetime | int) -> bool:
    """Return True when *value* is the open-ended interval sentinel."""
    if isinstance(value, int):
        return value == SENTINEL_END_MS
    return ensure_utc(value) == SENTINEL_END


def floor_to_ms(value: datetime) -> datetime:
    """Drop sub-millisecond precision so Python and the lake agree exactly."""
    return from_epoch_ms(to_epoch_ms(value))


def bucket_start_ms(timestamp_ms: int, bucket_ms: int) -> int:
    """Return the start of the fixed-size bucket containing *timestamp_ms*.

    Used for the STS 15-minute buckets and the per-minute rate cap. Buckets are aligned to the
    epoch, so two independent processes always agree on boundaries.
    """
    if bucket_ms <= 0:
        raise TimeError("bucket size must be positive", bucket_ms=bucket_ms)
    return (timestamp_ms // bucket_ms) * bucket_ms


def minute_bucket_ms(timestamp_ms: int) -> int:
    """Return the epoch-aligned event-minute containing *timestamp_ms*."""
    return bucket_start_ms(timestamp_ms, MS_PER_MINUTE)


def iso(value: datetime | int) -> str:
    """Render an instant as a canonical ISO-8601 UTC string with millisecond precision."""
    moment = from_epoch_ms(value) if isinstance(value, int) else ensure_utc(value)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_iso(text: str) -> datetime:
    """Parse an ISO-8601 timestamp, requiring an explicit offset or ``Z``.

    Raises:
        TimeError: if the text is unparseable or carries no timezone.
    """
    candidate = text.strip()
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise TimeError("unparseable timestamp", value=text) from exc
    if parsed.tzinfo is None:
        raise TimeError("timestamp without timezone rejected", value=text)
    return parsed.astimezone(UTC)


@runtime_checkable
class Clock(Protocol):
    """Source of 'now'. Business logic depends on this, never on the module-level wall clock."""

    def now(self) -> datetime:
        """Return the current instant as an aware UTC datetime."""
        ...

    def now_ms(self) -> int:
        """Return the current instant as epoch milliseconds."""
        ...


class SystemClock:
    """The real clock. The only place in TIDELINE that reads wall-clock time."""

    __slots__ = ()

    def now(self) -> datetime:
        """Return the current UTC instant."""
        return datetime.now(tz=UTC)

    def now_ms(self) -> int:
        """Return the current instant as epoch milliseconds."""
        return to_epoch_ms(self.now())


class FixedClock:
    """A clock frozen at a given instant. Deterministic by construction."""

    __slots__ = ("_moment",)

    def __init__(self, moment: datetime) -> None:
        self._moment = floor_to_ms(ensure_utc(moment))

    def now(self) -> datetime:
        """Return the frozen instant."""
        return self._moment

    def now_ms(self) -> int:
        """Return the frozen instant as epoch milliseconds."""
        return to_epoch_ms(self._moment)

    def __repr__(self) -> str:
        return f"FixedClock({iso(self._moment)})"


class ManualClock:
    """A clock advanced explicitly by the caller.

    This is how every timer test works: no ``sleep``, no flakiness, and the same code path as
    production because the processor only ever sees :class:`Clock`.
    """

    __slots__ = ("_moment",)

    def __init__(self, start: datetime) -> None:
        self._moment = floor_to_ms(ensure_utc(start))

    def now(self) -> datetime:
        """Return the current instant."""
        return self._moment

    def now_ms(self) -> int:
        """Return the current instant as epoch milliseconds."""
        return to_epoch_ms(self._moment)

    def advance(self, delta: timedelta) -> datetime:
        """Move the clock forward by *delta* and return the new instant.

        Raises:
            TimeError: if *delta* is negative. Time does not run backwards, not even in tests;
                a test that needs an earlier instant should construct a new clock.
        """
        if delta < timedelta(0):
            raise TimeError("a clock may not move backwards", delta_seconds=delta.total_seconds())
        self._moment = floor_to_ms(self._moment + delta)
        return self._moment

    def advance_ms(self, milliseconds: int) -> datetime:
        """Move the clock forward by *milliseconds* and return the new instant."""
        return self.advance(timedelta(milliseconds=milliseconds))

    def set_to(self, moment: datetime) -> datetime:
        """Jump the clock to *moment*, which must not be in its past."""
        target = floor_to_ms(ensure_utc(moment))
        if target < self._moment:
            raise TimeError(
                "a clock may not move backwards",
                current=iso(self._moment),
                requested=iso(target),
            )
        self._moment = target
        return self._moment

    def __repr__(self) -> str:
        return f"ManualClock({iso(self._moment)})"


def validate_event_time(value: datetime, *, now: datetime, max_skew_ms: int = MS_PER_DAY) -> None:
    """Reject event times that cannot be real.

    Args:
        value: the claimed event time.
        now: the current instant, from a :class:`Clock`.
        max_skew_ms: how far into the future a delivery may claim to be. AIS receivers do emit
            small positive skew; a day is generous and still catches nonsense such as year 2099.

    Raises:
        TimeError: if the event time is before :data:`MIN_EVENT_TIME` or too far ahead.
    """
    aware = ensure_utc(value)
    if aware < MIN_EVENT_TIME:
        raise TimeError(
            "event time predates the first public AIS data",
            event_time=iso(aware),
            minimum=iso(MIN_EVENT_TIME),
        )
    skew_ms = to_epoch_ms(aware) - to_epoch_ms(ensure_utc(now))
    if skew_ms > max_skew_ms:
        raise TimeError(
            "event time is implausibly far in the future",
            event_time=iso(aware),
            now=iso(now),
            skew_ms=skew_ms,
            max_skew_ms=max_skew_ms,
        )
