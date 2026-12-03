"""Module 7: port calls (feature M3).

Port calls are the backbone every other finding is read against, so the walk that produces them
is tested harder than its output: a berth shift must not become three calls, a passage must not
become one, and a hull still alongside when the evidence ends must be reported as still there
rather than as having left at an invented time.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.port_calls import PortCallDetector, visits
from tideline.detect.rules import default_rules

pytestmark = pytest.mark.unit

RULES = default_rules()
ROTTERDAM = {"lat": 51.92, "lon": 4.48}
ANTWERP = {"lat": 51.26, "lon": 4.33}
NORTH_SEA = {"lat": 54.0, "lon": 3.0}


def at(place: dict[str, float], minutes: float, **overrides: object) -> dict[str, object]:
    """One position at a place."""
    return {"minutes": minutes, **place, **overrides}


class TestVisits:
    """The walk itself."""

    def test_a_stay_becomes_one_visit(self) -> None:
        track = track_points(
            [
                at(NORTH_SEA, 0, sog=12.0),
                at(ROTTERDAM, 60, sog=0.5),
                at(ROTTERDAM, 180, sog=0.2),
                at(NORTH_SEA, 300, sog=11.0),
            ]
        )
        found = visits(track)
        assert len(found) == 1
        visit = found[0]
        assert visit.locode == "NLRTM"
        assert visit.positions == 2
        # Seen alongside from minute 60 to minute 180. The hull left at some moment before it
        # was next seen at sea; the visit reports what was observed, not what was inferred.
        assert visit.dwell_ms == 120 * 60_000
        assert visit.departed_ts_ms == track[-1].event_ts_ms
        assert visit.is_open is False

    def test_a_hull_still_alongside_has_no_departure(self) -> None:
        track = track_points([at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 120, sog=0.3)])
        visit = visits(track)[0]
        assert visit.is_open
        assert visit.dwell_ms is None

    def test_a_berth_shift_is_one_call(self) -> None:
        # Out of the polygon and back inside the grace period: the hull moved berth, it did not
        # make a second call.
        track = track_points(
            [
                at(ROTTERDAM, 0, sog=0.4),
                at(NORTH_SEA, 30, sog=6.0),
                at(ROTTERDAM, 60, sog=0.4),
                at(ROTTERDAM, 200, sog=0.3),
            ]
        )
        found = visits(track)
        assert len(found) == 1
        assert found[0].reentries == 1
        assert found[0].positions == 3

    def test_a_return_after_the_grace_period_is_a_second_call(self) -> None:
        late = RULES.port_call.reentry_grace_minutes + 60
        track = track_points(
            [
                at(ROTTERDAM, 0, sog=0.4),
                at(NORTH_SEA, 30, sog=9.0),
                at(ROTTERDAM, 30 + late, sog=0.4),
                at(ROTTERDAM, 90 + late, sog=0.4),
            ]
        )
        assert len(visits(track)) == 2

    def test_two_different_ports_are_two_visits(self) -> None:
        track = track_points(
            [
                at(ROTTERDAM, 0, sog=0.4),
                at(ROTTERDAM, 120, sog=0.4),
                at(NORTH_SEA, 300, sog=12.0),
                at(ANTWERP, 480, sog=0.5),
                at(ANTWERP, 600, sog=0.5),
            ]
        )
        found = visits(track)
        assert [visit.locode for visit in found] == ["NLRTM", "BEANR"]

    def test_a_passage_through_open_water_produces_nothing(self) -> None:
        track = track_points([at(NORTH_SEA, index * 60, sog=12.0) for index in range(5)])
        assert visits(track) == ()


class TestFindings:
    """What reaches the alert inbox."""

    def test_a_call_is_reported(self) -> None:
        track = track_points(
            [at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 180, sog=0.3), at(NORTH_SEA, 300, sog=11.0)]
        )
        findings = PortCallDetector().detect(track, vessel_key="imo:9123453", mmsi=219000001)
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.PORT_CALL
        # A port call is context, not an accusation.
        assert finding.severity is Severity.INFO
        assert finding.context["locode"] == "NLRTM"
        assert finding.duration_ms == 180 * 60_000
        assert finding.context["departure_observed_ts_ms"] == track[-1].event_ts_ms

    def test_a_brief_touch_is_not_a_call(self) -> None:
        track = track_points(
            [at(ROTTERDAM, 0, sog=8.0), at(ROTTERDAM, 10, sog=8.0), at(NORTH_SEA, 20, sog=12.0)]
        )
        assert PortCallDetector().detect(track) == ()

    def test_an_open_call_says_so(self) -> None:
        track = track_points([at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 240, sog=0.3)])
        finding = PortCallDetector().detect(track)[0]
        assert finding.is_open_ended
        assert finding.context["open_ended"] is True
        dwell = finding.factor("dwell")
        assert dwell is not None
        assert dwell.observed is None
        assert "still alongside" in dwell.detail

    def test_the_port_is_named_for_a_human(self) -> None:
        track = track_points(
            [at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 180, sog=0.3), at(NORTH_SEA, 300, sog=11.0)]
        )
        factor = PortCallDetector().detect(track)[0].factor("port")
        assert factor is not None
        assert factor.observed == "NLRTM"
        assert "Rotterdam" in factor.detail

    def test_the_identity_is_the_arrival(self) -> None:
        # Extending the stay must not mint a second alert for the same call.
        short = track_points([at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 180, sog=0.3)])
        longer = track_points(
            [at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 180, sog=0.3), at(ROTTERDAM, 600, sog=0.3)]
        )
        first = PortCallDetector().detect(short, vessel_key="imo:9123453")[0]
        second = PortCallDetector().detect(longer, vessel_key="imo:9123453")[0]
        assert first.alert_id == second.alert_id

    def test_the_dwell_is_reported_in_hours(self) -> None:
        track = track_points(
            [at(ROTTERDAM, 0, sog=0.4), at(ROTTERDAM, 120, sog=0.3), at(NORTH_SEA, 240, sog=11.0)]
        )
        factor = PortCallDetector().detect(track)[0].factor("dwell")
        assert factor is not None
        assert factor.observed == pytest.approx(120 * 60_000 / MS_PER_HOUR)
