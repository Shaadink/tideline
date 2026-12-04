"""Tests for the live feed poller (features D2, K5).

Three things are worth testing here and the rest is the pipeline's business:

* a poll turns a snapshot into deliveries with the *source's* event times;
* a failed poll becomes a recorded provider outage and never an exception, because a poller that
  dies on a bad response is a poller that reports a dark fleet the moment a public service
  hiccups - and the outage has to reach the detectors, which is chaos scenario 8;
* the coverage counters can tell "this vessel went silent" from "this feed went silent".

No test here opens a socket. The HTTP cases go through an ``httpx`` mock transport, and the loop
takes a sleeper so a run of polls takes no time at all. The one test that really calls Fintraffic
lives in ``tests/integration``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import REPO_ROOT
from tideline.common.config import get_settings
from tideline.common.errors import AdapterError
from tideline.common.timeutil import MS_PER_MINUTE, ManualClock, from_epoch_ms
from tideline.detect.engine import DetectionEngine, DetectionResult, VesselEvidence
from tideline.detect.publish import DEFAULT_EXCLUDED_CODES
from tideline.ingest.adapters import build_extractors
from tideline.ingest.live import (
    DEFAULT_INTERVAL_SECONDS,
    HEALTH_WINDOW_MS,
    USER_AGENT,
    FeedTracker,
    LiveFeed,
    OutageLog,
    PollResult,
    fetch_snapshot,
)
from tideline.streaming.pipeline import LivePipeline

pytestmark = pytest.mark.unit


class RecordingEngine(DetectionEngine):
    """A real engine that remembers the outages it was given.

    A subclass rather than a mock: the point of the test is that the outage travels all the way
    into detection, and a stub engine would prove only that the pipeline called something.
    """

    def __init__(self, **kwargs: Any) -> None:
        """Create the engine and an empty record."""
        super().__init__(**kwargs)
        self.seen: list[tuple[Any, ...]] = []

    def evaluate(
        self,
        evidence: Sequence[VesselEvidence],
        *,
        outages: Sequence[Any] = (),
        until_ms: int | None = None,
        sweeps: Sequence[Any] = (),
    ) -> DetectionResult:
        """Record the outages, then detect exactly as the engine would."""
        self.seen.append(tuple(outages))
        return super().evaluate(evidence, outages=outages, until_ms=until_ms, sweeps=sweeps)


FIXTURES = REPO_ROOT / "tests" / "fixtures" / "live"
NOW_MS = 1_700_000_000_000


def snapshot(index: int) -> dict[str, Any]:
    """Return one captured Digitraffic snapshot."""
    return json.loads((FIXTURES / f"digitraffic_snapshot_{index}.json").read_text(encoding="utf-8"))


def latest_event_ms(document: Mapping[str, Any]) -> int:
    """Return the newest event time in a snapshot."""
    return max(int(item["properties"]["timestampExternal"]) for item in document["features"])


def feed_for(
    root: Path,
    *documents: Mapping[str, Any],
    fail_on: frozenset[int] = frozenset(),
    keep_results: bool = True,
) -> tuple[LiveFeed, ManualClock]:
    """Return a feed that serves these documents in order, failing on the listed poll indexes.

    The clock starts just after the newest event in the fixtures, because a delivery received
    before it happened is a future-dated row and the boundary quarantines it - which would make
    every assertion below pass for the wrong reason.
    """
    newest = max(latest_event_ms(document) for document in documents)
    clock = ManualClock(from_epoch_ms(newest + MS_PER_MINUTE))
    pipeline = LivePipeline(
        root=root, extractors=build_extractors(clock=clock), clock=clock, keep_outcomes=True
    )
    calls = {"n": 0}

    def fetch() -> Mapping[str, Any]:
        index = calls["n"]
        calls["n"] += 1
        if index in fail_on:
            raise AdapterError("synthetic feed failure", source="digitraffic")
        return documents[min(index, len(documents) - 1)]

    feed = LiveFeed(pipeline, clock=clock, fetch=fetch, keep_results=keep_results)
    return feed, clock


class TestFeedTracker:
    """The counters that separate a dark vessel from a dark feed."""

    def test_a_fresh_tracker_is_connected_and_empty(self) -> None:
        health = FeedTracker(source="digitraffic").health(now_ms=NOW_MS)
        assert health.connected is True
        assert health.messages_in_window == 0
        assert health.last_message_ts_ms is None
        # Connected and delivering nothing is the definition of degraded.
        assert health.is_degraded is True

    def test_it_counts_messages_and_distinct_hulls(self) -> None:
        tracker = FeedTracker(source="digitraffic")
        tracker.observe(received_ts_ms=NOW_MS, mmsis=[1, 2, 2, 3])
        health = tracker.health(now_ms=NOW_MS)
        assert health.messages_in_window == 4
        assert health.distinct_vessels == 3
        assert health.last_message_ts_ms == NOW_MS
        assert health.is_degraded is False

    def test_it_forgets_arrivals_older_than_its_window(self) -> None:
        tracker = FeedTracker(source="digitraffic")
        tracker.observe(received_ts_ms=NOW_MS, mmsis=[1, 2])
        later = NOW_MS + HEALTH_WINDOW_MS + 1
        tracker.observe(received_ts_ms=later, mmsis=[3])
        health = tracker.health(now_ms=later)
        assert health.messages_in_window == 1
        assert health.distinct_vessels == 1

    def test_a_failure_marks_the_feed_down_without_erasing_what_arrived(self) -> None:
        tracker = FeedTracker(source="digitraffic")
        tracker.observe(received_ts_ms=NOW_MS, mmsis=[1])
        tracker.observe_failure(at_ms=NOW_MS + 1000)
        health = tracker.health(now_ms=NOW_MS + 1000)
        assert health.connected is False
        assert health.is_down is True
        assert health.last_message_ts_ms == NOW_MS

    def test_a_recovery_marks_it_connected_again(self) -> None:
        tracker = FeedTracker(source="digitraffic")
        tracker.observe_failure(at_ms=NOW_MS)
        tracker.observe(received_ts_ms=NOW_MS + 1000, mmsis=[1])
        assert tracker.health(now_ms=NOW_MS + 1000).connected is True


class TestOutageLog:
    """What the dark-gap detector is told about the feed's own silence."""

    def test_it_records_one_window(self) -> None:
        log = OutageLog(source="digitraffic")
        log.record(from_ms=NOW_MS, to_ms=NOW_MS + 1000)
        assert len(log.windows) == 1
        assert log.total_ms() == 1000

    def test_contiguous_failures_are_one_outage(self) -> None:
        log = OutageLog(source="digitraffic", grace_ms=1000)
        log.record(from_ms=NOW_MS, to_ms=NOW_MS + 1000)
        log.record(from_ms=NOW_MS + 500, to_ms=NOW_MS + 2000)
        # A detector asking "was the feed down when this gap began" wants the period, not a list
        # of adjacent instants.
        assert len(log.windows) == 1
        assert log.windows[0].from_ts_ms == NOW_MS
        assert log.windows[0].to_ts_ms == NOW_MS + 2000

    def test_a_separate_outage_after_a_recovery_is_its_own_window(self) -> None:
        log = OutageLog(source="digitraffic", grace_ms=1000)
        log.record(from_ms=NOW_MS, to_ms=NOW_MS + 1000)
        # Well beyond the grace, so the feed demonstrably answered in between.
        log.record(from_ms=NOW_MS + 50_000, to_ms=NOW_MS + 51_000)
        assert len(log.windows) == 2
        assert log.total_ms() == 2000

    def test_a_longer_poll_interval_widens_what_counts_as_one_outage(self) -> None:
        # The grace is a poll interval, not a constant: a feed polled hourly that fails twice
        # five minutes apart was not up in between.
        hourly = OutageLog(source="digitraffic", grace_ms=2 * 60 * 60 * 1000)
        hourly.record(from_ms=NOW_MS, to_ms=NOW_MS + 1000)
        hourly.record(from_ms=NOW_MS + 5 * 60_000, to_ms=NOW_MS + 5 * 60_000 + 1000)
        assert len(hourly.windows) == 1

    def test_the_log_is_bounded(self) -> None:
        log = OutageLog(source="digitraffic", grace_ms=1000, max_windows=3)
        for step in range(10):
            log.record(from_ms=NOW_MS + step * 10_000, to_ms=NOW_MS + step * 10_000 + 1000)
        assert len(log.windows) == 3
        # The newest are kept: an old outage no retained track overlaps cannot matter.
        assert log.windows[-1].from_ts_ms == NOW_MS + 9 * 10_000

    def test_a_window_covers_the_instant_it_spans(self) -> None:
        log = OutageLog(source="digitraffic", grace_ms=1000)
        window = log.record(from_ms=NOW_MS, to_ms=NOW_MS + 1000)
        assert window.covers(NOW_MS + 500) is True
        assert window.covers(NOW_MS - 1) is False
        assert window.covers(NOW_MS - 1, grace_ms=10) is True


