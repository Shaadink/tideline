"""Maritime zones: membership, the dark-gap threshold and the antimeridian.

Two properties carry the weight here.

*Index completeness*: a zone lookup that misses a containing polygon changes a vessel's dark-gap
threshold from two hours to four without any error, so every bundled zone is probed with a grid of
points known to be inside it.

*The dateline*: the bundled dataset contains one zone that spans 180 degrees longitude on purpose.
If the splitting and the ray casting are wrong, that zone either covers almost the whole planet or
none of it, and both failures are caught below rather than in production.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tideline.common.errors import ConfigError
from tideline.reference.geo import H3_RES_ZONE, Point, cell_centre, cell_resolution
from tideline.reference.zones_h3 import (
    MOORED_GAP_HOURS,
    OPEN_SEA_GAP_HOURS,
    ZONE_INDEX_RESOLUTION,
    Zone,
    ZoneKind,
    ZoneRegistry,
    clear_zone_cache,
    load_bundled_zones,
    load_geojson,
    split_at_antimeridian,
    zone_registry,
)

DATELINE_ZONE_ID = "bering-dateline-corridor"
BLACK_SEA = Point(44.0, 35.0)
SINGAPORE = Point(1.2, 103.8)
OPEN_SEA = Point(-30.0, -20.0)


@pytest.fixture(scope="module")
def registry() -> ZoneRegistry:
    """The bundled registry, built once for the module."""
    return ZoneRegistry(load_bundled_zones())


def a_zone(**overrides: object) -> Zone:
    """Return a valid zone with overridable fields."""
    values: dict[str, object] = {
        "zone_id": "test-box",
        "name": "Test Box",
        "kind": ZoneKind.CUSTOM,
        "dark_gap_hours": 3.0,
        "ring": ((10.0, 20.0), (10.0, 22.0), (12.0, 22.0), (12.0, 20.0)),
    }
    values.update(overrides)
    return Zone(**values)  # type: ignore[arg-type]


def interior_samples(zone: Zone, *, steps: int = 5) -> list[Point]:
    """Return points inside *zone*, taken from a grid over each of its rings' bounding boxes."""
    found: list[Point] = []
    for ring in zone.rings():
        lats = [lat for lat, _ in ring]
        lons = [lon for _, lon in ring]
        min_lat, max_lat = min(lats), max(lats)
        min_lon, max_lon = min(lons), max(lons)
        for row in range(1, steps):
            for column in range(1, steps):
                lat = min_lat + (max_lat - min_lat) * row / steps
                lon = min_lon + (max_lon - min_lon) * column / steps
                point = Point(lat, min(max(lon, -180.0), 180.0))
                if zone.contains(point):
                    found.append(point)
    return found


class TestZoneValidation:
    """A malformed preset must fail at load."""

    @pytest.mark.parametrize("zone_id", ["Black-Sea", " black-sea", "black-sea ", ""])
    def test_a_malformed_id_is_refused(self, zone_id: str) -> None:
        with pytest.raises(ValueError, match="zone_id"):
            a_zone(zone_id=zone_id)

    @pytest.mark.parametrize("hours", [0.0, -2.0])
    def test_a_non_positive_threshold_is_refused(self, hours: float) -> None:
        with pytest.raises(ValueError, match="dark_gap_hours must be positive"):
            a_zone(dark_gap_hours=hours)

    def test_a_ring_with_too_few_distinct_vertices_is_refused(self) -> None:
        with pytest.raises(ValueError, match="three distinct vertices"):
            a_zone(ring=((1.0, 1.0), (2.0, 2.0), (1.0, 1.0)))

    def test_an_impossible_coordinate_is_refused(self) -> None:
        with pytest.raises(ValueError, match="latitude"):
            a_zone(ring=((91.0, 1.0), (2.0, 2.0), (3.0, 3.0)))

    def test_a_row_uses_geojson_coordinate_order(self) -> None:
        row = a_zone().to_row()
        assert row["ring"][0] == [20.0, 10.0]
        assert row["crosses_antimeridian"] is False
        assert row["kind"] == "CUSTOM"


