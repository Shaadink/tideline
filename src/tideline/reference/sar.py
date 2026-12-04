"""Sentinel-1 radar scenes, and the vessel detections made in them (feature D6).

A dark-SAR finding is a claim about *absence*: a ship was visible to a radar satellite and was
not reporting on AIS. A claim about absence is only as good as the evidence that somebody looked,
so this module is built around the scene rather than around the detection. A detection with no
scene behind it cannot say where the satellite was looking, when, or how much of the sea it
covered - and without that, "no AIS here" is indistinguishable from "we were not looking here".

Two halves, and they are free in different degrees:

* **Scenes are genuinely free and open.** The Copernicus Data Space Ecosystem catalogue serves
  Sentinel-1 product metadata - footprint polygon, sensing start and end, platform, mode - over
  OData with **no account and no credential**. :class:`CopernicusCatalogue` reads it directly, so
  the coverage half of every dark-SAR claim is real data from the real mission.
* **Detections are not.** Turning a 1 GB GRD scene into ship positions means downloading the
  imagery (which does need an account) and running a detector over it, which is neither free in
  bandwidth nor affordable on the machine this is built on. So detections come through an
  adapter: :class:`DetectionFile` reads a real detection export when an operator supplies one,
  and :func:`synthetic_detections` generates them for tests and the demo, labelled
  ``SYNTHETIC`` and carried as such all the way to the UI (architecture rule 9). This is item 1
  of the five paid capabilities wearing a different hat, and it is declared, not hidden.

What never happens is a synthetic *scene*. A generated footprint would let a demo assert that a
satellite looked somewhere it never looked, and that is the one lie this module exists to prevent:
:attr:`SarScene.fidelity` is the scene's own, and a detection can never be more trustworthy than
the scene it sits in.

Licence: Copernicus Sentinel data, free and open, with the attribution ``common/licences.py``
carries. Derived products must say that they are modified.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx

from tideline.common.errors import AdapterError
from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity, source_for
from tideline.common.net import request_headers
from tideline.common.timeutil import iso, to_epoch_ms
from tideline.reference.geo import Point, bounding_box, haversine_km, point_in_polygon

#: The source id every scene and detection carries. Registered in ``common/licences.py``.
SOURCE: Final[str] = "sentinel1"

#: The Copernicus Data Space Ecosystem OData catalogue. Open: no key, no account, no token.
CATALOGUE_URL: Final[str] = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"

#: The product type the matcher wants. GRD is the ground-range-detected amplitude product, which
#: is what ship detection is done on; SLC carries phase nobody here needs and is far larger.
DEFAULT_PRODUCT_TYPE: Final[str] = "GRDH"

#: The most products one catalogue request asks for. The catalogue pages; this is one page.
MAX_SCENES: Final[int] = 100

#: How long a catalogue request may take. The service is free and occasionally slow.
DEFAULT_TIMEOUT_SECONDS: Final[float] = 120.0

#: Sentinel-1 revisits a given point every few days, so a scene is never "current": a detection
#: is matched against AIS at the scene's own sensing time and at no other.
_WKT_POLYGON: Final[re.Pattern[str]] = re.compile(
    r"POLYGON\s*\(\(\s*(?P<body>[^)]*)\)\)", re.IGNORECASE
)


def _parse_time(value: Any) -> int:
    """Return an ISO-8601 instant from the catalogue as epoch milliseconds."""
    text = str(value or "").strip()
    if not text:
        raise AdapterError("a Sentinel-1 product carries no sensing time")
    normalised = text.replace("Z", "+00:00")
    # The catalogue publishes microseconds to six places and occasionally more.
    head, separator, tail = normalised.partition(".")
    if separator:
        digits = "".join(character for character in tail if character.isdigit())[:6]
        offset = tail[len(digits) :].lstrip("0123456789") or "+00:00"
        normalised = f"{head}.{digits}{offset}"
    try:
        from datetime import datetime

        return to_epoch_ms(datetime.fromisoformat(normalised))
    except ValueError as exc:
        raise AdapterError("unreadable Sentinel-1 sensing time", value=text) from exc


def _ring_from_geojson(geometry: Mapping[str, Any]) -> tuple[tuple[float, float], ...]:
    """Return a ``(lat, lon)`` ring from a GeoJSON polygon.

    GeoJSON writes ``[lon, lat]`` and every TIDELINE interface writes ``(lat, lon)``. Getting
    this backwards puts a Baltic scene in Somalia, so the swap happens here, once.
    """
    kind = str(geometry.get("type", "")).casefold()
    coordinates = geometry.get("coordinates") or []
    if kind == "multipolygon":
        rings = [ring for polygon in coordinates for ring in polygon]
    elif kind == "polygon":
        rings = list(coordinates)
    else:
        raise AdapterError("a Sentinel-1 footprint is not a polygon", kind=kind)
    if not rings:
        raise AdapterError("a Sentinel-1 footprint has no ring")
    return tuple((float(point[1]), float(point[0])) for point in rings[0])


def _ring_from_wkt(value: str) -> tuple[tuple[float, float], ...]:
    """Return a ``(lat, lon)`` ring from the catalogue's WKT footprint string."""
    match = _WKT_POLYGON.search(value)
    if match is None:
        raise AdapterError("a Sentinel-1 footprint is not a WKT polygon")
    points: list[tuple[float, float]] = []
    for pair in match.group("body").split(","):
        parts = pair.split()
        if len(parts) < 2:
            continue
        points.append((float(parts[1]), float(parts[0])))
    if len(points) < 3:
        raise AdapterError("a Sentinel-1 footprint has fewer than three corners")
    return tuple(points)


