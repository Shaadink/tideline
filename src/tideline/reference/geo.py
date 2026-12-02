"""Geometry and H3 helpers (feature D4).

Everything spatial in TIDELINE goes through this module, for three reasons:

1. **H3 resolution is a contract, not a preference.** The STS detector keys on resolution 7 with
   a ``k_ring(1)`` neighbourhood (architecture rule, detector parameters). Resolutions are named
   constants here so a detector cannot quietly use a different one and stop matching the
   Databricks implementation.
2. **Distance has one definition.** Haversine on a sphere of radius 6371.0088 km (the IUGG mean
   earth radius). Mixing great-circle and planar distance is how a 500 m STS threshold becomes
   600 m at high latitude.
3. **Point-in-polygon has one implementation.** A ray-casting test with explicit antimeridian
   handling, because a zone that crosses 180 degrees longitude (the Bering Strait, the Pacific
   chokepoints) silently inverts under naive implementations.

No dependency on shapely: the geometry needed is small and keeping it pure Python means the
detectors run in the JVM-free suite (ADR 0003).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

import h3

#: IUGG mean earth radius, in kilometres.
EARTH_RADIUS_KM: Final[float] = 6371.0088

#: Resolution used for ship-to-ship rendezvous bucketing (edge length roughly 1.2 km).
H3_RES_STS: Final[int] = 7

#: Resolution used for port and anchorage membership (edge length roughly 460 m).
H3_RES_PORT: Final[int] = 8

#: Resolution used for broad zone and corridor membership (edge length roughly 3.2 km).
H3_RES_ZONE: Final[int] = 6

#: Resolution used for coarse coverage and heat maps (edge length roughly 8.5 km).
H3_RES_COVERAGE: Final[int] = 5

#: One nautical mile in kilometres.
NM_IN_KM: Final[float] = 1.852


@dataclass(frozen=True, slots=True)
class Point:
    """A position in degrees. Latitude first, as every TIDELINE interface does."""

    lat: float
    lon: float

    def __post_init__(self) -> None:
        if not -90.0 <= self.lat <= 90.0:
            raise ValueError(f"latitude out of range: {self.lat}")
        if not -180.0 <= self.lon <= 180.0:
            raise ValueError(f"longitude out of range: {self.lon}")

    def cell(self, resolution: int = H3_RES_STS) -> str:
        """Return the H3 cell containing this point at *resolution*."""
        return str(h3.latlng_to_cell(self.lat, self.lon, resolution))

    def as_tuple(self) -> tuple[float, float]:
        """Return ``(lat, lon)``."""
        return (self.lat, self.lon)


def haversine_km(first: Point, second: Point) -> float:
    """Return the great-circle distance between two points in kilometres."""
    lat1, lon1 = math.radians(first.lat), math.radians(first.lon)
    lat2, lon2 = math.radians(second.lat), math.radians(second.lon)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, a)))


def haversine_m(first: Point, second: Point) -> float:
    """Return the great-circle distance between two points in metres."""
    return haversine_km(first, second) * 1000.0


def haversine_nm(first: Point, second: Point) -> float:
    """Return the great-circle distance between two points in nautical miles."""
    return haversine_km(first, second) / NM_IN_KM


def initial_bearing_deg(first: Point, second: Point) -> float:
    """Return the initial great-circle bearing from *first* to *second*, in degrees (0-360)."""
    lat1, lat2 = math.radians(first.lat), math.radians(second.lat)
    dlon = math.radians(second.lon - first.lon)
    x = math.sin(dlon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def destination_point(origin: Point, bearing_deg: float, distance_km: float) -> Point:
    """Return the point *distance_km* from *origin* along *bearing_deg*.

    Used by the chaos generator and the demo seeder to lay out deterministic tracks.
    """
    angular = distance_km / EARTH_RADIUS_KM
    bearing = math.radians(bearing_deg)
    lat1, lon1 = math.radians(origin.lat), math.radians(origin.lon)
    lat2 = math.asin(
        math.sin(lat1) * math.cos(angular) + math.cos(lat1) * math.sin(angular) * math.cos(bearing)
    )
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(angular) * math.cos(lat1),
        math.cos(angular) - math.sin(lat1) * math.sin(lat2),
    )
    return Point(math.degrees(lat2), normalise_longitude(math.degrees(lon2)))


def normalise_longitude(lon: float) -> float:
    """Fold a longitude into the range [-180, 180)."""
    folded = (lon + 180.0) % 360.0 - 180.0
    return -180.0 if folded == 180.0 else folded


def implied_speed_knots(first: Point, second: Point, delta_seconds: float) -> float | None:
    """Return the speed implied by moving between two points, in knots.

    Returns None when *delta_seconds* is not positive: the spoof detector must not divide by zero
    or infer infinite speed from two reports with the same timestamp.
    """
    if delta_seconds <= 0:
        return None
    hours = delta_seconds / 3600.0
    return haversine_nm(first, second) / hours


def cell_of(lat: float, lon: float, resolution: int = H3_RES_STS) -> str:
    """Return the H3 cell for a latitude and longitude."""
    return str(h3.latlng_to_cell(lat, lon, resolution))


def neighbours(cell: str, k: int = 1) -> frozenset[str]:
    """Return the cell and every cell within *k* rings of it.

    The STS detector uses ``k=1`` so two vessels in adjacent cells are still compared: a pair
    straddling a cell boundary is physically close but would never be compared if only exact cell
    equality were used.
    """
    return frozenset(str(item) for item in h3.grid_disk(cell, k))


def cell_centre(cell: str) -> Point:
    """Return the centre of an H3 cell."""
    lat, lon = h3.cell_to_latlng(cell)
    return Point(float(lat), float(lon))


def cell_resolution(cell: str) -> int:
    """Return the resolution of an H3 cell."""
    return int(h3.get_resolution(cell))


def cell_area_km2(cell: str) -> float:
    """Return the area of an H3 cell in square kilometres."""
    return float(h3.cell_area(cell, unit="km^2"))


def polygon_cells(
    polygon: Sequence[tuple[float, float]],
    resolution: int,
    *,
    holes: Sequence[Sequence[tuple[float, float]]] = (),
) -> frozenset[str]:
    """Tessellate a polygon into H3 cells at *resolution*.

    Args:
        polygon: the outer ring as ``(lat, lon)`` pairs, open or closed.
        resolution: the H3 resolution.
        holes: optional inner rings to exclude.

    Raises:
        ValueError: if the ring has fewer than three distinct vertices.
    """
    ring = _closed_ring(polygon)
    if len(ring) < 4:
        raise ValueError("a polygon needs at least three distinct vertices")
    shape = h3.LatLngPoly(
        [(lat, lon) for lat, lon in ring],
        *[[(lat, lon) for lat, lon in _closed_ring(hole)] for hole in holes],
    )
    return frozenset(str(cell) for cell in h3.polygon_to_cells(shape, resolution))


def _closed_ring(polygon: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return the ring with its first vertex repeated at the end."""
    points = [(float(lat), float(lon)) for lat, lon in polygon]
    if not points:
        return []
    if points[0] != points[-1]:
        points.append(points[0])
    return points


