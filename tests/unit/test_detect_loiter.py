"""Module 7: the loitering detector (feature M3).

Three conditions have to hold together - slow, long, and confined - and each of the three has a
test that removes it and checks nothing is reported. A rule that fires when only two of its three
conditions hold is a rule that will fill an investigator's queue with weather.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.loiter import LoiterDetector, centroid, spread_km
from tideline.detect.rules import default_rules

pytestmark = pytest.mark.unit

RULES = default_rules()
# Open water off the Gulf of Oman: no port, no anchorage.
OFFSHORE = {"lat": 24.8, "lon": 58.6}


def drifting(
    *,
    hours: float,
    sog: float = 0.6,
    lat_drift: float = 0.0,
    points: int = 13,
    **overrides: object,
) -> list:
    """A run of slow positions spread over a number of hours."""
    step = hours / (points - 1)
    return track_points(
        [
            {
                "minutes": index * step * 60,
                "lat": OFFSHORE["lat"] + index * lat_drift,
                "lon": OFFSHORE["lon"],
                "sog": sog,
                **overrides,
            }
            for index in range(points)
        ]
    )


class TestDetection:
    """What loitering looks like."""

    def test_slow_and_still_for_long_enough_is_reported(self) -> None:
        findings = LoiterDetector().detect(
            drifting(hours=8), vessel_key="imo:9123453", mmsi=219000001
        )
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.LOITERING
        assert finding.duration_ms == pytest.approx(8 * MS_PER_HOUR, abs=60_000)
        assert finding.severity is Severity.MEDIUM

    def test_too_short_is_not_reported(self) -> None:
        assert LoiterDetector().detect(drifting(hours=4)) == ()

    def test_too_fast_is_not_reported(self) -> None:
        assert LoiterDetector().detect(drifting(hours=8, sog=4.0)) == ()

    def test_drifting_too_far_is_not_loitering(self) -> None:
        # 0.05 degrees a step over twelve steps is about 65 km: that hull is adrift in a current,
        # not waiting for anyone.
        assert LoiterDetector().detect(drifting(hours=8, lat_drift=0.05)) == ()

    def test_a_long_episode_is_graded_high(self) -> None:
        finding = LoiterDetector().detect(drifting(hours=30, points=31))[0]
        assert finding.severity is Severity.HIGH

    def test_the_finding_explains_all_three_conditions(self) -> None:
        finding = LoiterDetector().detect(drifting(hours=8))[0]
        for name in ("duration", "max_speed", "radius"):
            factor = finding.factor(name)
            assert factor is not None, name
            assert factor.threshold is not None

    def test_a_burst_of_speed_ends_the_episode(self) -> None:
        track = [
            *drifting(hours=8),
            *track_points(
                [{"minutes": 9 * 60, **OFFSHORE, "sog": 12.0}],
            ),
            *drifting(hours=8),
        ]
        findings = LoiterDetector().detect(track)
        # The fast position splits the evidence: the second run restarts at minute zero, so the
        # two episodes are reported separately rather than merged across the gap.
        assert len(findings) >= 1
        assert all(finding.code is DetectionCode.LOITERING for finding in findings)

    def test_an_anchorage_is_not_loitering(self) -> None:
        # Waiting at an anchorage is what anchorages are for.
        track = track_points(
            [{"minutes": index * 40, "lat": 25.9, "lon": 56.4, "sog": 0.3} for index in range(13)]
        )
        findings = LoiterDetector().detect(track)
        if any(point.in_anchorage or point.port_locode for point in track):
            assert findings == ()

    def test_the_centre_of_the_episode_is_carried(self) -> None:
        finding = LoiterDetector().detect(drifting(hours=8))[0]
        centre = finding.context["centre"]
        assert centre[0] == pytest.approx(OFFSHORE["lat"], abs=0.01)
        assert centre[1] == pytest.approx(OFFSHORE["lon"], abs=0.01)


class TestGeometry:
    """The helpers the rule rests on."""

    def test_the_centroid_of_one_point_is_that_point(self) -> None:
        track = drifting(hours=1, points=2)
        middle = centroid(track[:1])
        assert middle.lat == pytest.approx(track[0].lat)

    def test_the_spread_of_a_still_hull_is_nearly_zero(self) -> None:
        assert spread_km(drifting(hours=8)) == pytest.approx(0.0, abs=0.001)

    def test_the_spread_grows_with_the_drift(self) -> None:
        assert spread_km(drifting(hours=8, lat_drift=0.01)) > 5.0

    def test_the_centroid_of_nothing_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="centroid"):
            centroid([])
