"""The live AIS feed: poll a source, feed the pipeline, and tell the truth about coverage (D2, K5).

Fintraffic Digitraffic publishes the whole Finnish AIS picture as one GeoJSON snapshot. It is free,
needs no key, and is a *point-in-time view*: the same position comes back until the vessel moves.
That shape dictates three things, and each is a deliberate choice rather than an accident of the
API:

* **Repeats are not filtered here.** They are real duplicates and the boundary labels them
  ``DUPLICATE``. Dropping them in the adapter would make them invisible to the conservation count,
  and pillar 1 would be proving a smaller claim than it appears to.
* **Event time comes from ``timestampExternal``.** Never from the poll, never from
  ``properties.timestamp`` (which is the AIS second-of-minute field). A poller that stamped arrival
  time as event time would destroy the only ordering TIDELINE trusts.
* **A failed poll is recorded, not swallowed.** Every failure becomes an
  :class:`~tideline.detect.dark_gap.OutageWindow`, which the dark-gap detector uses to attribute
  that silence to the provider. This is the whole content of chaos scenario 8: the first thing an
  unhandled feed outage produces is a dark-fleet alert for every hull the feed covered, which is
  the fastest way to teach an investigator to ignore the product.

The loop itself is injectable - clock, HTTP client and sleeper all come from the caller - so the
unit tests drive thousands of simulated polls, including outages and recoveries, without opening a
socket or waiting a second. One integration test, marked ``integration``, actually calls Fintraffic.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:  # pragma: no cover - import cycle only matters to the type checker
    import httpx

from tideline.common.config import Settings, get_settings
from tideline.common.errors import AdapterError
from tideline.common.logging import get_logger
from tideline.common.net import USER_AGENT as NETWORK_USER_AGENT
from tideline.common.timeutil import Clock, SystemClock
from tideline.detect.dark_gap import OutageWindow
from tideline.ingest.adapters.base import FeedHealth
from tideline.ingest.adapters.digitraffic import DigitrafficAdapter
from tideline.ingest.envelope import RawDelivery
from tideline.streaming.pipeline import BatchOutcome, LivePipeline, PipelineReceipt

#: Identifies this client to the services it calls, from ``common.net`` so every outbound request
#: in the system says the same thing. Digitraffic asks every automated caller to send a
#: ``Digitraffic-User`` header so it can contact a misbehaving client. It names the software and
#: nothing about the person running it: a user agent is not a place for anybody's identity.
USER_AGENT: Final[str] = NETWORK_USER_AGENT

#: Seconds between polls. The snapshot is refreshed about every few seconds and a vessel reports at
#: most every couple of seconds, so 30 s loses nothing a risk product uses while keeping the load
#: on a free public service modest.
DEFAULT_INTERVAL_SECONDS: Final[float] = 30.0

#: How long a window the feed-health counters cover.
HEALTH_WINDOW_MS: Final[int] = 10 * 60 * 1000

#: How many outage windows are retained. The detector only needs those overlapping a retained
#: track, and an unbounded list is an unbounded process.
MAX_OUTAGES: Final[int] = 256

#: Request timeout. Longer than a healthy response needs, short enough that a hung connection
#: becomes a recorded outage rather than a stalled pipeline.
DEFAULT_TIMEOUT_SECONDS: Final[float] = 30.0

logger = get_logger(__name__)


@dataclass(slots=True)
class FeedTracker:
    """Rolling feed-health counters for one source.

    Answers the only question that separates a dark vessel from a dark feed: was anything at all
    arriving while this hull was silent?
    """

    source: str
    window_ms: int = HEALTH_WINDOW_MS
    connected: bool = True
    _arrivals: list[tuple[int, int]] = field(default_factory=list)
    _last_message_ts_ms: int | None = None

    def observe(self, *, received_ts_ms: int, mmsis: Sequence[int]) -> None:
        """Record one successful poll."""
        self.connected = True
        self._last_message_ts_ms = received_ts_ms
        for mmsi in mmsis:
            self._arrivals.append((received_ts_ms, mmsi))
        self._trim(received_ts_ms)

    def observe_failure(self, *, at_ms: int) -> None:
        """Record a poll that did not come back with data."""
        self.connected = False
        self._trim(at_ms)

    def health(self, *, now_ms: int) -> FeedHealth:
        """Return the coverage banner's view of this feed."""
        self._trim(now_ms)
        return FeedHealth(
            source=self.source,
            last_message_ts_ms=self._last_message_ts_ms,
            messages_in_window=len(self._arrivals),
            window_ms=self.window_ms,
            distinct_vessels=len({mmsi for _, mmsi in self._arrivals}),
            connected=self.connected,
        )

    def _trim(self, now_ms: int) -> None:
        """Forget arrivals older than the window."""
        cutoff = now_ms - self.window_ms
        if self._arrivals and self._arrivals[0][0] < cutoff:
            self._arrivals = [item for item in self._arrivals if item[0] >= cutoff]