def point_in_polygon(point: Point, polygon: Sequence[tuple[float, float]]) -> bool:
    """Return True when *point* lies inside *polygon* (ray casting, antimeridian aware).

    Longitudes are unwrapped relative to the polygon's own span before testing, so a zone that
    crosses 180 degrees is handled instead of silently inverting. Points exactly on an edge count
    as inside: a vessel on a zone boundary should be reported in the zone rather than fall through
    a crack between adjacent zones.
    """
    ring = _closed_ring(polygon)
    if len(ring) < 4:
        return False

    lons = [lon for _, lon in ring]
    crosses_antimeridian = max(lons) - min(lons) > 180.0

    def unwrap(lon: float) -> float:
        if crosses_antimeridian and lon < 0:
            return lon + 360.0
        return lon

    px = unwrap(point.lon)
    py = point.lat

    inside = False
    for index in range(len(ring) - 1):
        y1, x1 = ring[index][0], unwrap(ring[index][1])
        y2, x2 = ring[index + 1][0], unwrap(ring[index + 1][1])

        # On-edge test (collinear and within the segment's bounding box).
        cross = (x2 - x1) * (py - y1) - (y2 - y1) * (px - x1)
        if (
            abs(cross) < 1e-12
            and min(x1, x2) - 1e-12 <= px <= max(x1, x2) + 1e-12
            and (min(y1, y2) - 1e-12 <= py <= max(y1, y2) + 1e-12)
        ):
            return True

        if (y1 > py) != (y2 > py):
            x_at = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_at:
                inside = not inside
    return inside


def bounding_box(polygon: Iterable[tuple[float, float]]) -> tuple[float, float, float, float]:
    """Return ``(min_lat, min_lon, max_lat, max_lon)`` for a ring."""
    points = list(polygon)
    if not points:
        raise ValueError("an empty polygon has no bounding box")
    lats = [lat for lat, _ in points]
    lons = [lon for _, lon in points]
    return (min(lats), min(lons), max(lats), max(lons))


def circle_polygon(
    centre: Point, radius_km: float, *, vertices: int = 24
) -> list[tuple[float, float]]:
    """Return a polygon approximating a circle, for anchorages and alert radii.

    Deterministic: the same centre and radius always produce the same ring, so a tessellation can
    be compared across runs.
    """
    if radius_km <= 0:
        raise ValueError("radius must be positive")
    if vertices < 3:
        raise ValueError("a circle approximation needs at least three vertices")
    step = 360.0 / vertices
    return [
        destination_point(centre, index * step, radius_km).as_tuple() for index in range(vertices)
    ]