class TestZoneKind:
    """The predicate the risk score reads."""

    @pytest.mark.parametrize("kind", [ZoneKind.RISK_CORRIDOR, ZoneKind.CHOKEPOINT])
    def test_corridors_and_chokepoints_are_elevated(self, kind: ZoneKind) -> None:
        assert kind.is_elevated_risk

    @pytest.mark.parametrize("kind", [ZoneKind.SEA_AREA, ZoneKind.EEZ, ZoneKind.CUSTOM])
    def test_other_kinds_are_not(self, kind: ZoneKind) -> None:
        assert not kind.is_elevated_risk


class TestBundledDataset:
    """The presets that ship with the wheel."""

    def test_it_holds_corridors_chokepoints_and_sea_areas(self, registry: ZoneRegistry) -> None:
        assert len(registry) >= 25
        assert registry.of_kind(ZoneKind.RISK_CORRIDOR)
        assert registry.of_kind(ZoneKind.CHOKEPOINT)
        assert registry.of_kind(ZoneKind.SEA_AREA)

    def test_ids_are_unique(self, registry: ZoneRegistry) -> None:
        ids = [zone.zone_id for zone in registry]
        assert len(ids) == len(set(ids))

    def test_a_duplicate_id_is_refused_at_construction(self) -> None:
        with pytest.raises(ConfigError, match="duplicate zone_id"):
            ZoneRegistry((a_zone(), a_zone(name="Again")))

    def test_every_risk_corridor_and_chokepoint_uses_the_two_hour_threshold(
        self, registry: ZoneRegistry
    ) -> None:
        # The detector parameter in CLAUDE.md: two hours in risk corridors. A preset that drifted
        # from it would quietly change detection behaviour across the whole product.
        for zone in registry:
            if zone.kind.is_elevated_risk:
                assert zone.dark_gap_hours == 2.0, zone.zone_id

    def test_exactly_one_bundled_zone_spans_the_dateline(self, registry: ZoneRegistry) -> None:
        spanning = [zone.zone_id for zone in registry if zone.crosses_antimeridian]
        assert spanning == [DATELINE_ZONE_ID]


class TestLookup:
    """Membership and the candidate index."""

    def test_a_point_resolves_to_its_zone(self, registry: ZoneRegistry) -> None:
        assert registry.zone_ids_at(BLACK_SEA) == ("black-sea",)

    def test_open_sea_is_in_no_zone(self, registry: ZoneRegistry) -> None:
        assert registry.at(OPEN_SEA) == ()
        assert not registry.contains(OPEN_SEA)

    def test_the_index_misses_no_point_inside_a_polygon(self, registry: ZoneRegistry) -> None:
        for zone in registry:
            samples = interior_samples(zone)
            assert samples, f"{zone.zone_id} produced no interior sample"
            for point in samples:
                assert zone in registry.at(point), f"{zone.zone_id} missed {point}"

    def test_candidates_are_a_superset_of_the_containing_zones(
        self, registry: ZoneRegistry
    ) -> None:
        assert set(registry.at(SINGAPORE)) <= set(registry.candidates(SINGAPORE))

    def test_overlapping_zones_are_ordered_strictest_first(self, registry: ZoneRegistry) -> None:
        # The Singapore Strait sits inside the wider approaches; a caller taking the first element
        # must get the most conservative threshold without knowing the hierarchy.
        zones = registry.at(SINGAPORE)
        assert len(zones) >= 2
        thresholds = [zone.dark_gap_hours for zone in zones]
        assert thresholds == sorted(thresholds)

    def test_elevated_risk_filters_to_corridors_and_chokepoints(
        self, registry: ZoneRegistry
    ) -> None:
        elevated = registry.elevated_risk_at(Point(25.9, 56.4))
        assert elevated
        assert all(zone.kind.is_elevated_risk for zone in elevated)

    def test_get_is_case_insensitive(self, registry: ZoneRegistry) -> None:
        assert registry.get(" BLACK-SEA ") is registry.get("black-sea")

    def test_require_raises_for_an_unknown_zone(self, registry: ZoneRegistry) -> None:
        with pytest.raises(KeyError, match="unknown zone"):
            registry.require("no-such-zone")


