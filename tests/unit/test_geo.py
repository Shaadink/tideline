"""Geometry and H3 helpers: distance, bearing, tessellation and the antimeridian.

These tests exist because every spatial threshold in the product (500 m for an STS meeting, 1 km
for a dark-SAR match, a port's radius) is only as trustworthy as the distance function underneath
it, and because point-in-polygon silently inverts across 180 degrees longitude in most naive
implementations.
"""

from __future__ import annotations

import math

import pytest

from tideline.reference.geo import (
    EARTH_RADIUS_KM,
    H3_RES_COVERAGE,
    H3_RES_PORT,
    H3_RES_STS,
    H3_RES_ZONE,
    NM_IN_KM,
    Point,
    bounding_box,
    cell_area_km2,
    cell_centre,
    cell_of,
    cell_resolution,
    circle_polygon,
    destination_point,
    haversine_km,
    haversine_m,
    haversine_nm,
    implied_speed_knots,
    initial_bearing_deg,
    neighbours,
    normalise_longitude,
    point_in_polygon,
    polygon_cells,
)

# A square around the Danish straits, used for tessellation and membership tests.
DANISH_BOX = [(55.0, 11.0), (55.0, 13.0), (57.0, 13.0), (57.0, 11.0)]

# A box spanning 180 degrees longitude: the case that breaks naive implementations.
DATELINE_BOX = [(52.0, 170.0), (52.0, -170.0), (62.0, -170.0), (62.0, 170.0)]


class TestPoint:
    """Construction and validation."""

    def test_latitude_out_of_range_is_refused(self) -> None:
        with pytest.raises(ValueError, match="latitude"):
            Point(90.1, 0.0)

    def test_longitude_out_of_range_is_refused(self) -> None:
        with pytest.raises(ValueError, match="longitude"):
            Point(0.0, 180.1)

    def test_poles_and_the_antimeridian_are_valid(self) -> None:
        assert Point(90.0, 180.0).as_tuple() == (90.0, 180.0)
        assert Point(-90.0, -180.0).as_tuple() == (-90.0, -180.0)

    def test_cell_matches_the_free_function(self) -> None:
        point = Point(55.6761, 12.5683)
        assert point.cell(H3_RES_STS) == cell_of(55.6761, 12.5683, H3_RES_STS)

    def test_resolutions_are_ordered_from_coarse_to_fine(self) -> None:
        # The named constants encode a contract between detectors; an accidental reordering would
        # make the STS detector compare vessels across a different-sized neighbourhood.
        assert H3_RES_COVERAGE < H3_RES_ZONE < H3_RES_STS < H3_RES_PORT


class TestDistance:
    """Haversine, in the three units the product uses."""

    def test_a_point_is_zero_from_itself(self) -> None:
        point = Point(12.3, -45.6)
        assert haversine_km(point, point) == 0.0

    def test_one_degree_of_longitude_at_the_equator(self) -> None:
        distance = haversine_km(Point(0.0, 0.0), Point(0.0, 1.0))
        expected = math.radians(1.0) * EARTH_RADIUS_KM
        assert distance == pytest.approx(expected, rel=1e-12)
        assert distance == pytest.approx(111.195, abs=0.01)

    def test_equator_to_pole_is_a_quarter_of_the_circumference(self) -> None:
        distance = haversine_km(Point(0.0, 0.0), Point(90.0, 0.0))
        assert distance == pytest.approx(math.pi / 2 * EARTH_RADIUS_KM, rel=1e-12)

    def test_distance_is_symmetric(self) -> None:
        first, second = Point(51.92, 4.48), Point(1.26, 103.84)
        assert haversine_km(first, second) == pytest.approx(haversine_km(second, first), rel=1e-15)

    def test_the_short_way_is_taken_across_the_antimeridian(self) -> None:
        # Two degrees apart, not 358: a planar subtraction of longitudes would report half a
        # planet and no STS meeting would ever be found near the dateline.
        distance = haversine_km(Point(60.0, 179.0), Point(60.0, -179.0))
        assert distance < 120.0

    def test_unit_conversions_agree(self) -> None:
        first, second = Point(25.13, 56.33), Point(25.15, 56.45)
        km = haversine_km(first, second)
        assert haversine_m(first, second) == pytest.approx(km * 1000.0, rel=1e-15)
        assert haversine_nm(first, second) == pytest.approx(km / NM_IN_KM, rel=1e-15)

    def test_antipodal_points_do_not_overflow_the_arcsine(self) -> None:
        # Floating point can push the haversine term just above 1; the clamp keeps asin defined.
        distance = haversine_km(Point(0.0, 0.0), Point(0.0, 180.0))
        assert distance == pytest.approx(math.pi * EARTH_RADIUS_KM, rel=1e-9)


