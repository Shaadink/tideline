"""Ports, terminals and anchorages: the register, the radius and the candidate index.

The tests that matter most here are the index-completeness ones. A spatial index that misses a
containing entry does not fail loudly: it produces a port-call detector that silently ignores some
arrivals and a loiter detector that alerts on vessels lying legitimately at anchor. So every
bundled entry is probed with points known to be inside it, and every one must come back.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tideline.common.errors import ConfigError
from tideline.reference.geo import H3_RES_PORT, Point, cell_resolution, destination_point
from tideline.reference.ports import (
    FULL_DATASET_URLS,
    Port,
    PortKind,
    PortRegistry,
    bearing_spread,
    clear_port_cache,
    load_bundled_ports,
    load_unlocode_csv,
    load_wpi_geojson,
    parse_unlocode_coordinates,
    port_registry,
    total_area_km2,
)

ROTTERDAM = Point(51.92, 4.48)
FUJAIRAH_ANCHORAGE = Point(25.15, 56.45)
MID_ATLANTIC = Point(30.0, -40.0)


@pytest.fixture(scope="module")
def registry() -> PortRegistry:
    """The bundled registry, built once for the module."""
    return PortRegistry(load_bundled_ports())


def a_port(**overrides: object) -> Port:
    """Return a valid port with overridable fields."""
    values: dict[str, object] = {
        "locode": "NLRTM",
        "name": "Rotterdam",
        "country": "NL",
        "lat": 51.92,
        "lon": 4.48,
        "kind": PortKind.PORT,
        "radius_km": 12.0,
        "source": "wpi",
    }
    values.update(overrides)
    return Port(**values)  # type: ignore[arg-type]


class TestPortValidation:
    """A malformed entry must fail at load, not at lookup."""

    def test_a_valid_port_exposes_its_point(self) -> None:
        assert a_port().point.as_tuple() == (51.92, 4.48)

    @pytest.mark.parametrize("locode", ["NLRT", "NLRTMX", "nlrtm", "NL-RT"])
    def test_a_malformed_locode_is_refused(self, locode: str) -> None:
        with pytest.raises(ValueError, match="locode"):
            a_port(locode=locode, country=locode[:2].upper())

    def test_a_locode_that_disagrees_with_its_country_is_refused(self) -> None:
        with pytest.raises(ValueError, match="does not start with country"):
            a_port(locode="NLRTM", country="BE")

    @pytest.mark.parametrize("country", ["NLD", "n", "nl"])
    def test_a_malformed_country_is_refused(self, country: str) -> None:
        with pytest.raises(ValueError, match="country"):
            a_port(country=country)

    @pytest.mark.parametrize("radius", [0.0, -5.0])
    def test_a_non_positive_radius_is_refused(self, radius: float) -> None:
        with pytest.raises(ValueError, match="radius must be positive"):
            a_port(radius_km=radius)

    def test_an_impossible_coordinate_is_refused(self) -> None:
        with pytest.raises(ValueError, match="latitude"):
            a_port(lat=91.0)


class TestPortGeometry:
    """Radius, boundary and tessellation."""

    def test_the_centroid_is_inside(self) -> None:
        port = a_port()
        assert port.contains(port.point)
        assert port.distance_km(port.point) == 0.0

    def test_a_point_just_inside_the_radius_is_contained(self) -> None:
        port = a_port(radius_km=10.0)
        assert port.contains(destination_point(port.point, 45.0, 9.5))

    def test_a_point_just_outside_the_radius_is_not(self) -> None:
        port = a_port(radius_km=10.0)
        assert not port.contains(destination_point(port.point, 45.0, 10.5))

    def test_the_boundary_sits_on_the_radius(self) -> None:
        port = a_port(radius_km=7.0)
        for lat, lon in port.boundary(vertices=12):
            assert port.distance_km(Point(lat, lon)) == pytest.approx(7.0, rel=1e-9)

    def test_tessellation_includes_the_centre_cell(self) -> None:
        port = a_port()
        cells = port.cells()
        assert port.point.cell(H3_RES_PORT) in cells
        assert {cell_resolution(cell) for cell in cells} == {H3_RES_PORT}

    def test_a_tiny_place_still_tessellates_to_something(self) -> None:
        # A radius smaller than one cell would otherwise produce an empty set, and a port with no
        # cells would vanish from every cell-join in Spark.
        port = a_port(radius_km=0.05)
        assert port.cells()

    def test_a_row_carries_the_h3_cell(self) -> None:
        row = a_port().to_row()
        assert row["locode"] == "NLRTM"
        assert row["kind"] == "PORT"
        assert row["h3_port"] == Point(51.92, 4.48).cell(H3_RES_PORT)


class TestPortKind:
    """The kind drives detector behaviour, so its predicates are tested directly."""

    def test_an_anchorage_suppresses_loitering_and_makes_no_port_calls(self) -> None:
        assert PortKind.ANCHORAGE.is_anchorage
        assert not PortKind.ANCHORAGE.generates_port_calls

    @pytest.mark.parametrize("kind", [PortKind.PORT, PortKind.TERMINAL])
    def test_harbours_make_port_calls(self, kind: PortKind) -> None:
        assert kind.generates_port_calls
        assert not kind.is_anchorage


class TestBundledDataset:
    """The dataset that ships with the wheel."""

    def test_it_holds_both_harbours_and_anchorages(self, registry: PortRegistry) -> None:
        assert len(registry) >= 100
        assert len(registry.harbours) >= 90
        assert len(registry.anchorages) >= 10

    def test_locodes_are_unique(self, registry: PortRegistry) -> None:
        locodes = [port.locode for port in registry]
        assert len(locodes) == len(set(locodes))

    def test_a_duplicate_locode_is_refused_at_construction(self) -> None:
        with pytest.raises(ConfigError, match="duplicate locode"):
            PortRegistry((a_port(), a_port(name="Rotterdam again")))

    def test_the_full_register_urls_are_recorded_not_fetched(self) -> None:
        # The library must never reach for the network on import; the URLs are documentation for
        # an operator action.
        assert set(FULL_DATASET_URLS) == {"unlocode", "wpi"}


class TestLookup:
    """Membership, overlap and the candidate index."""

    def test_a_centroid_resolves_to_its_own_entry(self, registry: PortRegistry) -> None:
        assert "NLRTM" in {port.locode for port in registry.at(ROTTERDAM)}

    def test_open_ocean_is_in_nothing(self, registry: PortRegistry) -> None:
        assert registry.at(MID_ATLANTIC) == ()
        assert not registry.contains(MID_ATLANTIC)

    def test_every_entry_contains_its_own_centroid(self, registry: PortRegistry) -> None:
        for port in registry:
            assert port in registry.at(port.point), f"{port.locode} does not resolve to itself"

    def test_the_index_misses_no_point_inside_a_radius(self, registry: PortRegistry) -> None:
        # The completeness proof for the dilated index: eight bearings at ninety per cent of each
        # radius, for every entry in the dataset.
        for port in registry:
            for probe in bearing_spread(port, samples=8):
                found = registry.at(probe)
                assert port in found, f"{port.locode} missed a point inside its radius"

    def test_a_point_beyond_the_radius_is_not_reported_for_that_entry(
        self, registry: PortRegistry
    ) -> None:
        for port in registry:
            outside = destination_point(port.point, 90.0, port.radius_km * 1.5 + 5.0)
            assert port not in registry.at(outside), f"{port.locode} claimed a point outside it"

    def test_overlapping_places_are_both_reported(self, registry: PortRegistry) -> None:
        # Fujairah's port and its offshore anchorage share water. A vessel there is in both, and
        # collapsing that to one winner would break either the port call or the loiter suppression.
        found = {port.locode for port in registry.at(Point(25.15, 56.40))}
        assert {"AEFJR", "AEFJA"} <= found

    def test_results_are_ordered_by_distance(self, registry: PortRegistry) -> None:
        probe = Point(25.15, 56.40)
        distances = [port.distance_km(probe) for port in registry.at(probe)]
        assert distances == sorted(distances)

    def test_harbour_and_anchorage_lookups_select_by_kind(self, registry: PortRegistry) -> None:
        probe = Point(25.15, 56.40)
        harbour = registry.harbour_at(probe)
        anchorage = registry.anchorage_at(probe)
        assert harbour is not None and harbour.kind.generates_port_calls
        assert anchorage is not None and anchorage.kind.is_anchorage

    def test_a_harbour_without_an_anchorage_reports_no_anchorage(
        self, registry: PortRegistry
    ) -> None:
        assert registry.anchorage_at(ROTTERDAM) is None
        assert registry.harbour_at(ROTTERDAM) is not None

    def test_an_anchorage_point_suppresses_nothing_else(self, registry: PortRegistry) -> None:
        found = registry.anchorage_at(FUJAIRAH_ANCHORAGE)
        assert found is not None
        assert found.locode == "AEFJA"

    def test_candidates_are_a_superset_of_the_containing_entries(
        self, registry: PortRegistry
    ) -> None:
        probe = Point(25.15, 56.40)
        assert set(registry.at(probe)) <= set(registry.candidates(probe))


class TestNeighbourQueries:
    """Nearest and radius searches, used for evidence-pack context."""

    def test_nearest_returns_the_closest_first(self, registry: PortRegistry) -> None:
        hits = registry.nearest(Point(36.0, 23.0), limit=3)
        assert [hit.port.locode for hit in hits] == ["GRLAK", "GRPIR", "MTMLA"]
        assert [hit.distance_km for hit in hits] == sorted(hit.distance_km for hit in hits)

    def test_nearest_works_far_from_any_port(self, registry: PortRegistry) -> None:
        hits = registry.nearest(MID_ATLANTIC)
        assert len(hits) == 1
        assert not hits[0].inside

    @pytest.mark.parametrize("limit", [0, -1])
    def test_a_non_positive_limit_is_refused(self, registry: PortRegistry, limit: int) -> None:
        with pytest.raises(ValueError, match="limit must be positive"):
            registry.nearest(ROTTERDAM, limit=limit)

    def test_within_km_is_bounded_and_ordered(self, registry: PortRegistry) -> None:
        hits = registry.within_km(Point(56.0, 11.0), 300.0)
        assert hits
        assert all(hit.distance_km <= 300.0 for hit in hits)
        assert [hit.distance_km for hit in hits] == sorted(hit.distance_km for hit in hits)

    @pytest.mark.parametrize("radius", [0.0, -10.0])
    def test_a_non_positive_search_radius_is_refused(
        self, registry: PortRegistry, radius: float
    ) -> None:
        with pytest.raises(ValueError, match="radius must be positive"):
            registry.within_km(ROTTERDAM, radius)

    def test_proximity_reports_whether_the_point_is_inside(self, registry: PortRegistry) -> None:
        inside = registry.within_km(ROTTERDAM, 1.0)
        assert inside and inside[0].inside


class TestRegistryAccess:
    """Lookup by code and by country."""

    def test_get_is_case_insensitive_and_trims(self, registry: PortRegistry) -> None:
        assert registry.get(" nlrtm ") is registry.get("NLRTM")

    def test_get_returns_none_for_an_unknown_code(self, registry: PortRegistry) -> None:
        assert registry.get("XXXXX") is None

    def test_require_raises_for_an_unknown_code(self, registry: PortRegistry) -> None:
        with pytest.raises(KeyError, match="unknown locode"):
            registry.require("XXXXX")

    def test_in_country_filters(self, registry: PortRegistry) -> None:
        russian = registry.in_country("ru")
        assert russian
        assert {port.country for port in russian} == {"RU"}

    def test_rows_are_sorted_by_locode(self, registry: PortRegistry) -> None:
        codes = [row["locode"] for row in registry.to_rows()]
        assert codes == sorted(codes)

    def test_total_area_is_the_summed_circle_area(self) -> None:
        ports = (a_port(radius_km=2.0), a_port(locode="BEANR", country="BE", radius_km=3.0))
        assert total_area_km2(ports) == pytest.approx(math.pi * (4.0 + 9.0))


class TestExtend:
    """Merging the full register over the bundled subset."""

    def test_an_incoming_entry_replaces_a_bundled_one(self, registry: PortRegistry) -> None:
        bigger = a_port(radius_km=30.0, source="unlocode")
        merged = registry.extend([bigger])
        assert merged.require("NLRTM").radius_km == 30.0
        assert len(merged) == len(registry)

    def test_replace_false_keeps_the_bundled_entry(self, registry: PortRegistry) -> None:
        merged = registry.extend([a_port(radius_km=30.0)], replace=False)
        assert merged.require("NLRTM").radius_km == registry.require("NLRTM").radius_km

    def test_a_new_entry_is_added_and_indexed(self, registry: PortRegistry) -> None:
        novel = Port(
            locode="AQSYN",
            name="Synthetic Station",
            country="AQ",
            lat=-70.0,
            lon=10.0,
            kind=PortKind.PORT,
            radius_km=5.0,
            source="synthetic",
        )
        merged = registry.extend([novel])
        assert len(merged) == len(registry) + 1
        assert novel in merged.at(Point(-70.0, 10.0))

    def test_extending_does_not_change_the_original(self, registry: PortRegistry) -> None:
        before = len(registry)
        registry.extend([a_port(locode="AQSYN", country="AQ")])
        assert len(registry) == before


class TestUnlocodeCoordinates:
    """The degrees-and-minutes form UN/LOCODE publishes."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("5950N 01045E", (59.0 + 50 / 60, 10.0 + 45 / 60)),
            (
                "0100S 00030W",
                (-(1.0 + 0 / 60), -(0.0 + 30 / 60)),
            ),
            ("0000N 00000E", (0.0, 0.0)),
        ],
    )
    def test_valid_forms_decode(self, text: str, expected: tuple[float, float]) -> None:
        decoded = parse_unlocode_coordinates(text)
        assert decoded is not None
        assert decoded[0] == pytest.approx(expected[0])
        assert decoded[1] == pytest.approx(expected[1])

    @pytest.mark.parametrize(
        "text", ["", "5950N", "5950N 01045E 00", "59N 010E", "5950X 01045E", "59aaN 01045E"]
    )
    def test_unusable_forms_return_none(self, text: str) -> None:
        # Most UN/LOCODE rows have no coordinate at all, so this is a normal outcome and not an
        # error: guessing a position would invent port calls.
        assert parse_unlocode_coordinates(text) is None

    def test_an_out_of_range_result_is_rejected(self) -> None:
        assert parse_unlocode_coordinates("9959N 01045E") is None