class TestDarkGapThreshold:
    """The parameter the dark-gap detector reads from geography."""

    def test_a_risk_corridor_is_two_hours(self, registry: ZoneRegistry) -> None:
        assert registry.dark_gap_hours(BLACK_SEA) == 2.0

    def test_sparse_coverage_gets_a_longer_threshold(self, registry: ZoneRegistry) -> None:
        assert registry.dark_gap_hours(Point(72.0, 30.0)) == 6.0

    def test_open_sea_falls_back_to_the_default(self, registry: ZoneRegistry) -> None:
        assert registry.dark_gap_hours(OPEN_SEA) == OPEN_SEA_GAP_HOURS

    def test_a_moored_vessel_gets_the_moored_threshold_even_in_a_corridor(
        self, registry: ZoneRegistry
    ) -> None:
        # Alongside in the Black Sea, silence is explained by the mooring. Treating it as evasion
        # would bury the real findings under every berthed ship in the basin.
        assert registry.dark_gap_hours(BLACK_SEA, moored=True) == MOORED_GAP_HOURS

    def test_a_moored_vessel_in_open_sea_gets_the_moored_threshold(
        self, registry: ZoneRegistry
    ) -> None:
        assert registry.dark_gap_hours(OPEN_SEA, moored=True) == MOORED_GAP_HOURS

    def test_the_strictest_of_several_overlapping_zones_wins(self) -> None:
        wide = a_zone(zone_id="wide", dark_gap_hours=6.0)
        narrow = a_zone(
            zone_id="narrow",
            dark_gap_hours=2.0,
            ring=((10.5, 20.5), (10.5, 21.5), (11.5, 21.5), (11.5, 20.5)),
        )
        registry = ZoneRegistry((wide, narrow))
        assert registry.dark_gap_hours(Point(11.0, 21.0)) == 2.0
        assert registry.dark_gap_hours(Point(10.2, 20.2)) == 6.0


class TestAntimeridian:
    """The dateline path, which is wrong by default in most implementations."""

    def test_splitting_requires_a_spanning_ring(self) -> None:
        with pytest.raises(ValueError, match="does not span the antimeridian"):
            split_at_antimeridian(((10.0, 20.0), (10.0, 22.0), (12.0, 22.0), (12.0, 20.0)))

    def test_splitting_yields_two_halves_in_range(self) -> None:
        halves = split_at_antimeridian(
            ((52.0, 170.0), (52.0, -170.0), (62.0, -170.0), (62.0, 170.0))
        )
        assert len(halves) == 2
        for half in halves:
            lons = [lon for _, lon in half]
            assert all(-180.0 <= lon <= 180.0 for lon in lons)
            # Each half must be narrow. A half that still spanned 180 degrees would mean the
            # seam was folded to the wrong sign and the tessellation would cover the globe.
            assert max(lons) - min(lons) <= 180.0

    def test_the_halves_lie_on_opposite_sides_of_the_seam(self) -> None:
        halves = split_at_antimeridian(
            ((52.0, 170.0), (52.0, -170.0), (62.0, -170.0), (62.0, 170.0))
        )
        spans = sorted(
            (min(lon for _, lon in half), max(lon for _, lon in half)) for half in halves
        )
        assert spans[0] == (-180.0, -170.0)
        assert spans[1] == (170.0, 180.0)

    @pytest.mark.parametrize("lon", [170.5, 175.0, 179.9, -179.9, -175.0, -170.5])
    def test_both_sides_of_the_dateline_zone_are_inside(
        self, registry: ZoneRegistry, lon: float
    ) -> None:
        assert registry.zone_ids_at(Point(57.0, lon)) == (DATELINE_ZONE_ID,)

    @pytest.mark.parametrize("lon", [160.0, 0.0, -160.0, 100.0, -60.0])
    def test_the_dateline_zone_does_not_cover_the_long_way_round(
        self, registry: ZoneRegistry, lon: float
    ) -> None:
        assert DATELINE_ZONE_ID not in registry.zone_ids_at(Point(57.0, lon))

    def test_the_dateline_zone_tessellates_to_a_plausible_cell_count(
        self, registry: ZoneRegistry
    ) -> None:
        zone = registry.require(DATELINE_ZONE_ID)
        cells = zone.cells(ZONE_INDEX_RESOLUTION)
        assert cells
        # Ten degrees of longitude by ten of latitude. If the split had failed, the tessellation
        # would be two orders of magnitude larger than this bound.
        assert len(cells) < 5_000

    def test_every_tessellated_cell_centre_is_inside_the_dateline_zone(
        self, registry: ZoneRegistry
    ) -> None:
        zone = registry.require(DATELINE_ZONE_ID)
        for cell in zone.cells(ZONE_INDEX_RESOLUTION):
            assert zone.contains(cell_centre(cell))


