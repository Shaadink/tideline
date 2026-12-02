"""Ports, terminals and anchorages (feature D4).

A port is not a point. A vessel alongside in Rotterdam can be 12 km from the coordinate UN/LOCODE
publishes for it, and the Fujairah offshore anchorage is tens of kilometres across. So every entry
here carries a **radius**, membership is a distance test against that radius, and the point in the
dataset is only a centroid.

Three things in TIDELINE depend on this module:

* **Port calls** (feature I6) — an arrival is entry into a port's radius with a low speed; a
  departure is exit. Without a radius the detector would fire on every vessel that passed the
  publisher's coordinate.
* **Loitering** (feature I8) — slow steaming for hours is suspicious *outside* an anchorage and
  entirely normal inside one, so :meth:`PortRegistry.anchorage_at` is a suppression test, not a
  decoration. A loiter detector without it would report the whole of Fujairah every day.
* **Zone context** — the risk score needs to know a vessel is in a port at all.

Lookup is a coarse H3 index at :data:`~tideline.reference.geo.H3_RES_ZONE` for candidates, then an
exact haversine test. The index is dilated by two rings so a point inside a radius can never be
missed because its cell's centre fell outside the circle; the exact test then removes the extra
candidates the dilation let in. Approximation in the index is free, approximation in the answer is
not.

The bundled dataset in ``data/ports.json`` is a curated subset of UN/LOCODE and the NGA World Port
Index, transcribed from those public sources. It exists so the product works offline and so tests
are deterministic. It is not the full register: :func:`load_unlocode_csv` and
:func:`load_wpi_geojson` read the complete downloads when an operator supplies them, and
:func:`PortRegistry.extend` merges them in.
"""

from __future__ import annotations

import csv
import json
import math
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
    H3_RES_PORT,
    H3_RES_ZONE,
    Point,
    circle_polygon,
    haversine_km,
    polygon_cells,
)

#: The bundled dataset file, inside the package so it ships with the wheel.
PORTS_DATA_FILE: Final[str] = "ports.json"

#: Rings of dilation applied to the coarse candidate index. Two rings of resolution-6 cells is
#: roughly 13 km of slack, comfortably more than one cell's width, which is the largest distance
#: by which a contained point's cell centre can fall outside the circle.
INDEX_DILATION_RINGS: Final[int] = 2

#: Where the full registers come from. Downloading is an operator action, not something the
#: library does on import: a library that reaches for the network at import time is untestable.
FULL_DATASET_URLS: Final[Mapping[str, str]] = {
    "unlocode": "https://unece.org/trade/cefact/unlocode-code-list-country-and-territory",
    "wpi": "https://msi.nga.mil/Publications/WPI",
}


class PortKind(StrEnum):
    """What kind of place an entry is.

    The distinction matters to detectors, not just to labels: ``ANCHORAGE`` suppresses loitering
    alerts, ``PORT`` and ``TERMINAL`` generate port calls.
    """

    PORT = "PORT"
    TERMINAL = "TERMINAL"
    ANCHORAGE = "ANCHORAGE"

    @property
    def is_anchorage(self) -> bool:
        """True when loitering inside this place is routine."""
        return self is PortKind.ANCHORAGE

    @property
    def generates_port_calls(self) -> bool:
        """True when entering this place is an arrival worth recording."""
        return self in (PortKind.PORT, PortKind.TERMINAL)