class TestFetchSnapshot:
    """The one function that opens a connection."""

    def transport(self, handler: Any) -> httpx.Client:
        """Return a client whose requests are answered by *handler*."""
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_it_returns_the_decoded_document(self) -> None:
        document = snapshot(1)

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host == httpx.URL(get_settings().digitraffic_http).host
            return httpx.Response(200, json=document)

        with self.transport(handler) as client:
            assert fetch_snapshot(client=client)["type"] == "FeatureCollection"

    def test_it_identifies_itself_without_identifying_anybody(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(request.headers)
            return httpx.Response(200, json={"type": "FeatureCollection", "features": []})

        with self.transport(handler) as client:
            fetch_snapshot(client=client)
        # Digitraffic asks automated callers to identify themselves. It names the software, and
        # nothing about the person running it: a user agent is not a place for anybody's identity.
        assert seen["digitraffic-user"] == USER_AGENT
        assert seen["user-agent"] == USER_AGENT
        assert "@" not in USER_AGENT

    def test_an_error_status_becomes_an_adapter_error(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="try later")

        with self.transport(handler) as client, pytest.raises(AdapterError, match="request failed"):
            fetch_snapshot(client=client)

    def test_a_body_that_is_not_json_becomes_an_adapter_error(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>maintenance</html>")

        with self.transport(handler) as client, pytest.raises(AdapterError, match="not JSON"):
            fetch_snapshot(client=client)

    def test_a_json_array_is_refused_rather_than_half_read(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[1, 2, 3])

        with self.transport(handler) as client, pytest.raises(AdapterError, match="not an object"):
            fetch_snapshot(client=client)

    def test_a_transport_failure_becomes_an_adapter_error(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host")

        with self.transport(handler) as client, pytest.raises(AdapterError, match="request failed"):
            fetch_snapshot(client=client)


class TestPollOnce:
    """One poll, and what it leaves behind."""

    def test_it_feeds_every_feature_to_the_pipeline(self, tmp_path: Path) -> None:
        document = snapshot(1)
        feed, _ = feed_for(tmp_path, document)
        result = feed.poll_once()
        assert result.ok is True
        assert result.deliveries == len(document["features"])
        assert result.outcome is not None
        assert result.outcome.accepted > 0
        assert feed.pipeline.receipt.offered == result.deliveries

    def test_event_time_comes_from_the_source_not_from_the_poll(self, tmp_path: Path) -> None:
        document = snapshot(1)
        feed, clock = feed_for(tmp_path, document)
        feed.poll_once()
        rows = feed.pipeline.outcomes[0].silver
        assert rows
        assert max(row.event_ts_ms for row in rows) == latest_event_ms(document)
        assert all(row.event_ts_ms < clock.now_ms() for row in rows)

    def test_a_failure_is_recorded_as_an_outage_and_not_raised(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1), fail_on=frozenset({0}))
        result = feed.poll_once()
        assert result.ok is False
        assert result.failure is not None
        assert result.deliveries == 0
        assert len(feed.outages) == 1
        assert feed.health().connected is False

    def test_the_outage_reaches_the_detectors_on_the_next_poll(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = ManualClock(from_epoch_ms(latest_event_ms(document) + MS_PER_MINUTE))
        engine = RecordingEngine(skip_codes=DEFAULT_EXCLUDED_CODES)
        pipeline = LivePipeline(
            root=tmp_path,
            extractors=build_extractors(clock=clock),
            clock=clock,
            engine=engine,
        )
        calls = {"n": 0}

        def fetch() -> Mapping[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise AdapterError("synthetic feed failure", source="digitraffic")
            return document

        feed = LiveFeed(pipeline, clock=clock, fetch=fetch)
        feed.poll_once()
        clock.advance_ms(30_000)
        feed.poll_once()
        # Scenario 8 in one assertion: the feed's own silence is handed to the detector rather
        # than blamed on every hull the feed covered.
        assert engine.seen, "the second poll must evaluate something"
        assert engine.seen[-1], "the poll must pass the recorded outage to the engine"

    def test_consecutive_failures_are_one_outage(self, tmp_path: Path) -> None:
        feed, clock = feed_for(tmp_path, snapshot(1), fail_on=frozenset({0, 1, 2}))
        for _ in range(3):
            feed.poll_once()
            clock.advance_ms(30_000)
        assert len(feed.outages) == 1

    def test_polling_the_same_snapshot_twice_accepts_nothing_new(self, tmp_path: Path) -> None:
        document = snapshot(1)
        feed, clock = feed_for(tmp_path, document)
        feed.poll_once()
        clock.advance_ms(30_000)
        second = feed.poll_once()
        assert second.outcome is not None
        assert second.outcome.accepted == 0

    def test_a_poll_result_renders_a_row_for_the_ops_log(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1))
        row = feed.poll_once().to_row()
        assert row["poll"] == 0
        assert row["ok"] is True
        assert "failure" not in row

    def test_a_failed_poll_row_names_the_failure(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1), fail_on=frozenset({0}))
        row = feed.poll_once().to_row()
        assert row["ok"] is False
        assert "synthetic feed failure" in row["failure"]


class TestRun:
    """The bounded loop the CLI drives."""

    def test_it_polls_the_requested_number_of_times_and_sleeps_between(
        self, tmp_path: Path
    ) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1), snapshot(2))
        waits: list[float] = []
        receipt = feed.run(polls=3, sleeper=waits.append)
        assert feed.polls == 3
        # Three polls, two gaps: a sleep after the last one is time nobody asked for.
        assert waits == [DEFAULT_INTERVAL_SECONDS, DEFAULT_INTERVAL_SECONDS]
        assert receipt.batches == 3
        assert receipt.unaccounted == 0

    def test_one_pipeline_spans_every_poll(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1), snapshot(2))
        feed.run(polls=2, sleeper=lambda _seconds: None)
        # State carries across polls, as it would in a process that ran for a week.
        assert feed.pipeline.receipt.batches == 2
        assert feed.pipeline.hulls > 0

    def test_a_run_that_fails_every_poll_still_verifies(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1), fail_on=frozenset({0, 1}))
        receipt = feed.run(polls=2, sleeper=lambda _seconds: None)
        assert receipt.offered == 0
        assert len(feed.outages) == 1

    def test_it_refuses_a_poll_count_that_is_not_positive(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1))
        with pytest.raises(ValueError, match="poll count"):
            feed.run(polls=0)

    def test_it_refuses_an_interval_that_is_not_positive(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = ManualClock(from_epoch_ms(latest_event_ms(document) + MS_PER_MINUTE))
        pipeline = LivePipeline(
            root=tmp_path, extractors=build_extractors(clock=clock), clock=clock
        )
        with pytest.raises(ValueError, match="poll interval"):
            LiveFeed(pipeline, clock=clock, interval_seconds=0)

    def test_results_are_not_kept_unless_asked_for(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1), keep_results=False)
        feed.poll_once()
        # A live process must not accumulate one object per poll for ever.
        assert feed.results == ()


