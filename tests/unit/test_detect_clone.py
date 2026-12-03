"""Module 7: identity cloning (feature M3).

Both sides of the test matter. Two reports far apart at the same moment cannot be one hull; two
reports whose implied speed is absurd cannot be either. And an ordinary track - a vessel steaming
normally, reporting every few minutes - must produce nothing at all, because this detector runs
over every hull in the feed.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.clone import CloneDetector, contradictions
from tideline.detect.rules import default_rules

pytestmark = pytest.mark.unit

RULES = default_rules()
NORTH_SEA = {"lat": 56.5, "lon": 3.0}


def interleaved(*, separation_deg: float, minutes_apart: float, pairs: int = 1) -> list:
    """A track that alternates between two places, as a cloned MMSI does."""
    specs = []
    for index in range(pairs):
        base = index * minutes_apart * 4
        specs.append({"minutes": base, **NORTH_SEA})
        specs.append(
            {
                "minutes": base + minutes_apart,
                "lat": NORTH_SEA["lat"] + separation_deg,
                "lon": NORTH_SEA["lon"],
            }
        )
    return track_points(specs)


class TestContradictions:
    """Pairs that cannot both be true."""

    def test_two_places_at_once_is_a_contradiction(self) -> None:
        # One degree of latitude is 111 km, well past the 50 km separation limit.
        found = contradictions(interleaved(separation_deg=1.0, minutes_apart=2))
        assert len(found) == 1
        assert found[0].reason == "separation"
        assert found[0].separation_km > RULES.clone.max_separation_km

    def test_a_close_pair_at_an_impossible_speed_is_a_contradiction(self) -> None:
        # 0.2 degrees is 22 km: inside the separation limit, but not in two minutes.
        found = contradictions(interleaved(separation_deg=0.2, minutes_apart=2))
        assert len(found) == 1
        assert found[0].reason == "implied_speed"
        assert found[0].implied_knots is not None
        assert found[0].implied_knots > RULES.clone.impossible_speed_knots

    def test_an_ordinary_track_contradicts_nothing(self) -> None:
        track = track_points(
            [{"minutes": index * 5, "lat": 56.5 + index * 0.01, "lon": 3.0} for index in range(12)]
        )
        assert contradictions(track) == ()

    def test_reports_further_apart_than_the_window_are_not_compared(self) -> None:
        # Two positions an hour apart are a voyage, not a contradiction, however far apart they
        # are - that is the spoof detector's question, asked against the hull's own speed limit.
        apart = RULES.clone.simultaneous_window_minutes + 30
        assert contradictions(interleaved(separation_deg=1.0, minutes_apart=apart)) == ()


class TestDetection:
    """What reaches the inbox."""

    def test_a_cloned_mmsi_is_reported(self) -> None:
        findings = CloneDetector().detect(
            interleaved(separation_deg=1.0, minutes_apart=2),
            vessel_key="mmsi:219000001",
            mmsi=219000001,
        )
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.IDENTITY_CLONE
        assert finding.mmsi == 219000001
        assert finding.severity is Severity.MEDIUM

    def test_a_continent_apart_is_graded_high(self) -> None:
        findings = CloneDetector().detect(interleaved(separation_deg=6.0, minutes_apart=2))
        assert findings[0].severity is Severity.HIGH

    def test_repeated_contradictions_are_one_episode(self) -> None:
        # A clone that transmits all day produces one finding, not three hundred.
        findings = CloneDetector().detect(interleaved(separation_deg=1.0, minutes_apart=2, pairs=6))
        assert len(findings) == 1
        factor = findings[0].factor("contradictory_pairs")
        assert factor is not None
        assert factor.observed >= 6

    def test_the_finding_names_both_positions(self) -> None:
        finding = CloneDetector().detect(interleaved(separation_deg=1.0, minutes_apart=2))[0]
        positions = finding.context["positions"]
        assert len(positions) == 2
        assert positions[0] != positions[1]

    def test_an_ordinary_track_produces_nothing(self) -> None:
        track = track_points(
            [{"minutes": index * 5, "lat": 56.5 + index * 0.01, "lon": 3.0} for index in range(12)]
        )
        assert CloneDetector().detect(track) == ()

    def test_the_detector_does_not_decide_which_track_is_the_impostor(self) -> None:
        # Asserting that from geometry alone would put a real operator's ship on a sanctions
        # list; the finding states the contradiction and stops there.
        finding = CloneDetector().detect(interleaved(separation_deg=1.0, minutes_apart=2))[0]
        assert "impostor" not in finding.explain().lower()
        assert finding.counterpart_vessel_key is None