class TestBearingAndDestination:
    """Bearings and the generator the chaos tracks are built from."""

    @pytest.mark.parametrize(
        ("target", "expected"),
        [((1.0, 0.0), 0.0), ((0.0, 1.0), 90.0), ((-1.0, 0.0), 180.0), ((0.0, -1.0), 270.0)],
    )
    def test_cardinal_bearings(self, target: tuple[float, float], expected: float) -> None:
        bearing = initial_bearing_deg(Point(0.0, 0.0), Point(*target))
        assert bearing == pytest.approx(expected, abs=1e-9)

    def test_destination_is_the_requested_distance_away(self) -> None:
        origin = Point(55.0, 12.0)
        moved = destination_point(origin, 37.0, 250.0)
        assert haversine_km(origin, moved) == pytest.approx(250.0, rel=1e-9)

    def test_destination_keeps_the_requested_bearing(self) -> None:
        origin = Point(10.0, 20.0)
        moved = destination_point(origin, 115.0, 80.0)
        assert initial_bearing_deg(origin, moved) == pytest.approx(115.0, abs=1e-6)

    def test_moving_east_across_the_dateline_wraps_the_longitude(self) -> None:
        moved = destination_point(Point(0.0, 179.0), 90.0, 300.0)
        assert moved.lon < 0.0
        assert -180.0 <= moved.lon <= 180.0

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0.0, 0.0),
            (180.0, -180.0),
            (-180.0, -180.0),
            (190.0, -170.0),
            (-190.0, 170.0),
            (540.0, -180.0),
        ],
    )
    def test_longitude_folding(self, raw: float, expected: float) -> None:
        assert normalise_longitude(raw) == pytest.approx(expected)


class TestImpliedSpeed:
    """The input to the spoof detector."""

    def test_one_nautical_mile_in_one_hour_is_one_knot(self) -> None:
        origin = Point(0.0, 0.0)
        moved = destination_point(origin, 90.0, NM_IN_KM)
        assert implied_speed_knots(origin, moved, 3600.0) == pytest.approx(1.0, rel=1e-6)

    @pytest.mark.parametrize("delta", [0.0, -1.0, -3600.0])
    def test_non_positive_elapsed_time_yields_no_speed(self, delta: float) -> None:
        # Returning None rather than infinity keeps the spoof detector from flagging two reports
        # that share a timestamp, which is a receiver artefact and not a teleporting vessel.
        assert implied_speed_knots(Point(0.0, 0.0), Point(1.0, 1.0), delta) is None

    def test_a_stationary_vessel_implies_zero_speed(self) -> None:
        point = Point(35.0, 25.0)
        assert implied_speed_knots(point, point, 60.0) == 0.0


class TestCells:
    """H3 wrappers."""

    def test_cell_resolution_round_trips(self) -> None:
        for resolution in (H3_RES_COVERAGE, H3_RES_ZONE, H3_RES_STS, H3_RES_PORT):
            assert cell_resolution(cell_of(1.26, 103.84, resolution)) == resolution

    def test_cell_centre_is_inside_its_own_cell(self) -> None:
        cell = cell_of(51.92, 4.48, H3_RES_STS)
        centre = cell_centre(cell)
        assert centre.cell(H3_RES_STS) == cell

    def test_finer_resolutions_have_smaller_cells(self) -> None:
        areas = [cell_area_km2(cell_of(0.0, 0.0, resolution)) for resolution in (5, 6, 7, 8)]
        assert areas == sorted(areas, reverse=True)

    @pytest.mark.parametrize(("k", "expected"), [(0, 1), (1, 7), (2, 19), (3, 37)])
    def test_neighbour_counts_are_the_hexagonal_series(self, k: int, expected: int) -> None:
        cell = cell_of(55.0, 12.0, H3_RES_STS)
        ring = neighbours(cell, k)
        assert len(ring) == expected
        assert cell in ring


class TestPolygonCells:
    """Tessellation, including the dateline."""

    def test_every_returned_cell_is_at_the_requested_resolution(self) -> None:
        cells = polygon_cells(DANISH_BOX, H3_RES_ZONE)
        assert cells
        assert {cell_resolution(cell) for cell in cells} == {H3_RES_ZONE}

    def test_every_returned_cell_has_its_centre_inside_the_polygon(self) -> None:
        # This is the property the zone and port indexes rely on: H3 returns cells by centre
        # containment, which is why the indexes have to be dilated before they can be trusted.
        for cell in polygon_cells(DANISH_BOX, H3_RES_ZONE):
            assert point_in_polygon(cell_centre(cell), DANISH_BOX)

    def test_an_open_ring_and_a_closed_ring_tessellate_identically(self) -> None:
        closed = [*DANISH_BOX, DANISH_BOX[0]]
        assert polygon_cells(DANISH_BOX, H3_RES_ZONE) == polygon_cells(closed, H3_RES_ZONE)

    def test_a_hole_is_excluded(self) -> None:
        hole = [(55.8, 11.8), (55.8, 12.2), (56.2, 12.2), (56.2, 11.8)]
        whole = polygon_cells(DANISH_BOX, H3_RES_PORT)
        holed = polygon_cells(DANISH_BOX, H3_RES_PORT, holes=[hole])
        assert holed < whole
        assert cell_of(56.0, 12.0, H3_RES_PORT) in whole
        assert cell_of(56.0, 12.0, H3_RES_PORT) not in holed

    def test_a_degenerate_ring_is_refused(self) -> None:
        with pytest.raises(ValueError, match="three distinct vertices"):
            polygon_cells([(1.0, 1.0), (2.0, 2.0)], H3_RES_ZONE)

    def test_a_repeated_vertex_does_not_make_a_polygon(self) -> None:
        with pytest.raises(ValueError, match="three distinct vertices"):
            polygon_cells([(1.0, 1.0), (1.0, 1.0)], H3_RES_ZONE)