@dataclass(frozen=True, slots=True)
class SarScene:
    """One radar acquisition: where the satellite looked, and when.

    This is the evidence behind a claim of absence. Everything it carries is published by the
    mission; nothing about it is inferred.
    """

    scene_id: str
    sensed_from_ms: int
    sensed_to_ms: int
    footprint: tuple[tuple[float, float], ...]
    platform: str = ""
    mode: str = ""
    product_type: str = ""
    source: str = SOURCE
    fidelity: SourceFidelity = SourceFidelity.SAR_DERIVED
    origin: str = ""

    def __post_init__(self) -> None:
        """Check the scene is a scene.

        Raises:
            ValueError: if it has no id, no footprint, or ends before it starts.
        """
        if not self.scene_id:
            raise ValueError("a SAR scene must have an id")
        if len(self.footprint) < 3:
            raise ValueError(f"scene {self.scene_id} has a footprint with fewer than three corners")
        if self.sensed_to_ms < self.sensed_from_ms:
            raise ValueError(f"scene {self.scene_id} ends before it starts")

    @property
    def sensed_mid_ms(self) -> int:
        """The middle of the acquisition, which is the instant a detection is matched at."""
        return (self.sensed_from_ms + self.sensed_to_ms) // 2

    @property
    def duration_ms(self) -> int:
        """How long the acquisition lasted. Seconds, for a Sentinel-1 slice."""
        return self.sensed_to_ms - self.sensed_from_ms

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        """``(min_lat, min_lon, max_lat, max_lon)`` of the footprint."""
        return bounding_box(self.footprint)

    @property
    def licence_id(self) -> str:
        """The licence every detection in this scene inherits."""
        return source_for(self.source).licence_id

    def covers(self, point: Point) -> bool:
        """True when *point* lies inside the scene's footprint."""
        return point_in_polygon(point, self.footprint)

    def observed(self, ts_ms: int, *, tolerance_ms: int = 0) -> bool:
        """True when *ts_ms* falls within the acquisition, give or take *tolerance_ms*."""
        return self.sensed_from_ms - tolerance_ms <= ts_ms <= self.sensed_to_ms + tolerance_ms

    def to_row(self) -> dict[str, Any]:
        """Return the provenance row published with every finding made in this scene."""
        return {
            "scene_id": self.scene_id,
            "platform": self.platform,
            "mode": self.mode,
            "product_type": self.product_type,
            "sensed_from_ms": self.sensed_from_ms,
            "sensed_to_ms": self.sensed_to_ms,
            "sensed_from": iso(self.sensed_from_ms),
            "sensed_to": iso(self.sensed_to_ms),
            "footprint": [list(corner) for corner in self.footprint],
            "source": self.source,
            "source_fidelity": str(self.fidelity),
            "licence": self.licence_id,
            "origin": self.origin,
        }