class TestCoverage:
    """What the control tower is told about the feed's own reliability."""

    def test_it_reports_polls_failures_and_outage_time(self, tmp_path: Path) -> None:
        feed, clock = feed_for(tmp_path, snapshot(1), fail_on=frozenset({1}))
        feed.poll_once()
        clock.advance_ms(30_000)
        feed.poll_once()
        coverage = feed.coverage()
        assert coverage["source"] == "digitraffic"
        assert coverage["polls"] == 2
        assert coverage["failed_polls"] == 1
        assert coverage["outages"] == 1
        assert coverage["outage_ms"] >= 0
        assert coverage["connected"] is False

    def test_a_healthy_feed_is_neither_down_nor_degraded(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1))
        feed.poll_once()
        coverage = feed.coverage()
        assert coverage["down"] is False
        assert coverage["degraded"] is False
        assert coverage["distinct_vessels"] > 0

    def test_the_receipt_is_written_where_the_pipeline_writes(self, tmp_path: Path) -> None:
        feed, _ = feed_for(tmp_path, snapshot(1))
        feed.run(polls=1)
        path = feed.write_receipt()
        assert path.is_file()
        assert json.loads(path.read_text(encoding="utf-8"))["batches"] == 1


class TestPollResult:
    """The record of one poll."""

    def test_a_result_with_no_failure_is_ok(self) -> None:
        assert PollResult(index=0, at_ms=NOW_MS, deliveries=3, outcome=None).ok is True

    def test_a_result_with_a_failure_is_not(self) -> None:
        result = PollResult(index=0, at_ms=NOW_MS, deliveries=0, outcome=None, failure="boom")
        assert result.ok is False
        assert result.to_row()["failure"] == "boom"


class TestFixtures:
    """The captured snapshots say what they are."""

    def test_both_snapshots_are_labelled_with_their_provenance_and_licence(self) -> None:
        for index in (1, 2):
            document = snapshot(index)
            notice = document["_notice"]
            assert "CAPTURED REPLAY" in notice
            assert "CC BY 4.0" in notice
            assert "digitraffic" in notice.lower()

    def test_the_two_snapshots_differ(self) -> None:
        # The whole point of a pair is that something moved between them.
        assert snapshot(1)["features"] != snapshot(2)["features"]
