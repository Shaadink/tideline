"""Maritime zones pre-tessellated into H3 cells (feature D4).

A zone is a polygon with an operational meaning. The one that matters most is the **dark-gap
threshold**: the AIS silence a vessel may show inside the zone before the dark-gap detector fires.
Two hours in the Black Sea is a finding; two hours in the Barents Sea is terrestrial receiver
coverage running out. A single global threshold would make the detector either deaf or unusable,
so the threshold lives on the geography.

Three design points:

1. **Tessellation is pre-computed, membership is exact.** Zones are published at
   :data:`~tideline.reference.geo.H3_RES_ZONE` for cheap joins in Spark, and indexed for lookup at
   the coarser :data:`ZONE_INDEX_RESOLUTION`; membership is then decided by ray casting against the
   real polygon. The index is dilated by one ring so a point inside the polygon can never be missed
   because its cell's centre fell outside, and the exact test removes the extra candidates.
2. **The antimeridian is handled, not avoided.** H3 cannot tessellate a ring whose longitudes jump
   from 170 to -170: it would wrap the long way round the planet and return most of the globe. Such
   a ring is therefore split at 180 degrees into two rings before tessellation
   (:func:`split_at_antimeridian`). The bundled dataset deliberately contains one zone that spans
   the dateline so this path is exercised by the normal test suite rather than by a special case.
3. **These are not legal boundaries.** The bundled polygons are coarse, hand-drawn boxes for
   routing and risk context. An EEZ-labelled polygon here is an approximation and never a
   jurisdictional claim; :func:`load_geojson` reads the authoritative sets (Marine Regions, IHO
   sea areas) when an operator supplies them.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Final

import h3

from tideline.common.errors import ConfigError
from tideline.reference.geo import (
    H3_RES_ZONE,
    Point,
    bounding_box,
    point_in_polygon,
    polygon_cells,
)

#: The bundled dataset file.
ZONES_DATA_FILE: Final[str] = "zones.json"

#: Dark-gap threshold, in hours, where no zone applies: open sea with ordinary coverage.
OPEN_SEA_GAP_HOURS: Final[float] = 4.0

#: Dark-gap threshold, in hours, for a vessel that was moored or anchored when it fell silent.
MOORED_GAP_HOURS: Final[float] = 6.0

#: Resolution of the candidate index. Deliberately coarser than :data:`H3_RES_ZONE`, which is the
#: resolution zones are *published* at: a zone like the South China Sea is tens of thousands of
#: resolution-6 cells, and indexing at that resolution made building the registry take seconds for
#: no gain. Membership is decided by the exact polygon test either way, so the index only has to be
#: a cheap superset. Resolution 4 cells are roughly 22 km across.
ZONE_INDEX_RESOLUTION: Final[int] = 4

#: Rings of dilation applied to the candidate index: one index cell is wider than the largest
#: distance by which a contained point's cell centre can fall outside the polygon.
INDEX_DILATION_RINGS: Final[int] = 1

#: Where the authoritative boundary sets come from. Loading is an operator action.
BOUNDARY_DATASET_URLS: Final[Mapping[str, str]] = {
    "marine_regions_eez": "https://www.marineregions.org/downloads.php",
    "natural_earth": "https://www.naturalearthdata.com/downloads/",
}


class ZoneKind(StrEnum):
    """What kind of zone a polygon is."""

    RISK_CORRIDOR = "RISK_CORRIDOR"
    CHOKEPOINT = "CHOKEPOINT"
    SEA_AREA = "SEA_AREA"
    EEZ = "EEZ"
    CUSTOM = "CUSTOM"

    @property
    def is_elevated_risk(self) -> bool:
        """True for zones where behaviour is read more strictly."""
        return self in (ZoneKind.RISK_CORRIDOR, ZoneKind.CHOKEPOINT)


@dataclass(frozen=True, slots=True)
class Zone:
    """A named polygon with the dark-gap threshold that applies inside it."""

    zone_id: str
    name: str
    kind: ZoneKind
    dark_gap_hours: float
    ring: tuple[tuple[float, float], ...]
    note: str | None = None

    def __post_init__(self) -> None:
        if not self.zone_id or self.zone_id != self.zone_id.strip().lower():
            raise ValueError(f"zone_id must be lower case without padding: {self.zone_id!r}")
        if self.dark_gap_hours <= 0:
            raise ValueError(f"dark_gap_hours must be positive: {self.dark_gap_hours}")
        distinct = {(round(lat, 9), round(lon, 9)) for lat, lon in self.ring}
        if len(distinct) < 3:
            raise ValueError(f"zone {self.zone_id} needs at least three distinct vertices")
        for lat, lon in self.ring:
            Point(lat, lon)

    @property
    def crosses_antimeridian(self) -> bool:
        """True when the ring spans the 180th meridian."""
        lons = [lon for _, lon in self.ring]
        return max(lons) - min(lons) > 180.0

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        """Return ``(min_lat, min_lon, max_lat, max_lon)``.

        For a zone that crosses the antimeridian the longitude pair is the reported extent of the
        vertices, which is wide rather than wrong: callers that need a drawable box use
        :meth:`rings`.
        """
        return bounding_box(self.ring)

    def rings(self) -> tuple[tuple[tuple[float, float], ...], ...]:
        """Return the ring, split at 180 degrees when it spans the dateline."""
        if not self.crosses_antimeridian:
            return (self.ring,)
        return split_at_antimeridian(self.ring)

    def contains(self, point: Point) -> bool:
        """True when *point* lies inside the zone (boundary counts as inside)."""
        return point_in_polygon(point, self.ring)

    def cells(self, resolution: int = H3_RES_ZONE) -> frozenset[str]:
        """Tessellate the zone into H3 cells at *resolution*."""
        found: set[str] = set()
        for ring in self.rings():
            found.update(polygon_cells(ring, resolution))
        return frozenset(found)

    def to_row(self) -> dict[str, Any]:
        """Return the Delta/Postgres row form, with the ring as GeoJSON-order coordinates."""
        return {
            "zone_id": self.zone_id,
            "name": self.name,
            "kind": str(self.kind),
            "dark_gap_hours": self.dark_gap_hours,
            "crosses_antimeridian": self.crosses_antimeridian,
            # GeoJSON order is [lon, lat]; the swap happens here and nowhere else.
            "ring": [[lon, lat] for lat, lon in self.ring],
            "note": self.note,
        }


def split_at_antimeridian(
    ring: Sequence[tuple[float, float]],
) -> tuple[tuple[tuple[float, float], ...], ...]:
    """Split a ring that spans 180 degrees longitude into two rings, one each side.

    The ring's negative longitudes are first unwrapped to the 180-360 range so the polygon is
    continuous, then it is clipped twice with the Sutherland-Hodgman algorithm: once to
    ``lon <= 180`` and once to ``lon >= 180``, with the second half folded back into negative
    longitudes. Each half is returned only if it has area.

    The clip region is a half-plane, which Sutherland-Hodgman handles exactly for a convex subject
    polygon. A concave subject that re-crosses the meridian can gain a zero-width seam edge along
    180 degrees; that changes the ring's vertex list but not which points are inside it, and the
    bundled zones are convex boxes. Membership never depends on this function:
    :meth:`Zone.contains` tests the original ring.

    Raises:
        ValueError: if the ring does not span the antimeridian, since silently returning it
            unchanged would hide a caller's mistake.
    """
    points = [(float(lat), float(lon)) for lat, lon in ring]
    lons = [lon for _, lon in points]
    if max(lons) - min(lons) <= 180.0:
        raise ValueError("ring does not span the antimeridian")

    unwrapped = [(lat, lon + 360.0 if lon < 0 else lon) for lat, lon in points]

    west = _clip_longitude(unwrapped, limit=180.0, keep_below=True)
    east = _clip_longitude(unwrapped, limit=180.0, keep_below=False)

    halves: list[tuple[tuple[float, float], ...]] = []
    if len(west) >= 3:
        # Already in [-180, 180]. The seam vertices sit at exactly +180, which is kept rather than
        # folded to -180: folding it would turn a ten-degree half into one spanning the globe.
        halves.append(tuple((lat, lon) for lat, lon in west))
    if len(east) >= 3:
        # In [180, 360): shifting by a full turn puts the eastern half back in negative longitudes.
        halves.append(tuple((lat, lon - 360.0) for lat, lon in east))
    if not halves:  # pragma: no cover - a spanning ring always yields at least one half
        raise ValueError("splitting the ring produced no usable half")
    return tuple(halves)


def _clip_longitude(
    ring: Sequence[tuple[float, float]], *, limit: float, keep_below: bool
) -> list[tuple[float, float]]:
    """Clip a ring to one side of a meridian (Sutherland-Hodgman against a half-plane)."""

    def inside(lon: float) -> bool:
        return lon <= limit if keep_below else lon >= limit

    output: list[tuple[float, float]] = []
    count = len(ring)
    for index in range(count):
        current_lat, current_lon = ring[index]
        previous_lat, previous_lon = ring[index - 1]
        current_in = inside(current_lon)
        previous_in = inside(previous_lon)
        if current_in != previous_in and current_lon != previous_lon:
            fraction = (limit - previous_lon) / (current_lon - previous_lon)
            output.append((previous_lat + fraction * (current_lat - previous_lat), limit))
        if current_in:
            output.append((current_lat, current_lon))
    return output


def _zone_from_mapping(raw: Mapping[str, Any]) -> Zone:
    """Build a :class:`Zone` from one bundled record.

    Raises:
        ConfigError: if a required field is missing or malformed.
    """
    try:
        return Zone(
            zone_id=str(raw["zone_id"]).strip().lower(),
            name=str(raw["name"]).strip(),
            kind=ZoneKind(str(raw["kind"])),
            dark_gap_hours=float(raw["dark_gap_hours"]),
            ring=tuple((float(lat), float(lon)) for lat, lon in raw["ring"]),
            note=(str(raw["note"]) if raw.get("note") else None),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError("invalid zone record", zone=raw.get("zone_id"), cause=str(exc)) from exc


def load_bundled_zones() -> tuple[Zone, ...]:
    """Read the bundled zone presets.

    Raises:
        ConfigError: if the bundled file is missing or empty.
    """
    try:
        text = (
            resources.files("tideline.reference.data").joinpath(ZONES_DATA_FILE).read_text("utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError) as exc:  # pragma: no cover - packaging error
        raise ConfigError("bundled zones dataset is missing", file=ZONES_DATA_FILE) from exc
    document = json.loads(text)
    zones = [_zone_from_mapping(raw) for raw in document.get("zones", [])]
    if not zones:
        raise ConfigError("bundled zones dataset is empty", file=ZONES_DATA_FILE)
    return tuple(zones)


def load_geojson(
    path: str | Path,
    *,
    kind: ZoneKind = ZoneKind.EEZ,
    dark_gap_hours: float = OPEN_SEA_GAP_HOURS,
    id_property: str = "ISO_SOV1",
    name_property: str = "GEONAME",
) -> tuple[Zone, ...]:
    """Read zones from a GeoJSON FeatureCollection, such as the Marine Regions EEZ download.

    Polygon and MultiPolygon geometries are both accepted; a MultiPolygon becomes one zone per
    part, suffixed ``-1``, ``-2`` and so on, because a zone with a single ring is what the index
    and the detectors are defined over. Interior rings are dropped: an EEZ hole changes the area
    by less than the polygons' own precision, and keeping them would make membership ambiguous for
    no operational gain. Features without usable geometry are skipped.

    Raises:
        ConfigError: if the file cannot be read or is not a feature collection.
    """
    file = Path(path)
    if not file.is_file():
        raise ConfigError("GeoJSON file not found", path=str(file))
    document = json.loads(file.read_text("utf-8"))
    features = document.get("features")
    if not isinstance(features, list):
        raise ConfigError("file is not a GeoJSON FeatureCollection", path=str(file))

    zones: list[Zone] = []
    seen: set[str] = set()
    for feature in features:
        properties = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}
        parts = _geojson_rings(geometry)
        if not parts:
            continue
        base = str(properties.get(id_property) or properties.get("id") or "zone").strip().lower()
        name = str(properties.get(name_property) or base).strip()
        for index, ring in enumerate(parts, start=1):
            zone_id = base if len(parts) == 1 else f"{base}-{index}"
            suffix = 1
            while zone_id in seen:
                suffix += 1
                zone_id = f"{base}-{index}-{suffix}"
            seen.add(zone_id)
            try:
                zones.append(
                    Zone(
                        zone_id=zone_id,
                        name=name,
                        kind=kind,
                        dark_gap_hours=dark_gap_hours,
                        ring=ring,
                    )
                )
            except ValueError:
                # A degenerate part (a sliver with fewer than three distinct vertices) is dropped
                # rather than failing the whole import: published boundary sets contain them.
                continue
    return tuple(zones)


def _geojson_rings(geometry: Mapping[str, Any]) -> list[tuple[tuple[float, float], ...]]:
    """Return the outer rings of a GeoJSON geometry as ``(lat, lon)`` tuples."""
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        return []
    outer: list[Any] = []
    if kind == "Polygon":
        outer = coordinates[:1]
    elif kind == "MultiPolygon":
        outer = [part[0] for part in coordinates if isinstance(part, list) and part]
    else:
        return []
    rings: list[tuple[tuple[float, float], ...]] = []
    for ring in outer:
        if not isinstance(ring, list):
            continue
        # GeoJSON order is [lon, lat]; the swap happens here and nowhere else.
        points = tuple(
            (float(pair[1]), float(pair[0]))
            for pair in ring
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        )
        if len(points) >= 3:
            rings.append(points)
    return rings


@dataclass(slots=True)
class ZoneRegistry:
    """Spatial lookup over a set of zones.

    Immutable once built, like :class:`~tideline.reference.ports.PortRegistry`, so the cached
    tessellation cannot drift from the polygons it was built from.
    """

    zones: tuple[Zone, ...]
    _by_id: dict[str, Zone] = field(init=False, repr=False)
    _index: dict[str, tuple[Zone, ...]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        by_id: dict[str, Zone] = {}
        for zone in self.zones:
            if zone.zone_id in by_id:
                raise ConfigError("duplicate zone_id in zone dataset", zone_id=zone.zone_id)
            by_id[zone.zone_id] = zone
        self._by_id = by_id
        self._index = _build_index(self.zones)

    def __len__(self) -> int:
        return len(self.zones)

    def __iter__(self) -> Iterator[Zone]:
        return iter(self.zones)

    def get(self, zone_id: str) -> Zone | None:
        """Return a zone by id, or None."""
        return self._by_id.get(zone_id.strip().lower())

    def require(self, zone_id: str) -> Zone:
        """Return a zone by id.

        Raises:
            KeyError: if no such zone exists.
        """
        zone = self.get(zone_id)
        if zone is None:
            raise KeyError(f"unknown zone: {zone_id}")
        return zone

    def candidates(self, point: Point) -> tuple[Zone, ...]:
        """Return the zones whose index cell covers *point*: a superset of those containing it."""
        return self._index.get(point.cell(ZONE_INDEX_RESOLUTION), ())

    def at(self, point: Point) -> tuple[Zone, ...]:
        """Return every zone containing *point*, strictest dark-gap threshold first.

        Zones overlap on purpose — the Singapore Strait sits inside the Malacca approaches, which
        sit inside the South China Sea — and the ordering means a caller that takes the first
        element gets the most conservative threshold without having to know the hierarchy.
        """
        inside = [zone for zone in self.candidates(point) if zone.contains(point)]
        return tuple(sorted(inside, key=lambda zone: (zone.dark_gap_hours, zone.zone_id)))

    def contains(self, point: Point) -> bool:
        """True when *point* lies in any zone."""
        return bool(self.at(point))

    def zone_ids_at(self, point: Point) -> tuple[str, ...]:
        """Return the ids of the zones containing *point*, strictest first.

        This is what rides on a Silver row: ids, not polygons.
        """
        return tuple(zone.zone_id for zone in self.at(point))

    def dark_gap_hours(self, point: Point, *, moored: bool = False) -> float:
        """Return the dark-gap threshold that applies at *point*, in hours.

        A vessel that was moored or anchored when it fell silent gets
        :data:`MOORED_GAP_HOURS`, whatever zone it sits in: alongside in a risk corridor, silence
        is explained by the mooring, and treating it as evasion would bury the real findings under
        every berthed ship in the Black Sea. Otherwise the strictest containing zone wins, and
        with no zone the threshold is :data:`OPEN_SEA_GAP_HOURS`.
        """
        if moored:
            return MOORED_GAP_HOURS
        zones = self.at(point)
        if not zones:
            return OPEN_SEA_GAP_HOURS
        return zones[0].dark_gap_hours

    def elevated_risk_at(self, point: Point) -> tuple[Zone, ...]:
        """Return the risk corridors and chokepoints containing *point*."""
        return tuple(zone for zone in self.at(point) if zone.kind.is_elevated_risk)

    def of_kind(self, kind: ZoneKind) -> tuple[Zone, ...]:
        """Return every zone of one kind."""
        return tuple(zone for zone in self.zones if zone.kind is kind)

    def cells_for(self, zone_id: str, resolution: int = H3_RES_ZONE) -> frozenset[str]:
        """Return the tessellation of one zone.

        Raises:
            KeyError: if no such zone exists.
        """
        return self.require(zone_id).cells(resolution)

    def extend(self, extra: Iterable[Zone], *, replace: bool = True) -> ZoneRegistry:
        """Return a new registry with *extra* merged in."""
        merged: dict[str, Zone] = {zone.zone_id: zone for zone in self.zones}
        for zone in extra:
            if replace or zone.zone_id not in merged:
                merged[zone.zone_id] = zone
        return ZoneRegistry(tuple(merged[key] for key in sorted(merged)))

    def to_rows(self) -> list[dict[str, Any]]:
        """Return every zone as a row, sorted by id."""
        return [zone.to_row() for zone in sorted(self.zones, key=lambda zone: zone.zone_id)]

    def cell_assignments(self, resolution: int = H3_RES_ZONE) -> dict[str, tuple[str, ...]]:
        """Return a cell-to-zone-ids map for the whole registry.

        This is the artefact published to Delta and Unity Catalog: joining a position's cell
        against a table is cheaper than evaluating polygons per row in Spark, and it keeps the
        local and Databricks implementations on one definition of zone membership.
        """
        assignments: dict[str, list[str]] = {}
        for zone in self.zones:
            for cell in zone.cells(resolution):
                assignments.setdefault(cell, []).append(zone.zone_id)
        return {cell: tuple(sorted(ids)) for cell, ids in sorted(assignments.items())}


def _build_index(zones: Sequence[Zone]) -> dict[str, tuple[Zone, ...]]:
    """Build the coarse H3 candidate index, dilated so no contained point is missed."""
    index: dict[str, list[Zone]] = {}
    for zone in zones:
        cells = set(zone.cells(ZONE_INDEX_RESOLUTION))
        for lat, lon in zone.ring:
            cells.add(Point(lat, lon).cell(ZONE_INDEX_RESOLUTION))
        dilated: set[str] = set()
        for cell in cells:
            dilated.update(str(item) for item in h3.grid_disk(cell, INDEX_DILATION_RINGS))
        for cell in dilated:
            index.setdefault(cell, []).append(zone)
    return {cell: tuple(found) for cell, found in index.items()}


@lru_cache(maxsize=1)
def zone_registry() -> ZoneRegistry:
    """Return the shared registry over the bundled zone presets."""
    return ZoneRegistry(load_bundled_zones())


def clear_zone_cache() -> None:
    """Forget the cached registry. For tests and for operators who load authoritative boundaries."""
    zone_registry.cache_clear()