@dataclass(frozen=True, slots=True)
class SarDetection:
    """One radar contact: something at a position, in a scene, at the scene's sensing time.

    A detection knows nothing about identity. It has no MMSI, no name and no IMO, because a radar
    image has none of those - which is exactly why an unmatched one is interesting.
    """

    detection_id: str
    scene_id: str
    ts_ms: int
    lat: float
    lon: float
    length_m: float | None = None
    confidence: float | None = None
    fidelity: SourceFidelity = SourceFidelity.SAR_DERIVED
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Check the position is a position.

        Raises:
            ValueError: if the detection has no id or lies off the planet.
        """
        if not self.detection_id:
            raise ValueError("a SAR detection must have an id")
        if not -90.0 <= self.lat <= 90.0 or not -180.0 <= self.lon <= 180.0:
            raise ValueError(
                f"detection {self.detection_id} is not on earth: {self.lat},{self.lon}"
            )

    @property
    def point(self) -> Point:
        """The detection's position."""
        return Point(lat=self.lat, lon=self.lon)

    @property
    def is_synthetic(self) -> bool:
        """True when this contact was generated rather than observed."""
        return self.fidelity is SourceFidelity.SYNTHETIC

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in evidence packs and the API."""
        return {
            "detection_id": self.detection_id,
            "scene_id": self.scene_id,
            "ts_ms": self.ts_ms,
            "ts": iso(self.ts_ms),
            "lat": self.lat,
            "lon": self.lon,
            "length_m": self.length_m,
            "confidence": self.confidence,
            "source_fidelity": str(self.fidelity),
        }


def scenes_from_odata(
    document: Mapping[str, Any], *, origin: str = CATALOGUE_URL
) -> tuple[SarScene, ...]:
    """Parse a Copernicus OData response into scenes.

    Pure: the one function in this module that turns the catalogue's shape into TIDELINE's, kept
    apart from the fetch so a captured response can prove it without a network.

    Raises:
        AdapterError: if the response is not a product list.
    """
    products = document.get("value")
    if not isinstance(products, list):
        raise AdapterError("the Copernicus catalogue returned no product list")
    scenes: list[SarScene] = []
    for product in products:
        if not isinstance(product, Mapping):
            continue
        name = str(product.get("Name") or product.get("Id") or "").strip()
        content = product.get("ContentDate") or {}
        if not name or not isinstance(content, Mapping):
            continue
        geometry = product.get("GeoFootprint")
        try:
            if isinstance(geometry, Mapping):
                ring = _ring_from_geojson(geometry)
            else:
                ring = _ring_from_wkt(str(product.get("Footprint") or ""))
            scene = SarScene(
                scene_id=name,
                sensed_from_ms=_parse_time(content.get("Start")),
                sensed_to_ms=_parse_time(content.get("End") or content.get("Start")),
                footprint=ring,
                platform=name[:3],
                mode=name[4:6] if len(name) > 6 else "",
                product_type=name[7:11] if len(name) > 11 else "",
                origin=origin,
            )
        except (AdapterError, ValueError, IndexError, TypeError):
            # A product the catalogue describes in a shape this parser does not know is skipped,
            # not guessed at: a scene with a wrong footprint would assert coverage that never
            # happened, which is worse than one scene fewer.
            continue
        scenes.append(scene)
    return tuple(scenes)


class CopernicusCatalogue:
    """Reads Sentinel-1 scene metadata from the open Copernicus catalogue.

    No credential: this endpoint serves product metadata to anybody. Downloading the imagery
    itself is what needs an account, and this class never does that - it asks only where the
    satellite looked and when.
    """

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        base_url: str = CATALOGUE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        """Create a catalogue client, optionally sharing a caller's HTTP client."""
        self._client = client
        self._base_url = base_url
        self._timeout = timeout_seconds

    def filter_for(
        self,
        *,
        polygon: Sequence[tuple[float, float]],
        from_ms: int,
        to_ms: int,
        product_type: str = DEFAULT_PRODUCT_TYPE,
    ) -> str:
        """Return the OData ``$filter`` for one area and time range.

        The polygon is given ``(lat, lon)`` as everywhere else here, and written out ``lon lat``
        because that is what WKT means.
        """
        if to_ms < from_ms:
            raise ValueError("a catalogue search cannot end before it starts")
        ring = list(polygon)
        if ring and ring[0] != ring[-1]:
            ring.append(ring[0])
        corners = ", ".join(f"{lon} {lat}" for lat, lon in ring)
        clauses = [
            "Collection/Name eq 'SENTINEL-1'",
            f"contains(Name,'{product_type}')",
            f"OData.CSC.Intersects(area=geography'SRID=4326;POLYGON(({corners}))')",
            f"ContentDate/Start gt {iso(from_ms)}",
            f"ContentDate/Start lt {iso(to_ms)}",
        ]
        return " and ".join(clauses)

    def scenes(
        self,
        *,
        polygon: Sequence[tuple[float, float]],
        from_ms: int,
        to_ms: int,
        product_type: str = DEFAULT_PRODUCT_TYPE,
        limit: int = 20,
    ) -> tuple[SarScene, ...]:
        """Return the scenes that covered *polygon* between *from_ms* and *to_ms*.

        Raises:
            AdapterError: if the catalogue cannot be reached or does not answer with products.
        """
        params = {
            "$filter": self.filter_for(
                polygon=polygon, from_ms=from_ms, to_ms=to_ms, product_type=product_type
            ),
            "$orderby": "ContentDate/Start asc",
            "$top": str(max(1, min(limit, MAX_SCENES))),
        }
        owns_client = self._client is None
        http = (
            httpx.Client(timeout=self._timeout, follow_redirects=True)
            if self._client is None
            else self._client
        )
        try:
            response = http.get(self._base_url, params=params, headers=request_headers())
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPError as exc:
            raise AdapterError(
                "could not reach the Copernicus catalogue", url=self._base_url, detail=str(exc)
            ) from exc
        except ValueError as exc:
            raise AdapterError(
                "the Copernicus catalogue did not answer with JSON", url=self._base_url
            ) from exc
        finally:
            if owns_client:
                http.close()
        if not isinstance(document, Mapping):
            raise AdapterError("the Copernicus catalogue returned an unexpected document")
        return scenes_from_odata(document, origin=self._base_url)