@dataclass(slots=True)
class OutageLog:
    """The provider outages observed so far, merged and bounded.

    Consecutive failed polls are one outage, not several: a detector asking "was the feed down when
    this gap began" wants the period, and a list of adjacent instants would answer the question
    only by luck. Two failures are the same outage when the second begins within *grace_ms* of the
    end of the first - which is why the grace is a poll interval and not a constant. A feed polled
    every thirty seconds is down continuously if it fails at t and again at t+30s; one polled
    hourly is not.
    """

    source: str
    grace_ms: int = int(DEFAULT_INTERVAL_SECONDS * 2 * 1000)
    max_windows: int = MAX_OUTAGES
    windows: list[OutageWindow] = field(default_factory=list)

    def record(self, *, from_ms: int, to_ms: int) -> OutageWindow:
        """Record an outage, extending the last one when it continues it."""
        if self.windows:
            last = self.windows[-1]
            if from_ms <= last.to_ts_ms + self.grace_ms:
                merged = OutageWindow(
                    source=self.source,
                    from_ts_ms=min(last.from_ts_ms, from_ms),
                    to_ts_ms=max(last.to_ts_ms, to_ms),
                )
                self.windows[-1] = merged
                return merged
        window = OutageWindow(source=self.source, from_ts_ms=from_ms, to_ts_ms=to_ms)
        self.windows.append(window)
        if len(self.windows) > self.max_windows:
            del self.windows[: len(self.windows) - self.max_windows]
        return window

    def as_tuple(self) -> tuple[OutageWindow, ...]:
        """Every retained outage, oldest first."""
        return tuple(self.windows)

    def total_ms(self) -> int:
        """How long the feed has been down in all, over the retained windows."""
        return sum(max(0, window.to_ts_ms - window.from_ts_ms) for window in self.windows)


@dataclass(frozen=True, slots=True)
class PollResult:
    """What one poll did."""

    index: int
    at_ms: int
    deliveries: int
    outcome: BatchOutcome | None
    failure: str | None = None

    @property
    def ok(self) -> bool:
        """True when the poll returned data the pipeline accepted."""
        return self.failure is None

    def to_row(self) -> dict[str, Any]:
        """Return the row form the ops log prints per poll."""
        row: dict[str, Any] = {
            "poll": self.index,
            "at_ms": self.at_ms,
            "deliveries": self.deliveries,
            "ok": self.ok,
        }
        if self.outcome is not None:
            row.update(self.outcome.to_row())
        if self.failure is not None:
            row["failure"] = self.failure
        return row


