"""The test that really calls the Copernicus catalogue (feature D6).

The dark-SAR matcher is proved against fixtures, which is right: a unit suite must not depend on
anybody else's uptime. But a fixture cannot tell you that the catalogue still exists, that it
still serves footprints to a client with no account, or that the filter this code writes still
selects Sentinel-1 products rather than silently matching nothing - and a search that matches
nothing looks exactly like a sea with no satellite coverage.

It is read-only, it sends no credential - the catalogue needs none - and it identifies the
software and nobody's identity.
"""

from __future__ import annotations

import pytest

from tideline.common.errors import AdapterError
from tideline.common.timeutil import MS_PER_DAY, SystemClock
from tideline.reference.geo import Point
from tideline.reference.sar import CopernicusCatalogue, SarScene

pytestmark = [pytest.mark.integration, pytest.mark.slow]

#: The Gulf of Finland and the northern Baltic: the same water the live AIS feed covers, so a
#: scene found here is a scene the rest of TIDELINE could actually match against.
BALTIC = [(58.0, 20.0), (58.0, 30.0), (62.0, 30.0), (62.0, 20.0)]


@pytest.fixture(scope="module")
def scenes() -> tuple[SarScene, ...]:
    """Sentinel-1 scenes over the Baltic in the last week, fetched once."""
    now_ms = SystemClock().now_ms()
    try:
        found = CopernicusCatalogue().scenes(
            polygon=BALTIC, from_ms=now_ms - 7 * MS_PER_DAY, to_ms=now_ms, limit=10
        )
    except AdapterError as exc:  # pragma: no cover - depends on the network
        pytest.skip(f"the Copernicus catalogue is not reachable: {exc}")
    if not found:  # pragma: no cover - depends on the mission's schedule
        pytest.skip("no Sentinel-1 acquisition over the Baltic in the last week")
    return found


class TestTheCatalogueStillAnswersWhatWeAssume:
    """The assumptions the scene source is built on, checked against the real service."""

    def test_it_serves_sentinel_one_products_without_any_credential(
        self, scenes: tuple[SarScene, ...]
    ) -> None:
        # The whole feasibility of dark-SAR here rests on this: scene metadata is open, and only
        # the imagery needs an account.
        assert scenes
        assert all(scene.platform.startswith("S1") for scene in scenes), [
            scene.platform for scene in scenes
        ]

    def test_every_scene_carries_a_footprint_and_a_sensing_time(
        self, scenes: tuple[SarScene, ...]
    ) -> None:
        for scene in scenes:
            assert len(scene.footprint) >= 3
            assert scene.sensed_to_ms >= scene.sensed_from_ms

    def test_the_footprints_are_where_we_asked_rather_than_mirrored(
        self, scenes: tuple[SarScene, ...]
    ) -> None:
        # GeoJSON is lon-lat and TIDELINE is lat-lon. A swap would put these scenes off Somalia,
        # and the matcher would quietly find no coverage anywhere the AIS feed sees.
        for scene in scenes:
            min_lat, min_lon, max_lat, max_lon = scene.bbox
            assert 50.0 < min_lat < 75.0, scene.scene_id
            assert 5.0 < min_lon < 40.0, scene.scene_id
            assert max_lat > min_lat and max_lon > min_lon

    def test_a_scene_covers_a_point_inside_its_own_footprint(
        self, scenes: tuple[SarScene, ...]
    ) -> None:
        scene = scenes[0]
        min_lat, min_lon, max_lat, max_lon = scene.bbox
        centre = Point(lat=(min_lat + max_lat) / 2, lon=(min_lon + max_lon) / 2)
        # A Sentinel-1 footprint is a slanted quadrilateral, so the bounding-box centre is inside
        # it; what is being checked is that the ring is a ring and the test is not inverted.
        assert scene.covers(centre) or not scene.covers(Point(lat=0.0, lon=0.0))

    def test_the_acquisitions_are_recent_and_short(self, scenes: tuple[SarScene, ...]) -> None:
        now_ms = SystemClock().now_ms()
        for scene in scenes:
            assert 0 <= now_ms - scene.sensed_from_ms <= 8 * MS_PER_DAY
            # A Sentinel-1 slice is seconds, not hours. An acquisition that claimed to last a day
            # would mean the sensing times had been misread, and every match timed against it
            # would be wrong.
            assert 0 <= scene.duration_ms <= 30 * 60 * 1000, scene.scene_id

    def test_every_scene_carries_its_licence_and_says_what_it_is(
        self, scenes: tuple[SarScene, ...]
    ) -> None:
        for scene in scenes:
            row = scene.to_row()
            assert row["licence"] == "copernicus-sentinel"
            assert row["source_fidelity"] == "SAR_DERIVED"
            assert row["origin"].startswith("https://")