class DetectionFile:
    """Reads vessel detections from a file an operator supplies.

    The format is whatever the detector that produced it wrote, so two are accepted: GeoJSON
    ``FeatureCollection`` (what most SAR detection tools export) and a flat CSV. Both must name a
    position; a row without one is not a detection and is refused rather than placed at (0, 0),
    which is in the Gulf of Guinea and would look like a real contact.
    """

    #: Column and property names each field is read from, in order of preference.
    FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
        "detection_id": ("detection_id", "id", "detect_id", "name"),
        "lat": ("lat", "latitude", "y"),
        "lon": ("lon", "lng", "longitude", "x"),
        "length_m": ("length_m", "length", "vessel_length_m"),
        "confidence": ("confidence", "score", "probability"),
    }

    def __init__(self, path: Path, *, fidelity: SourceFidelity | None = None) -> None:
        """Read detections from *path*, defaulting to the fidelity its contents imply."""
        self._path = path
        self._fidelity = fidelity

    @property
    def fidelity(self) -> SourceFidelity:
        """What these detections are worth.

        A file on this machine is ``SYNTHETIC`` unless the caller states otherwise: the same
        reasoning as a sanctions snapshot read from disk (``sanctions.base``). A detector's real
        output becomes ``SAR_DERIVED`` only because an operator said so.
        """
        return SourceFidelity.SYNTHETIC if self._fidelity is None else self._fidelity

    def detections(self, scene: SarScene) -> tuple[SarDetection, ...]:
        """Return the detections in the file, timed and keyed to *scene*.

        Raises:
            AdapterError: if the file cannot be read as detections.
        """
        text = self._path.read_text(encoding="utf-8-sig")
        rows = self._rows(text)
        found: list[SarDetection] = []
        for index, row in enumerate(rows):
            lat = self._number(row, "lat")
            lon = self._number(row, "lon")
            if lat is None or lon is None:
                raise AdapterError(
                    "a SAR detection row carries no position",
                    path=str(self._path),
                    row=index,
                )
            identifier = self._text(row, "detection_id") or f"{scene.scene_id}#{index}"
            found.append(
                SarDetection(
                    detection_id=identifier,
                    scene_id=scene.scene_id,
                    ts_ms=scene.sensed_mid_ms,
                    lat=lat,
                    lon=lon,
                    length_m=self._number(row, "length_m"),
                    confidence=self._number(row, "confidence"),
                    fidelity=self.fidelity,
                    attributes={"origin": str(self._path)},
                )
            )
        return tuple(found)

    def _rows(self, text: str) -> list[Mapping[str, Any]]:
        """Return the file's rows, whichever of the two formats it is in."""
        stripped = text.lstrip()
        if stripped.startswith("{"):
            return list(self._geojson_rows(stripped))
        return list(self._csv_rows(text))

    def _geojson_rows(self, text: str) -> Iterator[Mapping[str, Any]]:
        """Yield one flattened row per GeoJSON feature."""
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AdapterError(
                "a SAR detection file is not readable JSON", path=str(self._path)
            ) from exc
        features = document.get("features")
        if not isinstance(features, list):
            raise AdapterError("a SAR detection GeoJSON has no features", path=str(self._path))
        for feature in features:
            if not isinstance(feature, Mapping):
                continue
            row: dict[str, Any] = dict(feature.get("properties") or {})
            geometry = feature.get("geometry")
            kind = str(geometry.get("type", "")).casefold() if isinstance(geometry, Mapping) else ""
            if kind == "point" and isinstance(geometry, Mapping):
                coordinates = geometry.get("coordinates") or []
                if len(coordinates) >= 2:
                    row.setdefault("lon", coordinates[0])
                    row.setdefault("lat", coordinates[1])
            yield row

    def _csv_rows(self, text: str) -> Iterator[Mapping[str, Any]]:
        """Yield one row per CSV line."""
        import csv
        import io

        for row in csv.DictReader(io.StringIO(text)):
            yield {str(key).strip().casefold(): value for key, value in row.items() if key}

    def _text(self, row: Mapping[str, Any], field_name: str) -> str | None:
        """Return the first named value the row carries for *field_name*."""
        for name in self.FIELDS[field_name]:
            value = row.get(name)
            if value is not None and str(value).strip():
                return str(value).strip()
        return None

    def _number(self, row: Mapping[str, Any], field_name: str) -> float | None:
        """Return the first named value for *field_name* as a float, or None."""
        text = self._text(row, field_name)
        if text is None:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
        return None if math.isnan(value) or math.isinf(value) else value