class TestTessellation:
    """The published cell form."""

    def test_cells_are_at_the_requested_resolution(self, registry: ZoneRegistry) -> None:
        cells = registry.cells_for("kerch-strait", H3_RES_ZONE)
        assert cells
        assert {cell_resolution(cell) for cell in cells} == {H3_RES_ZONE}

    def test_cells_for_an_unknown_zone_raises(self, registry: ZoneRegistry) -> None:
        with pytest.raises(KeyError, match="unknown zone"):
            registry.cells_for("no-such-zone")

    def test_cell_assignments_map_cells_to_zone_ids(self) -> None:
        wide = a_zone(zone_id="wide", dark_gap_hours=6.0)
        narrow = a_zone(
            zone_id="narrow",
            dark_gap_hours=2.0,
            ring=((10.4, 20.4), (10.4, 21.6), (11.6, 21.6), (11.6, 20.4)),
        )
        assignments = ZoneRegistry((wide, narrow)).cell_assignments(ZONE_INDEX_RESOLUTION)
        assert assignments
        assert all(ids == tuple(sorted(ids)) for ids in assignments.values())
        overlapping = [ids for ids in assignments.values() if len(ids) == 2]
        assert overlapping and overlapping[0] == ("narrow", "wide")

    def test_a_zone_that_does_not_span_the_dateline_has_one_ring(self) -> None:
        assert len(a_zone().rings()) == 1

    def test_bbox_reports_the_vertex_extent(self) -> None:
        assert a_zone().bbox == (10.0, 20.0, 12.0, 22.0)


