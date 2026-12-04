"""The one test that really calls Fintraffic (feature D2).

Everything else about the live path is proved against captured snapshots, which is how it should
be: a test suite that needs a public service to be up is a test suite that goes red for reasons
that are nobody's fault. But a recorded fixture cannot tell you that the endpoint still exists,
still answers the shape the adapter expects, or still carries the field the whole design rests on.
That is what this file checks, and it is marked ``integration`` so ``make test`` never depends on
somebody else's uptime.

It is read-only, it sends no credential, and it identifies the software and nobody's identity.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.common.timeutil import MS_PER_DAY, SystemClock
from tideline.ingest.adapters import build_extractors
from tideline.ingest.adapters.digitraffic import DigitrafficAdapter
from tideline.ingest.live import LiveFeed, fetch_snapshot
from tideline.streaming.pipeline import LivePipeline

pytestmark = [pytest.mark.integration, pytest.mark.slow]


@pytest.fixture(scope="module")
def document() -> dict:
    """One live snapshot, fetched once for the whole module.

    Skips rather than fails when the service cannot be reached: a network that is down is not a
    defect in this repository, and a red suite that means "the train had no signal" trains people
    to ignore red suites.
    """
    from tideline.common.errors import AdapterError

    try:
        return dict(fetch_snapshot())
    except AdapterError as exc:  # pragma: no cover - depends on the network
        pytest.skip(f"Digitraffic is not reachable: {exc}")


class TestTheEndpointStillAnswersWhatWeAssume:
    """The assumptions the adapter is built on, checked against the real service."""

    def test_it_returns_a_feature_collection_with_vessels_in_it(self, document: dict) -> None:
        assert document["type"] == "FeatureCollection"
        assert len(document["features"]) > 100, "the Finnish AIS picture is never nearly empty"

    def test_every_feature_carries_the_external_timestamp_event_time_depends_on(
        self, document: dict
    ) -> None:
        # `properties.timestamp` is the AIS second-of-minute field and is useless as an event
        # time. If `timestampExternal` ever disappears, the right behaviour is a loud failure
        # here rather than a pipeline quietly stamping arrival time as event time.
        missing = [
            item
            for item in document["features"]
            if item.get("properties", {}).get("timestampExternal") is None
        ]
        assert missing == []

    def test_the_timestamps_are_plausibly_recent(self, document: dict) -> None:
        newest = max(int(item["properties"]["timestampExternal"]) for item in document["features"])
        now_ms = SystemClock().now_ms()
        # Milliseconds, not seconds, and from this week rather than from 1970.
        assert 0 <= now_ms - newest < MS_PER_DAY

    def test_the_adapter_maps_every_feature_without_repairing_anything(
        self, document: dict
    ) -> None:
        adapter = DigitrafficAdapter()
        failures = []
        for feature in adapter.features(document):
            try:
                adapter.extract(feature)
            except (KeyError, TypeError, ValueError) as exc:
                failures.append((feature.get("mmsi"), str(exc)))
        # A few malformed reports are normal and the boundary quarantines them; a feed where most
        # rows fail to map means the shape has changed.
        assert len(failures) < len(document["features"]) * 0.05, failures[:5]


class TestOneRealPoll:
    """The whole path, once, against the live feed."""

    def test_a_poll_accounts_for_every_delivery_and_verifies(self, tmp_path: Path) -> None:
        clock = SystemClock()
        pipeline = LivePipeline(
            root=tmp_path, extractors=build_extractors(clock=clock), clock=clock
        )
        feed = LiveFeed(pipeline, clock=clock, keep_results=True)
        receipt = feed.run(polls=1)
        assert receipt.offered > 100
        assert sum(receipt.dispositions.values()) == receipt.offered
        assert receipt.unaccounted == 0
        assert pipeline.hulls > 0
        # The run verified Bronze against its own receipts and the correction chain; the receipt
        # coming back at all is that proof.
        assert receipt.batches == 1