class TestLoaders:
    """Reading the full registers from operator-supplied files."""

    def test_unlocode_rows_without_a_port_function_or_coordinate_are_skipped(
        self, tmp_path: Path
    ) -> None:
        csv_file = tmp_path / "code-list.csv"
        csv_file.write_text(
            "Country,Location,Name,NameWoDiacritics,Function,Coordinates\n"
            "NO,OSL,Oslo,Oslo,12345---,5955N 01045E\n"
            "NO,INL,Inland,Inland,2345----,5955N 01045E\n"
            "NO,NOC,No Coords,No Coords,1-------,\n"
            "NO,BAD,Bad Coords,Bad Coords,1-------,garbage\n",
            encoding="utf-8",
        )
        ports = load_unlocode_csv(csv_file)
        assert [port.locode for port in ports] == ["NOOSL"]
        assert ports[0].source == "unlocode"
        assert ports[0].kind is PortKind.PORT

    def test_unlocode_respects_the_default_radius(self, tmp_path: Path) -> None:
        csv_file = tmp_path / "code-list.csv"
        csv_file.write_text(
            "Country,Location,Name,NameWoDiacritics,Function,Coordinates\n"
            "NO,OSL,Oslo,Oslo,1-------,5955N 01045E\n",
            encoding="utf-8",
        )
        assert load_unlocode_csv(csv_file, default_radius_km=3.5)[0].radius_km == 3.5

    def test_a_missing_unlocode_file_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="UN/LOCODE file not found"):
            load_unlocode_csv(tmp_path / "absent.csv")

    def test_wpi_geojson_reads_lon_lat_in_the_right_order(self, tmp_path: Path) -> None:
        geojson = tmp_path / "wpi.geojson"
        geojson.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {
                                "unloCode": "SGSIN",
                                "portName": "Singapore",
                                "harborType": "Coastal Natural",
                            },
                            "geometry": {"type": "Point", "coordinates": [103.84, 1.26]},
                        },
                        {
                            "type": "Feature",
                            "properties": {
                                "unloCode": "AEFJA",
                                "portName": "Fujairah Anchorage",
                                "harborType": "Open Anchorage",
                            },
                            "geometry": {"type": "Point", "coordinates": [56.45, 25.15]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"unloCode": "", "portName": "Nameless"},
                            "geometry": {"type": "Point", "coordinates": [1.0, 2.0]},
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        ports = {port.locode: port for port in load_wpi_geojson(geojson)}
        assert set(ports) == {"SGSIN", "AEFJA"}
        # Latitude 1.26, not 103.84: the GeoJSON swap happens in one place and this proves it.
        assert ports["SGSIN"].lat == pytest.approx(1.26)
        assert ports["SGSIN"].lon == pytest.approx(103.84)
        assert ports["SGSIN"].kind is PortKind.PORT
        assert ports["AEFJA"].kind is PortKind.ANCHORAGE

    def test_a_missing_wpi_file_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="World Port Index file not found"):
            load_wpi_geojson(tmp_path / "absent.geojson")

    def test_a_wpi_file_that_is_not_a_feature_collection_is_an_error(self, tmp_path: Path) -> None:
        bad = tmp_path / "wpi.geojson"
        bad.write_text(json.dumps({"type": "Point"}), encoding="utf-8")
        with pytest.raises(ConfigError, match="FeatureCollection"):
            load_wpi_geojson(bad)


class TestSharedRegistry:
    """The cached singleton."""

    def test_the_registry_is_cached(self) -> None:
        clear_port_cache()
        first = port_registry()
        assert port_registry() is first

    def test_clearing_the_cache_rebuilds_it(self) -> None:
        first = port_registry()
        clear_port_cache()
        assert port_registry() is not first


class TestBearingSpread:
    """The deterministic interior-point generator the index proof relies on."""

    def test_every_sample_is_inside_the_radius(self) -> None:
        port = a_port(radius_km=10.0)
        samples = bearing_spread(port, samples=12)
        assert len(samples) == 12
        assert all(port.contains(sample) for sample in samples)

    def test_it_is_deterministic(self) -> None:
        port = a_port()
        assert bearing_spread(port) == bearing_spread(port)

    @pytest.mark.parametrize("samples", [0, -3])
    def test_a_non_positive_sample_count_is_refused(self, samples: int) -> None:
        with pytest.raises(ValueError, match="samples must be positive"):
            bearing_spread(a_port(), samples=samples)