class TestGeoJsonLoader:
    """Reading the authoritative boundary sets."""

    def write_collection(self, path: Path, features: list[dict[str, object]]) -> Path:
        """Write a FeatureCollection and return its path."""
        path.write_text(
            json.dumps({"type": "FeatureCollection", "features": features}), encoding="utf-8"
        )
        return path

    def test_a_polygon_feature_becomes_one_zone_with_swapped_coordinates(
        self, tmp_path: Path
    ) -> None:
        file = self.write_collection(
            tmp_path / "eez.geojson",
            [
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "NOR", "GEONAME": "Norwegian EEZ"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[5.0, 60.0], [6.0, 60.0], [6.0, 61.0], [5.0, 61.0]]],
                    },
                }
            ],
        )
        zones = load_geojson(file)
        assert len(zones) == 1
        assert zones[0].zone_id == "nor"
        assert zones[0].name == "Norwegian EEZ"
        assert zones[0].kind is ZoneKind.EEZ
        # Latitude 60, not 5: the GeoJSON swap happens in one place.
        assert zones[0].ring[0] == (60.0, 5.0)
        assert zones[0].contains(Point(60.5, 5.5))

    def test_a_multipolygon_becomes_one_zone_per_part(self, tmp_path: Path) -> None:
        file = self.write_collection(
            tmp_path / "eez.geojson",
            [
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "DNK", "GEONAME": "Danish EEZ"},
                    "geometry": {
                        "type": "MultiPolygon",
                        "coordinates": [
                            [[[11.0, 55.0], [12.0, 55.0], [12.0, 56.0], [11.0, 56.0]]],
                            [[[-20.0, 64.0], [-19.0, 64.0], [-19.0, 65.0], [-20.0, 65.0]]],
                        ],
                    },
                }
            ],
        )
        zones = load_geojson(file)
        assert [zone.zone_id for zone in zones] == ["dnk-1", "dnk-2"]

    def test_interior_rings_are_dropped(self, tmp_path: Path) -> None:
        file = self.write_collection(
            tmp_path / "eez.geojson",
            [
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "NOR"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [[5.0, 60.0], [8.0, 60.0], [8.0, 63.0], [5.0, 63.0]],
                            [[6.0, 61.0], [7.0, 61.0], [7.0, 62.0], [6.0, 62.0]],
                        ],
                    },
                }
            ],
        )
        zones = load_geojson(file)
        assert len(zones) == 1
        assert zones[0].contains(Point(61.5, 6.5))

    def test_degenerate_and_unsupported_geometries_are_skipped(self, tmp_path: Path) -> None:
        file = self.write_collection(
            tmp_path / "eez.geojson",
            [
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "AAA"},
                    "geometry": {"type": "Polygon", "coordinates": [[[1.0, 1.0], [2.0, 2.0]]]},
                },
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "BBB"},
                    "geometry": {"type": "LineString", "coordinates": [[1.0, 1.0], [2.0, 2.0]]},
                },
                {"type": "Feature", "properties": {"ISO_SOV1": "CCC"}, "geometry": None},
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "DDD"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[1.0, 1.0], [1.0, 1.0], [1.0, 1.0]]],
                    },
                },
            ],
        )
        assert load_geojson(file) == ()

    def test_repeated_ids_are_made_unique(self, tmp_path: Path) -> None:
        square = [[[5.0, 60.0], [6.0, 60.0], [6.0, 61.0], [5.0, 61.0]]]
        file = self.write_collection(
            tmp_path / "eez.geojson",
            [
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "NOR"},
                    "geometry": {"type": "Polygon", "coordinates": square},
                },
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "NOR"},
                    "geometry": {"type": "Polygon", "coordinates": square},
                },
            ],
        )
        zones = load_geojson(file)
        assert [zone.zone_id for zone in zones] == ["nor", "nor-1-2"]

    def test_the_kind_and_threshold_are_caller_supplied(self, tmp_path: Path) -> None:
        file = self.write_collection(
            tmp_path / "corridors.geojson",
            [
                {
                    "type": "Feature",
                    "properties": {"ISO_SOV1": "XXX"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[5.0, 60.0], [6.0, 60.0], [6.0, 61.0], [5.0, 61.0]]],
                    },
                }
            ],
        )
        zones = load_geojson(file, kind=ZoneKind.RISK_CORRIDOR, dark_gap_hours=2.0)
        assert zones[0].kind is ZoneKind.RISK_CORRIDOR
        assert zones[0].dark_gap_hours == 2.0

    def test_a_missing_file_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="GeoJSON file not found"):
            load_geojson(tmp_path / "absent.geojson")

    def test_a_file_that_is_not_a_feature_collection_is_an_error(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.geojson"
        bad.write_text(json.dumps({"type": "Polygon"}), encoding="utf-8")
        with pytest.raises(ConfigError, match="FeatureCollection"):
            load_geojson(bad)


class TestExtendAndCache:
    """Merging authoritative boundaries, and the cached singleton."""

    def test_an_incoming_zone_replaces_a_bundled_one(self, registry: ZoneRegistry) -> None:
        replacement = a_zone(zone_id="black-sea", dark_gap_hours=1.0)
        merged = registry.extend([replacement])
        assert merged.require("black-sea").dark_gap_hours == 1.0
        assert len(merged) == len(registry)

    def test_replace_false_keeps_the_bundled_zone(self, registry: ZoneRegistry) -> None:
        merged = registry.extend([a_zone(zone_id="black-sea", dark_gap_hours=1.0)], replace=False)
        assert merged.require("black-sea").dark_gap_hours == 2.0

    def test_a_new_zone_is_added_and_indexed(self, registry: ZoneRegistry) -> None:
        merged = registry.extend([a_zone()])
        assert len(merged) == len(registry) + 1
        assert "test-box" in merged.zone_ids_at(Point(11.0, 21.0))

    def test_extending_does_not_change_the_original(self, registry: ZoneRegistry) -> None:
        before = len(registry)
        registry.extend([a_zone()])
        assert len(registry) == before

    def test_rows_are_sorted_by_id(self, registry: ZoneRegistry) -> None:
        ids = [row["zone_id"] for row in registry.to_rows()]
        assert ids == sorted(ids)

    def test_the_registry_is_cached(self) -> None:
        clear_zone_cache()
        first = zone_registry()
        assert zone_registry() is first

    def test_clearing_the_cache_rebuilds_it(self) -> None:
        first = zone_registry()
        clear_zone_cache()
        assert zone_registry() is not first