@dataclass(frozen=True, slots=True)
class Port:
    """A port, terminal or anchorage with the radius that defines its extent."""

    locode: str
    name: str
    country: str
    lat: float
    lon: float
    kind: PortKind
    radius_km: float
    source: str
    note: str | None = None

    def __post_init__(self) -> None:
        if len(self.locode) != 5 or not self.locode.isalnum() or self.locode != self.locode.upper():
            raise ValueError(
                f"locode must be five upper-case alphanumeric characters: {self.locode!r}"
            )
        if len(self.country) != 2 or self.country != self.country.upper():
            raise ValueError(f"country must be a two-letter upper-case code: {self.country!r}")
        if not self.locode.startswith(self.country):
            raise ValueError(f"locode {self.locode} does not start with country {self.country}")
        if self.radius_km <= 0:
            raise ValueError(f"radius must be positive: {self.radius_km}")
        # Validates the coordinates by construction.
        Point(self.lat, self.lon)

    @property
    def point(self) -> Point:
        """The centroid."""
        return Point(self.lat, self.lon)

    def contains(self, point: Point) -> bool:
        """True when *point* is within this place's radius."""
        return haversine_km(self.point, point) <= self.radius_km

    def distance_km(self, point: Point) -> float:
        """Great-circle distance from the centroid to *point*."""
        return haversine_km(self.point, point)

    def boundary(self, *, vertices: int = 24) -> list[tuple[float, float]]:
        """Return the circular boundary as a ring, for map layers and evidence packs."""
        return circle_polygon(self.point, self.radius_km, vertices=vertices)

    def cells(self, resolution: int = H3_RES_PORT) -> frozenset[str]:
        """Tessellate this place into H3 cells.

        Used to publish port footprints to the map and to Databricks, where a cell set joins more
        cheaply than a distance predicate. The centre cell is always included, so a radius smaller
        than one cell still yields a non-empty set.
        """
        cells = set(polygon_cells(self.boundary(vertices=48), resolution))
        cells.add(self.point.cell(resolution))
        return frozenset(cells)

    def to_row(self) -> dict[str, Any]:
        """Return the Delta/Postgres row form."""
        return {
            "locode": self.locode,
            "name": self.name,
            "country": self.country,
            "lat": self.lat,
            "lon": self.lon,
            "kind": str(self.kind),
            "radius_km": self.radius_km,
            "source": self.source,
            "note": self.note,
            "h3_port": self.point.cell(H3_RES_PORT),
        }


@dataclass(frozen=True, slots=True)
class PortProximity:
    """A place and how far a point is from its centroid."""

    port: Port
    distance_km: float

    @property
    def inside(self) -> bool:
        """True when the point is within the place's radius."""
        return self.distance_km <= self.port.radius_km


