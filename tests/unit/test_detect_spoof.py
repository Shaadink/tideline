"""Module 7: the spoof-jump detector (feature M3).

Two claims are tested separately, because conflating them would be a lie about the vessel: an
impossible step is behaviour, a frozen position is a broken feed.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.rules import default_rules
from tideline.detect.spoof import SpoofDetector, implied_knots

pytestmark = pytest.mark.unit

RULES = default_rules()
NORTH_SEA = {"lat": 56.5, "lon": 3.0}


def jump(*, minutes: float, lat_delta: float, **overrides: object) -> list:
    """Two positions a given distance and interval apart."""
    return track_points(
        [
            {"minutes": 0, "lat": 56.5, "lon": 3.0, **overrides},
            {"minutes": minutes, "lat": 56.5 + lat_delta, "lon": 3.0, **overrides},
        ]
    )


class TestImpossibleSteps:
    """A hull cannot have been in both of those places."""

    def test_a_tanker_doing_eighty_knots_is_reported(self) -> None:
        # One degree of latitude is 111 km; covered in an hour that is 60 knots, well past the
        # 35-knot limit a tanker is held to.
        findings = SpoofDetector().detect(
            jump(minutes=60, lat_delta=1.0), vessel_key="imo:9123453", ship_type=80
        )
        assert len(findings) == 1
        assert findings[0].code is DetectionCode.SPOOF_JUMP
        speed = findings[0].factor("implied_speed")
        assert speed is not None
        assert speed.observed == pytest.approx(60, abs=1.0)
        assert speed.threshold == RULES.spoof.tanker_cargo_max_knots

    def test_the_same_step_is_allowed_for_a_hull_that_can_do_it(self) -> None:
        # 60 knots is impossible for a tanker and merely fast for a patrol craft, whose limit is
        # 50 knots... so this still trips. Use a speed between the two limits instead.
        findings = SpoofDetector().detect(jump(minutes=60, lat_delta=0.75), ship_type=80)
        assert findings, "45 knots is impossible for a tanker"
        assert SpoofDetector().detect(jump(minutes=60, lat_delta=0.75), ship_type=30) == (), (
            "45 knots is within the limit for a hull that is not a tanker or a cargo ship"
        )

    def test_an_unknown_ship_type_gets_the_looser_limit(self) -> None:
        # Asserting the strict limit against missing data would manufacture findings.
        assert SpoofDetector().detect(jump(minutes=60, lat_delta=0.75), ship_type=None) == ()

    def test_a_short_interval_is_never_judged(self) -> None:
        # Under a minute, a small position error implies a huge speed.
        assert SpoofDetector().detect(jump(minutes=0.5, lat_delta=0.5), ship_type=80) == ()

    def test_an_enormous_step_is_reported_even_at_a_plausible_speed(self) -> None:
        # 500 km in a day is 11 knots: plausible, and still a teleport between two reports.
        findings = SpoofDetector().detect(jump(minutes=1440, lat_delta=4.5), ship_type=80)
        assert len(findings) == 1
        distance = findings[0].factor("distance")
        assert distance is not None
        assert distance.observed > RULES.spoof.max_step_km

    def test_an_ordinary_passage_produces_nothing(self) -> None:
        assert SpoofDetector().detect(jump(minutes=60, lat_delta=0.18), ship_type=80) == ()

    def test_severity_rises_with_the_multiple_of_the_limit(self) -> None:
        modest = SpoofDetector().detect(jump(minutes=60, lat_delta=0.7), ship_type=80)[0]
        extreme = SpoofDetector().detect(jump(minutes=60, lat_delta=2.0), ship_type=80)[0]
        assert modest.severity is Severity.MEDIUM
        assert extreme.severity is Severity.HIGH

    def test_both_positions_are_carried_as_evidence(self) -> None:
        track = jump(minutes=60, lat_delta=1.0)
        finding = SpoofDetector().detect(track, ship_type=80)[0]
        assert finding.evidence_event_ids == (track[0].event_id, track[1].event_id)
        assert finding.context["from"] == [track[0].lat, track[0].lon]
        assert finding.context["to"] == [track[1].lat, track[1].lon]


class TestFrozenPositions:
    """A stuck receiver is a data-quality problem, never evidence against a vessel."""

    def test_a_repeated_position_is_reported_as_data_quality(self) -> None:
        track = track_points([{"minutes": index * 10, **NORTH_SEA} for index in range(6)])
        findings = SpoofDetector().detect(track, vessel_key="imo:9123453")
        assert len(findings) == 1
        assert findings[0].code is DetectionCode.DATA_QUALITY
        assert findings[0].code.is_behaviour is False
        assert findings[0].severity is Severity.INFO

    def test_a_short_repeat_is_not_reported(self) -> None:
        track = track_points([{"minutes": index * 10, **NORTH_SEA} for index in range(3)])
        assert SpoofDetector().detect(track) == ()

    def test_a_moving_vessel_is_not_frozen(self) -> None:
        track = track_points(
            [{"minutes": index * 10, "lat": 56.5 + index * 0.01, "lon": 3.0} for index in range(8)]
        )
        assert SpoofDetector().detect(track) == ()

    def test_the_run_length_is_explained(self) -> None:
        track = track_points([{"minutes": index * 10, **NORTH_SEA} for index in range(7)])
        factor = SpoofDetector().detect(track)[0].factor("frozen_position_reports")
        assert factor is not None
        assert factor.observed == 7
        assert factor.threshold == RULES.spoof.frozen_position_repeats


class TestHelpers:
    """The arithmetic the rule rests on."""

    def test_implied_speed_matches_the_distance_and_the_clock(self) -> None:
        track = jump(minutes=60, lat_delta=1.0)
        assert implied_knots(track[0], track[1]) == pytest.approx(60, abs=1.0)

    def test_two_reports_at_the_same_instant_imply_nothing(self) -> None:
        track = track_points([{"minutes": 0, **NORTH_SEA}, {"minutes": 0, "lat": 57.0, "lon": 3.0}])
        assert implied_knots(track[0], track[1]) is None

    def test_the_detector_is_order_independent(self) -> None:
        track = jump(minutes=60, lat_delta=1.0)
        forwards = SpoofDetector().detect(track, ship_type=80)
        backwards = SpoofDetector().detect(list(reversed(track)), ship_type=80)
        assert [finding.alert_id for finding in forwards] == [
            finding.alert_id for finding in backwards
        ]
