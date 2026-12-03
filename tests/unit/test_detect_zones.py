"""Module 7: zone rules (feature M3).

Where a vessel is, as a finding in its own right. The subtle requirement is that overlapping
zones each produce their own finding: a compliance team that subscribes to the Singapore Strait
must not have its answer hidden inside one filed against the South China Sea.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.rules import default_rules
from tideline.detect.zones import ZoneDetector, zone_visits

pytestmark = pytest.mark.unit

RULES = default_rules()
# Danish Straits, which also sits inside the Baltic Proper.
STRAIT = {"lat": 55.6761, "lon": 12.5683}
# Mid Atlantic: no zone at all in the bundled dataset.
NOWHERE = {"lat": 30.0, "lon": -40.0}


class TestZoneVisits:
    """The walk."""

    def test_a_passage_through_overlapping_zones_is_one_visit_each(self) -> None:
        track = track_points([{"minutes": index * 30, **STRAIT} for index in range(4)])
        found = zone_visits(track)
        assert {visit.zone_id for visit in found} == {"danish-straits", "baltic-proper"}
        for visit in found:
            assert visit.positions == 4
            assert visit.left_ts_ms is None, "the track never leaves"

    def test_leaving_and_returning_is_two_visits(self) -> None:
        track = track_points(
            [
                {"minutes": 0, **STRAIT},
                {"minutes": 60, **STRAIT},
                {"minutes": 120, **NOWHERE},
                {"minutes": 180, **STRAIT},
                {"minutes": 240, **STRAIT},
            ]
        )
        straits = [visit for visit in zone_visits(track) if visit.zone_id == "danish-straits"]
        assert len(straits) == 2
        assert straits[0].left_ts_ms is not None

    def test_water_in_no_zone_produces_nothing(self) -> None:
        track = track_points([{"minutes": index * 30, **NOWHERE} for index in range(4)])
        assert zone_visits(track) == ()


class TestFindings:
    """What is reported."""

    def test_a_corridor_presence_is_reported(self) -> None:
        track = track_points([{"minutes": index * 30, **STRAIT} for index in range(4)])
        findings = ZoneDetector().detect(track, vessel_key="imo:9123453", mmsi=219000001)
        codes = {finding.code for finding in findings}
        assert codes == {DetectionCode.ZONE_ENTRY}
        by_zone = {finding.context["zone_id"]: finding for finding in findings}
        assert by_zone["danish-straits"].severity is Severity.MEDIUM

    def test_overlapping_zones_get_separate_identities(self) -> None:
        track = track_points([{"minutes": index * 30, **STRAIT} for index in range(4)])
        findings = ZoneDetector().detect(track, vessel_key="imo:9123453")
        assert len({finding.alert_id for finding in findings}) == len(findings)

    def test_a_brief_crossing_is_not_reported(self) -> None:
        track = track_points(
            [
                {"minutes": 0, **STRAIT},
                {"minutes": 5, **STRAIT},
                {"minutes": 30, **NOWHERE},
            ]
        )
        assert ZoneDetector().detect(track) == ()

    def test_a_wide_sea_area_is_only_informational(self) -> None:
        # The North Sea is where ships are; saying so is context, not a finding to action.
        track = track_points(
            [{"minutes": index * 60, "lat": 56.5, "lon": 3.0} for index in range(4)]
        )
        findings = ZoneDetector().detect(track)
        assert findings
        assert all(finding.severity is Severity.INFO for finding in findings)

    def test_the_zone_s_own_dark_gap_threshold_is_carried(self) -> None:
        # An investigator reading the finding should not have to look up why this water is
        # watched more closely than the next.
        track = track_points([{"minutes": index * 30, **STRAIT} for index in range(4)])
        findings = ZoneDetector().detect(track)
        by_zone = {finding.context["zone_id"]: finding for finding in findings}
        assert by_zone["danish-straits"].context["dark_gap_hours"] == 2.0

    def test_an_open_presence_says_so(self) -> None:
        track = track_points([{"minutes": index * 30, **STRAIT} for index in range(4)])
        findings = ZoneDetector().detect(track)
        assert all(finding.is_open_ended for finding in findings)
        assert all(finding.context["open_ended"] is True for finding in findings)