def _port_from_mapping(raw: Mapping[str, Any], *, default_kind: PortKind) -> Port:
    """Build a :class:`Port` from one bundled record.

    Raises:
        ConfigError: if a required field is missing or malformed.
    """
    try:
        return Port(
            locode=str(raw["locode"]).strip().upper(),
            name=str(raw["name"]).strip(),
            country=str(raw["country"]).strip().upper(),
            lat=float(raw["lat"]),
            lon=float(raw["lon"]),
            kind=PortKind(str(raw.get("kind", default_kind))),
            radius_km=float(raw["radius_km"]),
            source=str(raw.get("source", "wpi")),
            note=(str(raw["note"]) if raw.get("note") else None),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError("invalid port record", record=dict(raw), cause=str(exc)) from exc


def load_bundled_ports() -> tuple[Port, ...]:
    """Read the bundled ports and anchorages.

    Raises:
        ConfigError: if the bundled file is missing or malformed.
    """
    try:
        text = (
            resources.files("tideline.reference.data").joinpath(PORTS_DATA_FILE).read_text("utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError) as exc:  # pragma: no cover - packaging error
        raise ConfigError("bundled ports dataset is missing", file=PORTS_DATA_FILE) from exc
    document = json.loads(text)
    ports = [
        _port_from_mapping(raw, default_kind=PortKind.PORT) for raw in document.get("ports", [])
    ]
    ports.extend(
        _port_from_mapping(raw, default_kind=PortKind.ANCHORAGE)
        for raw in document.get("anchorages", [])
    )
    if not ports:
        raise ConfigError("bundled ports dataset is empty", file=PORTS_DATA_FILE)
    return tuple(ports)


def load_unlocode_csv(path: str | Path, *, default_radius_km: float = 6.0) -> tuple[Port, ...]:
    """Read the full UN/LOCODE code list.

    UN/LOCODE publishes coordinates as ``5950N 01045E`` degrees-and-minutes text, and most entries
    are inland places with no coordinate at all. Rows without a coordinate or without the port
    function flag ``1`` are skipped rather than guessed: a port whose position is invented would
    generate port calls that never happened.

    Args:
        path: the ``code-list.csv`` download.
        default_radius_km: radius assigned to entries, since UN/LOCODE publishes no extent.

    Raises:
        ConfigError: if the file cannot be read.
    """
    file = Path(path)
    if not file.is_file():
        raise ConfigError("UN/LOCODE file not found", path=str(file))
    ports: list[Port] = []
    with file.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            locode = f"{(row.get('Country') or '').strip()}{(row.get('Location') or '').strip()}"
            function = (row.get("Function") or "").strip()
            coordinates = (row.get("Coordinates") or "").strip()
            if len(locode) != 5 or "1" not in function or not coordinates:
                continue
            decoded = parse_unlocode_coordinates(coordinates)
            if decoded is None:
                continue
            lat, lon = decoded
            ports.append(
                Port(
                    locode=locode.upper(),
                    name=(row.get("NameWoDiacritics") or row.get("Name") or locode).strip(),
                    country=locode[:2].upper(),
                    lat=lat,
                    lon=lon,
                    kind=PortKind.PORT,
                    radius_km=default_radius_km,
                    source="unlocode",
                )
            )
    return tuple(ports)


def parse_unlocode_coordinates(text: str) -> tuple[float, float] | None:
    """Decode UN/LOCODE ``DDMMN DDDMME`` coordinate text into decimal degrees.

    Returns None when the text is not in that form, which is common enough in the published list
    that it is not an error.
    """
    parts = text.split()
    if len(parts) != 2:
        return None
    lat_text, lon_text = parts
    if len(lat_text) != 5 or len(lon_text) != 6:
        return None
    try:
        lat = int(lat_text[:2]) + int(lat_text[2:4]) / 60.0
        lon = int(lon_text[:3]) + int(lon_text[3:5]) / 60.0
    except ValueError:
        return None
    if lat_text[4] not in "NS" or lon_text[5] not in "EW":
        return None
    if lat_text[4] == "S":
        lat = -lat
    if lon_text[5] == "W":
        lon = -lon
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return (lat, lon)


def load_wpi_geojson(path: str | Path, *, default_radius_km: float = 8.0) -> tuple[Port, ...]:
    """Read the NGA World Port Index GeoJSON export.

    Raises:
        ConfigError: if the file cannot be read or is not a feature collection.
    """
    file = Path(path)
    if not file.is_file():
        raise ConfigError("World Port Index file not found", path=str(file))
    document = json.loads(file.read_text("utf-8"))
    features = document.get("features")
    if not isinstance(features, list):
        raise ConfigError(
            "World Port Index file is not a GeoJSON FeatureCollection", path=str(file)
        )
    ports: list[Port] = []
    for feature in features:
        properties = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates")
        locode = str(properties.get("unloCode") or properties.get("UNLOCODE") or "").strip()
        if not isinstance(coordinates, list) or len(coordinates) < 2 or len(locode) != 5:
            continue
        # GeoJSON is [lon, lat]; the swap is handled here and nowhere else.
        lon, lat = float(coordinates[0]), float(coordinates[1])
        harbour = str(properties.get("harborType") or properties.get("harborSize") or "")
        ports.append(
            Port(
                locode=locode.upper(),
                name=str(
                    properties.get("portName") or properties.get("PORT_NAME") or locode
                ).strip(),
                country=locode[:2].upper(),
                lat=lat,
                lon=lon,
                kind=PortKind.ANCHORAGE if "ANCHOR" in harbour.upper() else PortKind.PORT,
                radius_km=default_radius_km,
                source="wpi",
            )
        )
    return tuple(ports)


@dataclass(slots=True)
class PortRegistry:
    """Spatial lookup over a set of ports, terminals and anchorages.

    The registry is immutable once built; :meth:`extend` returns a new one. That keeps the cached
    index honest — a mutable registry with a cached index is a bug waiting for the first operator
    who loads the full World Port Index at runtime.
    """

    ports: tuple[Port, ...]
    _by_locode: dict[str, Port] = field(init=False, repr=False)
    _index: dict[str, tuple[Port, ...]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        by_locode: dict[str, Port] = {}
        for port in self.ports:
            if port.locode in by_locode:
                raise ConfigError("duplicate locode in port dataset", locode=port.locode)
            by_locode[port.locode] = port
        self._by_locode = by_locode
        self._index = _build_index(self.ports)

    def __len__(self) -> int:
        return len(self.ports)

    def __iter__(self) -> Iterator[Port]:
        return iter(self.ports)

    def get(self, locode: str) -> Port | None:
        """Return the entry for a LOCODE, or None."""
        return self._by_locode.get(locode.strip().upper())

    def require(self, locode: str) -> Port:
        """Return the entry for a LOCODE.

        Raises:
            KeyError: if no such entry exists.
        """
        port = self.get(locode)
        if port is None:
            raise KeyError(f"unknown locode: {locode}")
        return port

    @property
    def harbours(self) -> tuple[Port, ...]:
        """Every entry that generates port calls."""
        return tuple(port for port in self.ports if port.kind.generates_port_calls)

    @property
    def anchorages(self) -> tuple[Port, ...]:
        """Every anchorage."""
        return tuple(port for port in self.ports if port.kind.is_anchorage)

    def candidates(self, point: Point) -> tuple[Port, ...]:
        """Return the entries whose coarse index cell covers *point*.

        A superset of the containing entries: callers must still test the radius. Exposed because
        the port-call detector benchmarks the index separately from the distance test.
        """
        return self._index.get(point.cell(H3_RES_ZONE), ())

    def at(self, point: Point) -> tuple[Port, ...]:
        """Return every entry whose radius contains *point*, nearest centroid first.

        Overlap is real and deliberate: Fujairah port and the Fujairah offshore anchorage share
        water, and a vessel there is in both. Returning a list rather than one winner means the
        port-call detector and the loiter suppression can each take what they need.
        """
        hits = [PortProximity(port, port.distance_km(point)) for port in self.candidates(point)]
        inside = sorted(
            (hit for hit in hits if hit.inside), key=lambda hit: (hit.distance_km, hit.port.locode)
        )
        return tuple(hit.port for hit in inside)

    def harbour_at(self, point: Point) -> Port | None:
        """Return the nearest port or terminal containing *point*, or None."""
        for port in self.at(point):
            if port.kind.generates_port_calls:
                return port
        return None

    def anchorage_at(self, point: Point) -> Port | None:
        """Return the anchorage containing *point*, or None.

        The loiter detector calls this to suppress alerts: lying still in an anchorage is what
        anchorages are for.
        """
        for port in self.at(point):
            if port.kind.is_anchorage:
                return port
        return None

    def contains(self, point: Point) -> bool:
        """True when *point* lies in any port, terminal or anchorage."""
        return bool(self.at(point))

    def nearest(self, point: Point, *, limit: int = 1) -> tuple[PortProximity, ...]:
        """Return the *limit* nearest entries by centroid distance, whether or not they contain it.

        A full scan, because "nearest" has no useful index when the answer may be a thousand
        kilometres away. Used for context in evidence packs ("last seen 240 km from Fujairah"),
        never in the streaming path.

        Raises:
            ValueError: if *limit* is not positive.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        ranked = sorted(
            (PortProximity(port, port.distance_km(point)) for port in self.ports),
            key=lambda hit: (hit.distance_km, hit.port.locode),
        )
        return tuple(ranked[:limit])

    def within_km(self, point: Point, radius_km: float) -> tuple[PortProximity, ...]:
        """Return every entry whose centroid lies within *radius_km* of *point*, nearest first.

        Raises:
            ValueError: if *radius_km* is not positive.
        """
        if radius_km <= 0:
            raise ValueError("radius must be positive")
        hits = [
            PortProximity(port, port.distance_km(point))
            for port in self.ports
            if port.distance_km(point) <= radius_km
        ]
        return tuple(sorted(hits, key=lambda hit: (hit.distance_km, hit.port.locode)))

    def in_country(self, country: str) -> tuple[Port, ...]:
        """Return every entry in a country, by two-letter code."""
        code = country.strip().upper()
        return tuple(port for port in self.ports if port.country == code)

    def extend(self, extra: Iterable[Port], *, replace: bool = True) -> PortRegistry:
        """Return a new registry with *extra* merged in.

        Args:
            extra: additional entries, typically the full UN/LOCODE or World Port Index.
            replace: when True an incoming entry wins over a bundled one with the same LOCODE,
                because the full register is more authoritative than the transcribed subset.
        """
        merged: dict[str, Port] = {port.locode: port for port in self.ports}
        for port in extra:
            if replace or port.locode not in merged:
                merged[port.locode] = port
        return PortRegistry(tuple(merged[key] for key in sorted(merged)))

    def to_rows(self) -> list[dict[str, Any]]:
        """Return every entry as a row, sorted by LOCODE."""
        return [port.to_row() for port in sorted(self.ports, key=lambda port: port.locode)]


def _build_index(ports: Sequence[Port]) -> dict[str, tuple[Port, ...]]:
    """Build the coarse H3 candidate index.

    Each entry's circle is tessellated at resolution 6 and then dilated by
    :data:`INDEX_DILATION_RINGS`, so a point inside the radius always lands in an indexed cell even
    when its own cell's centre falls outside the circle. The exact distance test in
    :meth:`PortRegistry.at` discards the extra candidates.
    """
    index: dict[str, list[Port]] = {}
    for port in ports:
        cells = set(polygon_cells(port.boundary(vertices=48), H3_RES_ZONE))
        cells.add(port.point.cell(H3_RES_ZONE))
        dilated: set[str] = set()
        for cell in cells:
            dilated.update(str(item) for item in h3.grid_disk(cell, INDEX_DILATION_RINGS))
        for cell in dilated:
            index.setdefault(cell, []).append(port)
    return {cell: tuple(found) for cell, found in index.items()}


@lru_cache(maxsize=1)
def port_registry() -> PortRegistry:
    """Return the shared registry over the bundled dataset.

    Cached: building the index tessellates every circle, which is cheap once and wasteful per
    call. Tests that load a different dataset build their own :class:`PortRegistry` instead of
    mutating this one.
    """
    return PortRegistry(load_bundled_ports())


def clear_port_cache() -> None:
    """Forget the cached registry. For tests and for operators who reload the full register."""
    port_registry.cache_clear()


def bearing_spread(port: Port, *, samples: int = 8) -> list[Point]:
    """Return points evenly spaced on a port's boundary circle.

    A deterministic generator of positions known to be inside a port, used by the chaos generator
    to lay out berth tracks and by the tests to check the index misses nothing.

    Raises:
        ValueError: if *samples* is not positive.
    """
    if samples <= 0:
        raise ValueError("samples must be positive")
    ring = circle_polygon(port.point, port.radius_km * 0.9, vertices=samples)
    return [Point(lat, lon) for lat, lon in ring]


def total_area_km2(ports: Iterable[Port]) -> float:
    """Return the summed circle area of a set of entries, in square kilometres.

    Reported in the data-coverage panel so a reader can see how much water the port layer claims.
    """
    return sum(math.pi * port.radius_km**2 for port in ports)
