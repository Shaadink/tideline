"""Module 7: the draught-shift detector (feature M3).

The interesting case is a cargo change that happened nowhere near a terminal. The dangerous case
is AIS draught being wrong, which it often is - so the tests pin that an impossible change is
reported as a data-quality problem and never as evidence of a transfer.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.draught import DraughtDetector
from tideline.detect.rules import default_rules

pytestmark = pytest.mark.unit

RULES = default_rules()
# Mid Gulf of Oman: the nearest port in the bundled dataset is far away.
OFFSHORE = {"lat": 24.0, "lon": 59.5}
# Inside Rotterdam's radius.
IN_PORT = {"lat": 51.92, "lon": 4.48}


def change(
    *, before: float, after: float, hours: float = 3.0, where: dict[str, float] | None = None
) -> list:
    """Two positions reporting different draughts."""
    place = OFFSHORE if where is None else where
    return track_points(
        [
            {"minutes": 0, **place, "draught": before},
            {"minutes": hours * 60, **place, "draught": after},
        ]
    )


class TestOffshoreChanges:
    """Cargo that moved away from a terminal."""

    def test_a_discharge_at_sea_is_reported(self) -> None:
        findings = DraughtDetector().detect(
            change(before=12.5, after=8.0), vessel_key="imo:9123453", mmsi=219000001
        )
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.DRAUGHT_SHIFT
        assert finding.context["direction"] == "discharged"
        assert finding.severity is Severity.HIGH

    def test_loading_at_sea_is_reported_too(self) -> None:
        finding = DraughtDetector().detect(change(before=8.0, after=10.0))[0]
        assert finding.context["direction"] == "loaded"
        assert finding.severity is Severity.MEDIUM

    def test_a_small_change_is_trim_not_cargo(self) -> None:
        assert DraughtDetector().detect(change(before=12.5, after=11.6)) == ()

    def test_a_change_inside_the_minimum_interval_is_ignored(self) -> None:
        # Two draught reports minutes apart are a correction to the entry, not a transfer.
        assert DraughtDetector().detect(change(before=12.5, after=8.0, hours=0.5)) == ()

    def test_a_change_at_a_port_is_ordinary_cargo_work(self) -> None:
        assert DraughtDetector().detect(change(before=12.5, after=8.0, where=IN_PORT)) == ()

    def test_the_distance_to_the_nearest_port_is_explained(self) -> None:
        finding = DraughtDetector().detect(change(before=12.5, after=8.0))[0]
        factor = finding.factor("distance_to_port")
        assert factor is not None
        assert factor.observed > RULES.draught.port_distance_km
        assert finding.context["nearest_port"]

    def test_positions_without_a_draught_are_skipped(self) -> None:
        track = track_points(
            [
                {"minutes": 0, **OFFSHORE, "draught": 12.5},
                {"minutes": 60, **OFFSHORE},
                {"minutes": 180, **OFFSHORE, "draught": 8.0},
            ]
        )
        findings = DraughtDetector().detect(track)
        assert len(findings) == 1
        assert findings[0].duration_ms == 180 * 60_000


class TestDataQuality:
    """A typed-in number that cannot be true."""

    def test_an_impossible_change_is_a_data_quality_finding(self) -> None:
        findings = DraughtDetector().detect(change(before=2.0, after=20.0))
        assert len(findings) == 1
        assert findings[0].code is DetectionCode.DATA_QUALITY
        assert findings[0].severity is Severity.INFO

    def test_it_is_reported_even_at_a_port(self) -> None:
        # The port exclusion is about cargo work being normal; a 15-metre change is not cargo
        # work anywhere, and silently dropping it would hide a broken feed.
        findings = DraughtDetector().detect(change(before=2.0, after=18.0, where=IN_PORT))
        assert len(findings) == 1
        assert findings[0].code is DetectionCode.DATA_QUALITY

    def test_it_is_never_counted_as_behaviour(self) -> None:
        finding = DraughtDetector().detect(change(before=2.0, after=20.0))[0]
        assert finding.code.is_behaviour is False
