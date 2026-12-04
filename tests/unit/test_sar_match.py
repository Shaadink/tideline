"""Module 12: dark-SAR, the detector whose evidence is an absence (features M3-SAR and D6).

Three things are being tested, and the order matters.

The **scene** comes first, because a dark-SAR finding is a claim that a satellite looked at a
patch of sea and saw a ship that was not on AIS. If the footprint is wrong, if the sensing time
is wrong, or if a generated scene can pass itself off as a real acquisition, the finding is a
fabrication however good the matching is.

The **matching** comes second: a hull three minutes from its last report is half a mile from
where that report put it, which is most of the 1 km radius, so a matcher that compares a radar
contact against stale positions invents dark vessels out of ordinary reporting intervals.

The **conservation** comes last and applies to everything: every detection is matched, raised, or
excluded with a reason, and a detection that reached no outcome is a ship nobody looked at twice.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.factories import T0_MS, track_points
from tideline.common.errors import AdapterError, ProofFailure
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_MINUTE
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.dark_gap import OutageWindow
from tideline.detect.engine import DetectionEngine, VesselEvidence
from tideline.detect.rules import default_rules
from tideline.detect.sar_match import (
    EXCLUDED_AIS_OUTAGE,
    EXCLUDED_NO_SCENE,
    EXCLUDED_OUTSIDE_SCENE,
    HIGH_SEVERITY_KM,
    SarMatcher,
    SarSweep,
    contact_key,
    position_at,
)
from tideline.reference.geo import Point, destination_point, haversine_km
from tideline.reference.sar import (
    CopernicusCatalogue,
    DetectionFile,
    SarDetection,
    SarScene,
    scene_from_corners,
    scenes_from_odata,
    synthetic_detections,
)

pytestmark = pytest.mark.unit

RULES = default_rules()

#: Open water in the Gulf of Oman, outside any port or anchorage, so nothing else fires here.
CENTRE = Point(lat=24.0, lon=59.5)
HULL = "imo:9123453"
OTHER = "imo:9234563"

#: A scene covering a degree square around the centre, sensed for 25 seconds at T0 + 1 h.
SENSED_FROM_MS = T0_MS + 60 * MS_PER_MINUTE
SENSED_TO_MS = SENSED_FROM_MS + 25_000


def scene(scene_id: str = "S1A_IW_GRDH_TEST") -> SarScene:
    """A scene over the test area."""
    return scene_from_corners(
        scene_id,
        sensed_from_ms=SENSED_FROM_MS,
        sensed_to_ms=SENSED_TO_MS,
        corners=[(23.5, 59.0), (23.5, 60.0), (24.5, 60.0), (24.5, 59.0)],
        origin="test",
    )


def detection(
    *,
    point: Point,
    detection_id: str = "d1",
    scene_id: str = "S1A_IW_GRDH_TEST",
    at_ms: int | None = None,
    length_m: float | None = 240.0,
) -> SarDetection:
    """One radar contact."""
    return SarDetection(
        detection_id=detection_id,
        scene_id=scene_id,
        ts_ms=(SENSED_FROM_MS + SENSED_TO_MS) // 2 if at_ms is None else at_ms,
        lat=point.lat,
        lon=point.lon,
        length_m=length_m,
    )


def steaming_track(
    *, start: Point, bearing_deg: float = 90.0, knots: float = 12.0, samples: int = 9
) -> list:
    """A hull steaming in a straight line, reporting every ten minutes from T0."""
    specs = []
    for index in range(samples):
        minutes = index * 10
        moved = destination_point(start, bearing_deg, knots * 1.852 * (minutes / 60.0))
        specs.append(
            {
                "minutes": minutes,
                "lat": moved.lat,
                "lon": moved.lon,
                "sog": knots,
                "cog": bearing_deg,
            }
        )
    return track_points(specs, mmsi=219000001)


class TestTheSceneIsTheEvidence:
    """A claim of absence is only as good as the proof that somebody looked."""

    def test_a_scene_knows_where_it_looked(self) -> None:
        subject = scene()
        assert subject.covers(CENTRE)
        assert not subject.covers(Point(lat=30.0, lon=59.5))

    def test_a_scene_knows_when_it_looked(self) -> None:
        subject = scene()
        assert subject.observed(SENSED_FROM_MS)
        assert subject.observed(SENSED_TO_MS)
        assert not subject.observed(SENSED_FROM_MS - 1)
        assert subject.sensed_mid_ms == (SENSED_FROM_MS + SENSED_TO_MS) // 2

    def test_a_scene_with_no_footprint_is_not_a_scene(self) -> None:
        with pytest.raises(ValueError, match="three corners"):
            SarScene(
                scene_id="S1",
                sensed_from_ms=SENSED_FROM_MS,
                sensed_to_ms=SENSED_TO_MS,
                footprint=((24.0, 59.0), (24.1, 59.1)),
            )

    def test_a_scene_that_ends_before_it_starts_is_refused(self) -> None:
        with pytest.raises(ValueError, match="ends before it starts"):
            scene_from_corners(
                "S1",
                sensed_from_ms=SENSED_TO_MS,
                sensed_to_ms=SENSED_FROM_MS,
                corners=[(23.5, 59.0), (23.5, 60.0), (24.5, 60.0)],
            )

    def test_a_scene_carries_its_licence_and_its_fidelity(self) -> None:
        row = scene().to_row()
        assert row["source"] == "sentinel1"
        assert row["source_fidelity"] == "SAR_DERIVED"
        assert row["licence"] == "copernicus-sentinel"


class TestReadingTheCopernicusCatalogue:
    """Parsing what the open catalogue actually answers (feature D6)."""

    SAMPLE = {
        "value": [
            {
                "Id": "f1ac1df7-409a-41c7-a626-90cb2be57303",
                "Name": "S1C_IW_GRDH_1SDV_20261201T044031_20261201T044056_010576_01526F_AB1B.SAFE",
                "ContentDate": {
                    "Start": "2026-12-01T04:40:31.880336Z",
                    "End": "2026-12-01T04:40:56.879440Z",
                },
                "GeoFootprint": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [28.248386, 61.707817],
                            [29.012033, 63.185383],
                            [23.771109, 63.649399],
                            [23.2589, 62.160969],
                            [28.248386, 61.707817],
                        ]
                    ],
                },
            }
        ]
    }

    def test_a_footprint_is_read_latitude_first(self) -> None:
        # GeoJSON writes [lon, lat]; every TIDELINE interface writes (lat, lon). Getting this
        # backwards puts a Baltic scene in Somalia.
        parsed = scenes_from_odata(self.SAMPLE)
        assert len(parsed) == 1
        first = parsed[0].footprint[0]
        assert 61.0 < first[0] < 64.0, "latitude"
        assert 23.0 < first[1] < 30.0, "longitude"

    def test_the_sensing_times_survive_the_catalogue_s_microseconds(self) -> None:
        parsed = scenes_from_odata(self.SAMPLE)[0]
        assert parsed.sensed_to_ms > parsed.sensed_from_ms
        assert parsed.duration_ms == pytest.approx(24_999, abs=2)

    def test_the_platform_and_mode_are_read_from_the_product_name(self) -> None:
        parsed = scenes_from_odata(self.SAMPLE)[0]
        assert parsed.platform == "S1C"
        assert parsed.mode == "IW"
        assert parsed.product_type == "GRDH"

    def test_a_wkt_footprint_is_read_too(self) -> None:
        document = {
            "value": [
                {
                    "Name": "S1A_IW_GRDH_1SDV_X",
                    "ContentDate": {"Start": "2026-12-01T04:40:31Z", "End": "2026-12-01T04:40:56Z"},
                    "Footprint": (
                        "geography'SRID=4326;POLYGON ((59.0 23.5, 60.0 23.5, 60.0 24.5, "
                        "59.0 24.5, 59.0 23.5))'"
                    ),
                }
            ]
        }
        parsed = scenes_from_odata(document)[0]
        assert parsed.covers(CENTRE)

    def test_a_product_in_a_shape_we_do_not_know_is_skipped_not_guessed(self) -> None:
        # A scene with an invented footprint would assert coverage that never happened, which is
        # worse than one scene fewer.
        document = {
            "value": [{"Name": "S1A_BROKEN", "ContentDate": {"Start": "2026-12-01T00:00:00Z"}}]
        }
        assert scenes_from_odata(document) == ()

    def test_a_response_that_is_not_a_product_list_is_an_error(self) -> None:
        with pytest.raises(AdapterError, match="no product list"):
            scenes_from_odata({"error": "nope"})

    def test_the_filter_names_the_area_the_time_and_the_product(self) -> None:
        built = CopernicusCatalogue().filter_for(
            polygon=[(58.0, 20.0), (58.0, 30.0), (62.0, 30.0), (62.0, 20.0)],
            from_ms=SENSED_FROM_MS,
            to_ms=SENSED_TO_MS,
        )
        assert "SENTINEL-1" in built
        assert "GRDH" in built
        # WKT is lon-lat, whatever the rest of this system does.
        assert "20.0 58.0" in built
        assert built.count("POLYGON") == 1

    def test_a_search_cannot_end_before_it_starts(self) -> None:
        with pytest.raises(ValueError, match="cannot end before"):
            CopernicusCatalogue().filter_for(
                polygon=[(58.0, 20.0), (58.0, 30.0), (62.0, 30.0)],
                from_ms=SENSED_TO_MS,
                to_ms=SENSED_FROM_MS,
            )


class TestWhereDetectionsComeFrom:
    """The half that is not free, declared rather than hidden."""

    def test_generated_detections_say_they_are_generated(self) -> None:
        made = synthetic_detections(scene(), [(24.0, 59.5)])
        assert len(made) == 1
        assert made[0].fidelity is SourceFidelity.SYNTHETIC
        assert made[0].is_synthetic
        assert made[0].to_row()["source_fidelity"] == "SYNTHETIC"

    def test_generated_detections_are_deterministic(self) -> None:
        first = synthetic_detections(scene(), [(24.0, 59.5)])
        second = synthetic_detections(scene(), [(24.0, 59.5)])
        assert [item.detection_id for item in first] == [item.detection_id for item in second]

    def test_a_detection_cannot_be_generated_where_nobody_looked(self) -> None:
        with pytest.raises(ValueError, match="did not look"):
            synthetic_detections(scene(), [(30.0, 59.5)])

    def test_a_geojson_export_is_read(self, tmp_path: Path) -> None:
        path = tmp_path / "detections.geojson"
        path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [59.5, 24.0]},
                            "properties": {"id": "x1", "length_m": 180.0, "confidence": 0.8},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        found = DetectionFile(path).detections(scene())
        assert [item.detection_id for item in found] == ["x1"]
        assert found[0].lat == 24.0 and found[0].lon == 59.5
        assert found[0].length_m == 180.0

    def test_a_csv_export_is_read(self, tmp_path: Path) -> None:
        path = tmp_path / "detections.csv"
        path.write_text("detection_id,lat,lon,length\nc1,24.0,59.5,210\n", encoding="utf-8")
        found = DetectionFile(path).detections(scene())
        assert found[0].detection_id == "c1"
        assert found[0].length_m == 210.0

    def test_a_file_on_this_machine_is_synthetic_until_somebody_says_otherwise(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "detections.csv"
        path.write_text("detection_id,lat,lon\nc1,24.0,59.5\n", encoding="utf-8")
        assert DetectionFile(path).fidelity is SourceFidelity.SYNTHETIC
        stated = DetectionFile(path, fidelity=SourceFidelity.SAR_DERIVED)
        assert stated.detections(scene())[0].fidelity is SourceFidelity.SAR_DERIVED

    def test_a_row_with_no_position_is_refused_not_placed_at_zero(self, tmp_path: Path) -> None:
        # (0, 0) is in the Gulf of Guinea and would look like a real contact.
        path = tmp_path / "detections.csv"
        path.write_text("detection_id,length\nc1,210\n", encoding="utf-8")
        with pytest.raises(AdapterError, match="no position"):
            DetectionFile(path).detections(scene())


class TestPlacingAHullAtTheSceneInstant:
    """The arithmetic the whole match rests on."""

    def test_a_position_is_interpolated_between_two_reports(self) -> None:
        track = steaming_track(start=CENTRE)
        at = track[0].event_ts_ms + 5 * MS_PER_MINUTE
        placed = position_at(track, at)
        assert placed is not None
        point, gap_ms, interpolated = placed
        assert interpolated is True
        assert gap_ms == 0
        # Five minutes at twelve knots is a nautical mile, and it is eastward.
        assert haversine_km(CENTRE, point) == pytest.approx(1.852, rel=0.02)
        assert point.lon > CENTRE.lon

    def test_a_position_outside_the_track_states_how_stale_it_is(self) -> None:
        track = steaming_track(start=CENTRE, samples=3)
        after = track[-1].event_ts_ms + 7 * MS_PER_MINUTE
        placed = position_at(track, after)
        assert placed is not None
        point, gap_ms, interpolated = placed
        assert interpolated is False
        assert gap_ms == 7 * MS_PER_MINUTE
        assert point.lat == pytest.approx(track[-1].lat)

    def test_an_empty_track_places_nothing(self) -> None:
        assert position_at([], SENSED_FROM_MS) is None

    def test_interpolation_takes_the_short_way_across_the_antimeridian(self) -> None:
        track = track_points(
            [
                {"minutes": 0, "lat": 0.0, "lon": 179.9, "sog": 10.0},
                {"minutes": 10, "lat": 0.0, "lon": -179.9, "sog": 10.0},
            ],
            mmsi=219000001,
        )
        placed = position_at(track, track[0].event_ts_ms + 5 * MS_PER_MINUTE)
        assert placed is not None
        point = placed[0]
        assert abs(point.lon) > 179.0, f"went the long way round: {point.lon}"


class TestMatching:
    """A contact that is a vessel we already knew about."""

    def test_a_reporting_hull_claims_its_own_contact(self) -> None:
        track = steaming_track(start=CENTRE)
        placed = position_at(track, (SENSED_FROM_MS + SENSED_TO_MS) // 2)
        assert placed is not None
        result = SarMatcher(rules=RULES).match(
            scene(),
            [detection(point=placed[0])],
            {HULL: track},
            mmsis={HULL: 219000001},
        )
        assert result.dark == 0
        assert len(result.matched) == 1
        assert result.matched[0].sample.vessel_key == HULL
        assert result.matched[0].sample.interpolated is True
        assert result.unaccounted == 0

    def test_matching_uses_where_the_hull_was_not_where_it_was_last_seen(self) -> None:
        # Ten minutes at twelve knots is 3.7 km: four times the matching radius. A matcher that
        # compared against the last report would call this hull's own contact a dark vessel.
        track = steaming_track(start=CENTRE)
        at_ms = track[0].event_ts_ms + 55 * MS_PER_MINUTE
        placed = position_at(track, at_ms)
        assert placed is not None
        here = scene_from_corners(
            "S1A_IW_GRDH_MOVING",
            sensed_from_ms=at_ms,
            sensed_to_ms=at_ms,
            corners=[(23.0, 59.0), (23.0, 61.0), (25.0, 61.0), (25.0, 59.0)],
        )
        result = SarMatcher(rules=RULES).match(
            here,
            [detection(point=placed[0], scene_id=here.scene_id, at_ms=at_ms)],
            {HULL: track},
        )
        assert result.dark == 0, "the hull's own contact was called dark"

    def test_the_nearest_hull_wins_when_two_are_close(self) -> None:
        track = steaming_track(start=CENTRE)
        far = steaming_track(start=destination_point(CENTRE, 0.0, 0.8))
        placed = position_at(track, (SENSED_FROM_MS + SENSED_TO_MS) // 2)
        assert placed is not None
        result = SarMatcher(rules=RULES).match(
            scene(), [detection(point=placed[0])], {HULL: track, OTHER: far}
        )
        assert result.matched[0].sample.vessel_key == HULL

    def test_a_hull_whose_track_does_not_reach_the_scene_is_no_candidate(self) -> None:
        # Its position then is unknown, not merely imprecise. Letting it match would turn "we
        # have no idea where it was" into "it was here".
        track = steaming_track(start=CENTRE, samples=2)
        contact = detection(point=CENTRE, at_ms=track[-1].event_ts_ms + 120 * MS_PER_MINUTE)
        here = scene_from_corners(
            "S1A_IW_GRDH_LATER",
            sensed_from_ms=contact.ts_ms,
            sensed_to_ms=contact.ts_ms,
            corners=[(23.5, 59.0), (23.5, 60.0), (24.5, 60.0), (24.5, 59.0)],
        )
        result = SarMatcher(rules=RULES).match(
            here,
            [detection(point=CENTRE, at_ms=contact.ts_ms, scene_id=here.scene_id)],
            {HULL: track},
        )
        assert result.dark == 1
        assert result.findings[0].factor("nearest_ais_km").observed is None


class TestTheDarkContact:
    """What is published when nothing on AIS accounts for a radar contact."""

    def build(self, *, offset_km: float = 20.0) -> tuple:
        """A hull reporting *offset_km* away from a contact in the same scene."""
        away = destination_point(CENTRE, 180.0, offset_km)
        track = steaming_track(start=away, knots=0.1)
        result = SarMatcher(rules=RULES).match(
            scene(),
            [detection(point=CENTRE)],
            {HULL: track},
            mmsis={HULL: 219000001},
        )
        return result, track

    def test_an_unmatched_contact_becomes_a_dark_sar_finding(self) -> None:
        result, _ = self.build()
        assert result.dark == 1
        finding = result.findings[0]
        assert finding.code is DetectionCode.DARK_SAR
        assert finding.rule_version == RULES.rule_version

    def test_the_finding_is_about_a_contact_and_invents_no_identity(self) -> None:
        # A radar image carries no MMSI. Inventing one is the single thing this detector must
        # never do.
        result, _ = self.build()
        finding = result.findings[0]
        assert finding.vessel_key == contact_key("d1")
        assert finding.vessel_key.startswith("sar:")
        assert finding.mmsi is None

    def test_the_finding_is_keyed_on_the_scene_so_two_scenes_do_not_collide(self) -> None:
        result, _ = self.build()
        assert result.findings[0].scope == "S1A_IW_GRDH_TEST"
        assert "S1A_IW_GRDH_TEST" in result.findings[0].event_window

    def test_the_finding_explains_itself_with_numbers(self) -> None:
        result, _ = self.build()
        finding = result.findings[0]
        assert finding.factor("nearest_ais_km").observed == pytest.approx(20.0, rel=0.05)
        assert finding.factor("nearest_ais_km").threshold == RULES.sar_match.max_distance_km
        assert finding.factor("scene_coverage").observed == "S1A_IW_GRDH_TEST"
        assert finding.factor("radar_length_m").observed == 240.0

    def test_the_finding_carries_the_scene_as_its_window(self) -> None:
        result, _ = self.build()
        finding = result.findings[0]
        assert finding.window_start_ms == SENSED_FROM_MS
        assert finding.window_end_ms == SENSED_TO_MS

    def test_a_contact_far_from_everything_is_graded_higher(self) -> None:
        far, _ = self.build(offset_km=HIGH_SEVERITY_KM + 10.0)
        near, _ = self.build(offset_km=HIGH_SEVERITY_KM - 2.0)
        assert far.findings[0].severity is Severity.HIGH
        assert near.findings[0].severity is Severity.MEDIUM

    def test_the_context_says_whether_the_contact_was_generated(self) -> None:
        subject = scene()
        made = synthetic_detections(subject, [(24.0, 59.5)])
        away = steaming_track(start=destination_point(CENTRE, 180.0, 30.0), knots=0.1)
        result = SarMatcher(rules=RULES).match(subject, made, {HULL: away})
        assert result.findings[0].context["synthetic_detection"] is True

    def test_the_candidates_are_listed_so_an_investigator_can_disagree(self) -> None:
        result, _ = self.build()
        candidates = result.findings[0].context["candidates"]
        assert candidates
        assert candidates[0]["vessel_key"] == HULL
        assert candidates[0]["distance_km"] == pytest.approx(20.0, rel=0.05)


class TestWhenTheDetectorMustStaySilent:
    """The three ways a detection says nothing about a vessel."""

    def test_a_contact_outside_its_own_scene_is_excluded_with_a_reason(self) -> None:
        result = SarMatcher(rules=RULES).match(
            scene(), [detection(point=Point(lat=30.0, lon=59.5))], {}
        )
        assert result.dark == 0
        assert [item.reason for item in result.excluded] == [EXCLUDED_OUTSIDE_SCENE]
        assert "km from the nearest corner" in result.excluded[0].detail

    def test_a_contact_from_another_scene_is_excluded(self) -> None:
        result = SarMatcher(rules=RULES).match(
            scene(), [detection(point=CENTRE, scene_id="S1A_SOMETHING_ELSE")], {}
        )
        assert [item.reason for item in result.excluded] == [EXCLUDED_NO_SCENE]

    def test_a_contact_during_an_ais_outage_raises_nothing(self) -> None:
        # If the feed was down, the absence of an AIS position says nothing about the vessel -
        # exactly the reasoning the dark-gap detector applies to provider outages.
        outage = OutageWindow(
            source="digitraffic",
            from_ts_ms=SENSED_FROM_MS - MS_PER_MINUTE,
            to_ts_ms=SENSED_TO_MS + MS_PER_MINUTE,
        )
        result = SarMatcher(rules=RULES).match(
            scene(), [detection(point=CENTRE)], {}, outages=[outage]
        )
        assert result.dark == 0
        assert [item.reason for item in result.excluded] == [EXCLUDED_AIS_OUTAGE]
        assert "digitraffic" in result.excluded[0].detail


class TestConservation:
    """Every detection reaches exactly one outcome."""

    def test_matched_dark_and_excluded_add_up_to_what_was_offered(self) -> None:
        track = steaming_track(start=CENTRE)
        placed = position_at(track, (SENSED_FROM_MS + SENSED_TO_MS) // 2)
        assert placed is not None
        detections = [
            detection(point=placed[0], detection_id="matched"),
            detection(point=destination_point(CENTRE, 90.0, 40.0), detection_id="dark"),
            detection(point=Point(lat=30.0, lon=59.5), detection_id="outside"),
        ]
        result = SarMatcher(rules=RULES).match(scene(), detections, {HULL: track})
        assert result.seen == 3
        assert (len(result.matched), result.dark, len(result.excluded)) == (1, 1, 1)
        assert result.unaccounted == 0
        result.assert_conserved()

    def test_a_receipt_that_does_not_add_up_is_refused(self) -> None:
        from tideline.detect.sar_match import SarMatchResult

        broken = SarMatchResult(scene=scene(), seen=3)
        with pytest.raises(ProofFailure, match="did not account"):
            broken.assert_conserved()

    def test_the_receipt_says_what_was_looked_at(self) -> None:
        result = SarMatcher(rules=RULES).match(scene(), [detection(point=CENTRE)], {})
        row = result.to_row()
        assert row["scene_id"] == "S1A_IW_GRDH_TEST"
        assert row["seen"] == 1
        assert row["scene_fidelity"] == "SAR_DERIVED"


class TestDeterminism:
    """The property every detector in TIDELINE holds."""

    def test_the_same_evidence_produces_the_same_finding_ids(self) -> None:
        away = steaming_track(start=destination_point(CENTRE, 180.0, 30.0), knots=0.1)
        matcher = SarMatcher(rules=RULES)
        first = matcher.match(scene(), [detection(point=CENTRE)], {HULL: away})
        second = matcher.match(scene(), [detection(point=CENTRE)], {HULL: away})
        assert [item.alert_id for item in first.findings] == [
            item.alert_id for item in second.findings
        ]

    def test_the_order_detections_arrive_in_does_not_change_the_result(self) -> None:
        away = steaming_track(start=destination_point(CENTRE, 180.0, 30.0), knots=0.1)
        made = [
            detection(point=CENTRE, detection_id="b"),
            detection(point=destination_point(CENTRE, 90.0, 10.0), detection_id="a"),
        ]
        matcher = SarMatcher(rules=RULES)
        forward = matcher.match(scene(), made, {HULL: away})
        backward = matcher.match(scene(), list(reversed(made)), {HULL: away})
        assert [item.alert_id for item in forward.findings] == [
            item.alert_id for item in backward.findings
        ]


class TestThroughTheEngine:
    """The matcher as the engine runs it."""

    def sweep(self) -> SarSweep:
        """One scene with one contact nothing is near."""
        return SarSweep(scene=scene(), detections=(detection(point=CENTRE),))

    def test_the_engine_raises_dark_sar_when_it_is_given_a_sweep(self) -> None:
        away = steaming_track(start=destination_point(CENTRE, 180.0, 30.0), knots=0.1)
        evidence = [VesselEvidence(vessel_key=HULL, track=tuple(away), mmsi=219000001)]
        result = DetectionEngine(rules=RULES).evaluate(evidence, sweeps=[self.sweep()])
        assert [finding.code for finding in result.of_code(DetectionCode.DARK_SAR)] == [
            DetectionCode.DARK_SAR
        ]
        assert result.receipt.unaccounted == 0
        assert result.receipt.by_code["DARK_SAR"] == 1

    def test_the_engine_keeps_the_coverage_receipt(self) -> None:
        result = DetectionEngine(rules=RULES).evaluate([], sweeps=[self.sweep()])
        assert len(result.sar) == 1
        assert result.sar[0].unaccounted == 0

    def test_an_evaluation_with_no_sweep_produces_no_sar_receipt(self) -> None:
        result = DetectionEngine(rules=RULES).evaluate([])
        assert result.sar == ()

    def test_an_engine_told_to_skip_dark_sar_does_not_raise_it(self) -> None:
        engine = DetectionEngine(rules=RULES, skip_codes=frozenset({DetectionCode.DARK_SAR}))
        result = engine.evaluate([], sweeps=[self.sweep()])
        assert result.of_code(DetectionCode.DARK_SAR) == ()
        assert result.sar == ()
        assert DetectionCode.DARK_SAR not in engine.codes