def fetch_snapshot(
    *,
    client: httpx.Client | None = None,
    settings: Settings | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> Mapping[str, Any]:
    """Download one Digitraffic AIS snapshot.

    The only function in this module that opens a connection. Everything above it works from a
    document, so a test or a replay is never at the mercy of a public service.

    Args:
        client: an ``httpx.Client`` to use. One is created and closed when omitted; the tests pass
            a client with a mock transport.
        settings: configuration, for the endpoint.
        timeout_seconds: request timeout.

    Returns:
        The decoded GeoJSON feature collection.

    Raises:
        AdapterError: if the service does not answer with a usable payload. The caller turns that
            into a recorded outage; it is never swallowed.
    """
    import httpx as _httpx

    url = (get_settings() if settings is None else settings).digitraffic_http
    headers = {
        "User-Agent": USER_AGENT,
        "Digitraffic-User": USER_AGENT,
        "Accept": "application/json",
    }
    owns_client = client is None
    http = (
        _httpx.Client(timeout=timeout_seconds, follow_redirects=True) if client is None else client
    )
    try:
        response = http.get(url, headers=headers)
        response.raise_for_status()
        document = response.json()
    except _httpx.HTTPError as exc:
        raise AdapterError("digitraffic snapshot request failed", source="digitraffic") from exc
    except ValueError as exc:
        raise AdapterError("digitraffic snapshot was not JSON", source="digitraffic") from exc
    finally:
        if owns_client:
            http.close()
    if not isinstance(document, Mapping):
        raise AdapterError(
            "digitraffic snapshot was not an object",
            source="digitraffic",
            kind=type(document).__name__,
        )
    return document


class LiveFeed:
    """Polls a live AIS source into a :class:`~tideline.streaming.pipeline.LivePipeline`.

    Owns the two things a pipeline must not: the network, and the notion of "now". Everything it
    learns about coverage - how many messages arrived, how many hulls, when the feed was down - it
    hands to the pipeline as data, so the detectors never have to guess whether silence was the
    vessel's or the provider's.
    """

    __slots__ = (
        "_adapter",
        "_client",
        "_clock",
        "_fetch",
        "_interval",
        "_outages",
        "_pipeline",
        "_polls",
        "_results",
        "_tracker",
    )

    def __init__(
        self,
        pipeline: LivePipeline,
        *,
        adapter: DigitrafficAdapter | None = None,
        clock: Clock | None = None,
        client: httpx.Client | None = None,
        fetch: Callable[[], Mapping[str, Any]] | None = None,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        keep_results: bool = False,
    ) -> None:
        """Create a feed over a pipeline.

        Args:
            pipeline: the pipeline each poll's deliveries are offered to.
            adapter: the source adapter; a Digitraffic one by default.
            clock: source of system time, injected so a test can drive the loop.
            client: an HTTP client passed to the default fetcher.
            fetch: a callable returning one snapshot document. Overrides *client*; this is how the
                tests inject recorded documents and failures.
            interval_seconds: seconds between polls.
            keep_results: keep a :class:`PollResult` per poll. Off by default for the same reason
                the pipeline does not keep batches.

        Raises:
            ValueError: if the interval is not positive.
        """
        if interval_seconds <= 0:
            raise ValueError("poll interval must be positive")
        self._pipeline = pipeline
        self._adapter = DigitrafficAdapter(clock=clock) if adapter is None else adapter
        self._clock: Clock = SystemClock() if clock is None else clock
        self._client = client
        self._fetch = fetch
        self._interval = interval_seconds
        self._tracker = FeedTracker(source=self._adapter.source)
        # Two poll intervals of slack: a single missed poll between two failures is the same
        # outage, while a feed that answered in between has genuinely recovered.
        self._outages = OutageLog(
            source=self._adapter.source, grace_ms=int(interval_seconds * 2 * 1000)
        )
        self._polls = 0
        self._results: list[PollResult] | None = [] if keep_results else None

    @property
    def pipeline(self) -> LivePipeline:
        """The pipeline this feed writes into."""
        return self._pipeline

    @property
    def polls(self) -> int:
        """How many polls have been attempted."""
        return self._polls

    @property
    def outages(self) -> tuple[OutageWindow, ...]:
        """Every provider outage this feed has observed."""
        return self._outages.as_tuple()

    @property
    def results(self) -> tuple[PollResult, ...]:
        """Every poll kept, when the feed was asked to keep them."""
        return () if self._results is None else tuple(self._results)

    def health(self) -> FeedHealth:
        """The coverage banner's view of this feed, right now."""
        return self._tracker.health(now_ms=self._clock.now_ms())

    def deliveries_from(self, document: Mapping[str, Any]) -> list[RawDelivery]:
        """Turn one snapshot into deliveries, stamped with the time they arrived."""
        received = self._clock.now_ms()
        return list(self._adapter.deliveries_from_snapshot(document, received_ts_ms=received))

    def poll_once(self) -> PollResult:
        """Fetch one snapshot and run it through the pipeline.

        A failure is recorded as an outage and returned, never raised: a poller that dies on the
        first bad response is a poller that reports a dark fleet the moment a public service
        hiccups.
        """
        index = self._polls
        self._polls += 1
        started_ms = self._clock.now_ms()
        try:
            document = self._snapshot()
        except AdapterError as exc:
            # The outage runs from the last good poll (or this attempt) to now, so a gap that
            # begins inside it is attributed to the provider.
            last_good = self._tracker.health(now_ms=started_ms).last_message_ts_ms
            window = self._outages.record(
                from_ms=started_ms if last_good is None else last_good,
                to_ms=self._clock.now_ms(),
            )
            self._tracker.observe_failure(at_ms=started_ms)
            logger.warning(
                "live feed poll failed",
                source=self._adapter.source,
                poll=index,
                outage_from_ms=window.from_ts_ms,
                outage_to_ms=window.to_ts_ms,
                error=str(exc),
            )
            return self._record(
                PollResult(
                    index=index, at_ms=started_ms, deliveries=0, outcome=None, failure=str(exc)
                )
            )

        deliveries = self.deliveries_from(document)
        self._tracker.observe(received_ts_ms=self._clock.now_ms(), mmsis=_mmsis(deliveries))
        outcome = self._pipeline.offer(deliveries, outages=self._outages.as_tuple())
        logger.info(
            "live feed poll",
            source=self._adapter.source,
            poll=index,
            **outcome.to_row(),
        )
        return self._record(
            PollResult(
                index=index,
                at_ms=started_ms,
                deliveries=len(deliveries),
                outcome=outcome,
            )
        )

    def run(
        self,
        *,
        polls: int,
        sleeper: Callable[[float], None] | None = None,
    ) -> PipelineReceipt:
        """Poll a fixed number of times, sleeping between polls, then verify the run.

        A bounded loop rather than ``while True``: the CLI asks for a duration and converts it,
        a test asks for three polls, and neither needs a signal handler to stop. There is one
        pipeline over all of them, so the watermark, the per-hull state and Gold carry across
        polls exactly as they would in a process that ran for a week.

        Args:
            polls: how many polls to make.
            sleeper: what to call between polls. ``time.sleep`` by default; a test passes a
                recorder and the loop takes no real time.

        Returns:
            The run's receipt, already verified.

        Raises:
            ValueError: if *polls* is not positive.
            ProofFailure: from :meth:`LivePipeline.finish` if anything went missing.
        """
        if polls <= 0:
            raise ValueError("poll count must be positive")
        import time

        wait = time.sleep if sleeper is None else sleeper
        for position in range(polls):
            self.poll_once()
            if position + 1 < polls:
                wait(self._interval)
        return self._pipeline.finish()

    def write_receipt(self, *, name: str = "live_receipt.json") -> Path:
        """Write the pipeline's receipt, with this feed's coverage added."""
        return self._pipeline.write_receipt(name=name)

    def coverage(self) -> dict[str, Any]:
        """What the control tower shows about this feed's own reliability."""
        health = self.health()
        return {
            **health.to_dict(),
            "polls": self._polls,
            "failed_polls": sum(1 for item in self.results if not item.ok),
            "outages": len(self._outages.windows),
            "outage_ms": self._outages.total_ms(),
        }

    # --- internals -------------------------------------------------------------------------

    def _snapshot(self) -> Mapping[str, Any]:
        """Return one snapshot document from the injected fetcher or the network."""
        if self._fetch is not None:
            return self._fetch()
        return fetch_snapshot(client=self._client)

    def _record(self, result: PollResult) -> PollResult:
        """Keep a poll result when the feed was asked to."""
        if self._results is not None:
            self._results.append(result)
        return result


def _mmsis(deliveries: Sequence[RawDelivery]) -> list[int]:
    """Return the MMSI of each delivery that carries a readable one.

    Used only for the coverage counters, so an unreadable identity is skipped here rather than
    raised: the boundary is what accounts for it, and it will.
    """
    out: list[int] = []
    for delivery in deliveries:
        payload = delivery.payload
        if not isinstance(payload, Mapping):
            continue
        properties = payload.get("properties")
        props: Mapping[str, Any] = properties if isinstance(properties, Mapping) else payload
        value = props.get("mmsi", payload.get("mmsi"))
        if isinstance(value, int) and not isinstance(value, bool):
            out.append(value)
    return out