class TestPointInPolygon:
    """Ray casting, edges and the antimeridian."""

    def test_an_interior_point_is_inside(self) -> None:
        assert point_in_polygon(Point(56.0, 12.0), DANISH_BOX)

    @pytest.mark.parametrize("point", [(54.0, 12.0), (58.0, 12.0), (56.0, 9.0), (56.0, 15.0)])
    def test_exterior_points_are_outside(self, point: tuple[float, float]) -> None:
        assert not point_in_polygon(Point(*point), DANISH_BOX)

    def test_a_point_on_an_edge_counts_as_inside(self) -> None:
        # A vessel exactly on a zone boundary must be reported in the zone rather than disappear
        # into the gap between two adjacent zones.
        assert point_in_polygon(Point(55.0, 12.0), DANISH_BOX)

    def test_a_vertex_counts_as_inside(self) -> None:
        assert point_in_polygon(Point(55.0, 11.0), DANISH_BOX)

    def test_a_degenerate_ring_contains_nothing(self) -> None:
        assert not point_in_polygon(Point(1.0, 1.0), [(1.0, 1.0), (2.0, 2.0)])

    @pytest.mark.parametrize("lon", [170.5, 175.0, 179.9, -179.9, -175.0, -170.5])
    def test_a_dateline_box_contains_both_sides(self, lon: float) -> None:
        assert point_in_polygon(Point(57.0, lon), DATELINE_BOX)

    @pytest.mark.parametrize("lon", [160.0, 0.0, -160.0, 100.0])
    def test_a_dateline_box_excludes_the_long_way_round(self, lon: float) -> None:
        # The failure this guards against is the polygon inverting: without unwrapping, the box
        # would appear to cover every longitude except the ten degrees it actually spans.
        assert not point_in_polygon(Point(57.0, lon), DATELINE_BOX)

    def test_a_dateline_box_still_respects_latitude(self) -> None:
        assert not point_in_polygon(Point(30.0, 175.0), DATELINE_BOX)

    def test_a_concave_polygon_excludes_its_notch(self) -> None:
        # An L-shaped ring: the point in the missing corner must be outside.
        ell = [(0.0, 0.0), (0.0, 4.0), (2.0, 4.0), (2.0, 2.0), (4.0, 2.0), (4.0, 0.0)]
        assert point_in_polygon(Point(1.0, 1.0), ell)
        assert not point_in_polygon(Point(3.0, 3.0), ell)


class TestBoundingBoxAndCircle:
    """Helpers used by map layers and the port radii."""

    def test_bounding_box_of_a_ring(self) -> None:
        assert bounding_box(DANISH_BOX) == (55.0, 11.0, 57.0, 13.0)

    def test_an_empty_ring_has_no_bounding_box(self) -> None:
        with pytest.raises(ValueError, match="empty polygon"):
            bounding_box([])

    def test_a_circle_has_the_requested_number_of_vertices(self) -> None:
        ring = circle_polygon(Point(25.13, 56.33), 8.0, vertices=12)
        assert len(ring) == 12

    def test_every_circle_vertex_is_at_the_requested_radius(self) -> None:
        centre = Point(-33.02, 17.95)
        for lat, lon in circle_polygon(centre, 15.0, vertices=16):
            assert haversine_km(centre, Point(lat, lon)) == pytest.approx(15.0, rel=1e-9)

    def test_a_circle_is_deterministic(self) -> None:
        first = circle_polygon(Point(1.0, 2.0), 3.0)
        second = circle_polygon(Point(1.0, 2.0), 3.0)
        assert first == second

    def test_the_centre_is_inside_its_own_circle(self) -> None:
        centre = Point(60.34, 28.69)
        assert point_in_polygon(centre, circle_polygon(centre, 8.0, vertices=36))

    @pytest.mark.parametrize("radius", [0.0, -1.0])
    def test_a_non_positive_radius_is_refused(self, radius: float) -> None:
        with pytest.raises(ValueError, match="radius must be positive"):
            circle_polygon(Point(0.0, 0.0), radius)

    def test_too_few_vertices_is_refused(self) -> None:
        with pytest.raises(ValueError, match="at least three vertices"):
            circle_polygon(Point(0.0, 0.0), 1.0, vertices=2)

    def test_a_circle_crossing_the_dateline_stays_in_range(self) -> None:
        ring = circle_polygon(Point(57.0, 179.8), 60.0, vertices=24)
        assert all(-180.0 <= lon <= 180.0 for _, lon in ring)
        assert any(lon < 0 for _, lon in ring)