def synthetic_detections(
    scene: SarScene,
    positions: Sequence[tuple[float, float]],
    *,
    length_m: float = 240.0,
    confidence: float = 0.9,
) -> tuple[SarDetection, ...]:
    """Return SYNTHETIC detections at *positions*, for tests and the demo.

    Labelled ``SYNTHETIC`` and keyed deterministically off the scene and the position, so the
    same inputs produce the same detection ids and a replay is reproducible. Every position must
    be inside the scene: a detection outside the footprint is a bug in whatever asked for it, and
    would make the matcher reason about sea nobody imaged.

    Raises:
        ValueError: if a position lies outside the scene's footprint.
    """
    found: list[SarDetection] = []
    for lat, lon in positions:
        point = Point(lat=lat, lon=lon)
        if not scene.covers(point):
            raise ValueError(
                f"{lat},{lon} is outside scene {scene.scene_id}: a detection cannot be made "
                "where the satellite did not look"
            )
        digest = sha256_hex(f"{scene.scene_id}|{lat:.5f}|{lon:.5f}".encode())[:12]
        found.append(
            SarDetection(
                detection_id=f"syn-{digest}",
                scene_id=scene.scene_id,
                ts_ms=scene.sensed_mid_ms,
                lat=lat,
                lon=lon,
                length_m=length_m,
                confidence=confidence,
                fidelity=SourceFidelity.SYNTHETIC,
            )
        )
    return tuple(found)


def scene_from_corners(
    scene_id: str,
    *,
    sensed_from_ms: int,
    sensed_to_ms: int | None = None,
    corners: Sequence[tuple[float, float]],
    origin: str = "",
) -> SarScene:
    """Build a scene from an explicit footprint. For tests and for a supplied detection export."""
    return SarScene(
        scene_id=scene_id,
        sensed_from_ms=sensed_from_ms,
        sensed_to_ms=sensed_from_ms if sensed_to_ms is None else sensed_to_ms,
        footprint=tuple(corners),
        origin=origin,
    )


def nearest_corner_km(scene: SarScene, point: Point) -> float:
    """Return the distance from *point* to the nearest corner of *scene*'s footprint.

    Used to explain a detection that fell outside its own scene rather than to decide anything:
    a number in the explanation is worth more than a boolean in a log.
    """
    return min(haversine_km(point, Point(lat=lat, lon=lon)) for lat, lon in scene.footprint)
