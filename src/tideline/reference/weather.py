"""Marine weather, as a reason not to raise an alert (feature M5).

Two of TIDELINE's detectors describe behaviour that heavy weather also produces:

* **loitering** (feature I8) - a tanker making 1.5 knots for eight hours is either waiting for
  orders or hove-to in a force 9;
* **draught change** (feature I7) - reported draught wanders when a ship is pitching, and a
  1.5 m "discharge" in a storm can be a bad reading rather than a transfer.

So this module exists to answer one question for a detector: *what was the sea doing at this
position at this time?* It is a suppression input, never a detection input, and the rule it is
held to is the one that makes suppression honest:

    **Unknown weather suppresses nothing.**

:meth:`MarineWeather.assessment` returns a verdict that says whether conditions were *known*
separately from whether they were *heavy*. A detector may only soften a finding on
``heavy and known``; an unknown verdict leaves the finding exactly as it was and records that the
weather could not be checked. The opposite convention - treating "no data" as calm, or as a
reason to stay quiet - is how a surveillance product silently stops working, and it would be
indistinguishable from the model being right.

Data comes from Open-Meteo's free marine and forecast APIs, which re-serve NOAA, ECMWF and
Copernicus model output with no key and ask only for attribution. Everything that touches the
network is in :func:`fetch_conditions`; the store itself is pure, so tests and chaos runs use
fixtures and never a socket. Samples are indexed by H3 cell and hour, and a lookup will only
accept one close enough in space and recent enough in time: a wave height from 400 km away six
hours later is not evidence about this position, and the module says ``UNKNOWN`` rather than
reach for it.

Model output is a forecast or a reanalysis, not an observation at the hull. That is recorded in
``LIMITATIONS.md`` and in every row's provenance, and it is why weather may excuse an alert but
never create one.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from tideline.common.errors import AdapterError
from tideline.common.licences import SourceFidelity, source_for
from tideline.common.timeutil import MS_PER_HOUR, Clock, SystemClock, bucket_start_ms, iso
from tideline.reference.geo import H3_RES_ZONE, Point, cell_of, haversine_km, neighbours

if TYPE_CHECKING:  # pragma: no cover - imported for typing only
    import httpx

    from tideline.common.config import Settings

#: Open-Meteo's marine endpoint. Free, no key, attribution required.
MARINE_URL: Final[str] = "https://marine-api.open-meteo.com/v1/marine"

#: Samples are bucketed to the hour, which is the resolution the models publish.
BUCKET_MS: Final[int] = MS_PER_HOUR

#: How far a sample may be from the position asked about. One resolution-6 H3 cell is roughly
#: 3.2 km across, and model grids are coarser than that, so 120 km is generous without being
#: meaningless at sea.
MAX_DISTANCE_KM: Final[float] = 120.0

#: How far a sample may be from the moment asked about.
MAX_AGE_MS: Final[int] = 3 * MS_PER_HOUR

#: Wind at or above which weather is called heavy: force 8, a gale. A laden tanker slows and
#: heaves to around here.
HEAVY_WIND_KN: Final[float] = 34.0

#: Significant wave height at or above which weather is called heavy.
HEAVY_WAVE_M: Final[float] = 4.0

#: Beaufort force lower bounds in knots, force 0 upwards.
BEAUFORT_KN: Final[tuple[float, ...]] = (
    0.0,
    1.0,
    4.0,
    7.0,
    11.0,
    17.0,
    22.0,
    28.0,
    34.0,
    41.0,
    48.0,
    56.0,
    64.0,
)


class Confidence(StrEnum):
    """How much a weather verdict is worth to a detector."""

    #: A sample close enough in space and time to be about this position.
    KNOWN = "KNOWN"
    #: A sample exists nearby but outside the limits, so it is reported and not relied on.
    STALE = "STALE"
    #: Nothing is held for this position and time.
    UNKNOWN = "UNKNOWN"

    @property
    def may_suppress(self) -> bool:
        """True only for a verdict a detector may soften a finding on."""
        return self is Confidence.KNOWN


def beaufort(wind_kn: float | None) -> int | None:
    """Return the Beaufort force for a wind speed in knots, or None when it is unknown."""
    if wind_kn is None or wind_kn < 0:
        return None
    force = 0
    for index, lower in enumerate(BEAUFORT_KN):
        if wind_kn >= lower:
            force = index
    return force


@dataclass(frozen=True, slots=True)
class MarineConditions:
    """What the model said about one place at one hour."""

    lat: float
    lon: float
    ts_ms: int
    wind_kn: float | None = None
    gust_kn: float | None = None
    #: Significant wave height in metres.
    wave_m: float | None = None
    swell_m: float | None = None
    source: str = "open_meteo"
    source_fidelity: SourceFidelity = SourceFidelity.OFFICIAL_REGISTER
    licence: str = ""

    @property
    def point(self) -> Point:
        """The position this sample describes."""
        return Point(lat=self.lat, lon=self.lon)

    @property
    def cell(self) -> str:
        """The H3 cell the sample is indexed under."""
        return cell_of(self.lat, self.lon, H3_RES_ZONE)

    @property
    def hour_ms(self) -> int:
        """The hour bucket the sample is indexed under."""
        return bucket_start_ms(self.ts_ms, BUCKET_MS)

    @property
    def beaufort(self) -> int | None:
        """The Beaufort force, when a wind speed is known."""
        return beaufort(self.wind_kn)

    @property
    def is_heavy(self) -> bool:
        """True when either the wind or the sea is at the heavy-weather threshold."""
        return (self.wind_kn is not None and self.wind_kn >= HEAVY_WIND_KN) or (
            self.wave_m is not None and self.wave_m >= HEAVY_WAVE_M
        )

    @property
    def is_empty(self) -> bool:
        """True when the sample carries no measurement at all."""
        return self.wind_kn is None and self.wave_m is None

    def to_row(self) -> dict[str, Any]:
        """Return the storage row form."""
        return {
            "lat": round(self.lat, 5),
            "lon": round(self.lon, 5),
            "ts_ms": self.ts_ms,
            "ts": iso(self.ts_ms),
            "cell": self.cell,
            "wind_kn": self.wind_kn,
            "gust_kn": self.gust_kn,
            "wave_m": self.wave_m,
            "swell_m": self.swell_m,
            "beaufort": self.beaufort,
            "heavy": self.is_heavy,
            "source": self.source,
            "source_fidelity": str(self.source_fidelity),
            "licence": self.licence,
        }


@dataclass(frozen=True, slots=True)
class WeatherVerdict:
    """The answer a detector gets: what the sea was doing, and whether to believe it."""

    confidence: Confidence
    conditions: MarineConditions | None = None
    distance_km: float | None = None
    age_ms: int | None = None

    @property
    def is_known(self) -> bool:
        """True when a sample close enough in space and time was found."""
        return self.confidence is Confidence.KNOWN

    @property
    def is_heavy(self) -> bool:
        """True when heavy weather is *established*, not merely possible.

        An unknown or stale verdict is never heavy, because a detector asks this question to
        decide whether to stay quiet and silence must be earned.
        """
        return (
            self.confidence.may_suppress
            and self.conditions is not None
            and (self.conditions.is_heavy)
        )

    @property
    def may_suppress(self) -> bool:
        """True only when a finding may be softened because of the weather."""
        return self.is_heavy

    def explain(self) -> str:
        """One line for the evidence pack, including the case where nothing was known."""
        if self.conditions is None:
            return f"weather {self.confidence}: no sample for this position and time"
        wind = "?" if self.conditions.wind_kn is None else f"{self.conditions.wind_kn:.0f} kn"
        wave = "?" if self.conditions.wave_m is None else f"{self.conditions.wave_m:.1f} m"
        distance = "?" if self.distance_km is None else f"{self.distance_km:.0f} km"
        hours = "?" if self.age_ms is None else f"{self.age_ms / MS_PER_HOUR:.1f} h"
        return (
            f"weather {self.confidence}: wind {wind}, sea {wave}, "
            f"sample {distance} away and {hours} off ({self.conditions.source})"
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried alongside a finding."""
        return {
            "confidence": str(self.confidence),
            "known": self.is_known,
            "heavy": self.is_heavy,
            "distance_km": None if self.distance_km is None else round(self.distance_km, 2),
            "age_ms": self.age_ms,
            "explanation": self.explain(),
            "conditions": None if self.conditions is None else self.conditions.to_row(),
        }


#: The verdict for a position nothing is held for.
UNKNOWN_WEATHER: Final[WeatherVerdict] = WeatherVerdict(confidence=Confidence.UNKNOWN)


class MarineWeather:
    """Samples held in memory, indexed by H3 cell and hour.

    Pure: nothing here opens a connection. Samples arrive from :func:`fetch_conditions`, from a
    cached file, or from a fixture, and the lookup behaves identically whichever it was.
    """

    __slots__ = ("_by_cell_hour", "_count")

    def __init__(self, conditions: Iterable[MarineConditions] = ()) -> None:
        """Create a store from samples."""
        self._by_cell_hour: dict[tuple[str, int], list[MarineConditions]] = {}
        self._count = 0
        for sample in conditions:
            self.add(sample)

    def __len__(self) -> int:
        """How many samples the store holds."""
        return self._count

    def add(self, conditions: MarineConditions) -> None:
        """Add one sample."""
        self._by_cell_hour.setdefault((conditions.cell, conditions.hour_ms), []).append(conditions)
        self._count += 1

    def samples(self) -> tuple[MarineConditions, ...]:
        """Every sample, in a deterministic order."""
        flat = [sample for group in self._by_cell_hour.values() for sample in group]
        return tuple(sorted(flat, key=lambda item: (item.ts_ms, item.cell, item.lat, item.lon)))

    def nearest(
        self,
        point: Point,
        ts_ms: int,
        *,
        max_distance_km: float = MAX_DISTANCE_KM,
        max_age_ms: int = MAX_AGE_MS,
    ) -> tuple[MarineConditions | None, float | None, int | None]:
        """Return the closest usable sample, its distance and how far off in time it was.

        Candidates come from the position's own cell and its neighbours across the hour buckets
        the age limit covers, then the closest in space wins, ties broken on the smaller time
        difference and then on the sample's own position so the answer never depends on insertion
        order.
        """
        hours = int(max_age_ms // BUCKET_MS) + 1
        centre_hour = bucket_start_ms(ts_ms, BUCKET_MS)
        cells = neighbours(cell_of(point.lat, point.lon, H3_RES_ZONE), k=1)
        best: tuple[float, int, float, float, MarineConditions] | None = None
        for cell in cells:
            for step in range(-hours, hours + 1):
                for sample in self._by_cell_hour.get((cell, centre_hour + step * BUCKET_MS), []):
                    age = abs(sample.ts_ms - ts_ms)
                    distance = haversine_km(point, sample.point)
                    if distance > max_distance_km or age > max_age_ms:
                        continue
                    candidate = (distance, age, sample.lat, sample.lon, sample)
                    if best is None or candidate[:4] < best[:4]:
                        best = candidate
        if best is None:
            return (None, None, None)
        return (best[4], best[0], best[1])

    def assessment(
        self,
        point: Point,
        ts_ms: int,
        *,
        max_distance_km: float = MAX_DISTANCE_KM,
        max_age_ms: int = MAX_AGE_MS,
    ) -> WeatherVerdict:
        """Return what the sea was doing at *point* at *ts_ms*, and how much to trust it.

        A sample within both limits is ``KNOWN``. One that exists nearby but misses a limit is
        ``STALE``: it is reported so an investigator can see it, and it may not suppress
        anything. Nothing at all is ``UNKNOWN``.
        """
        sample, distance, age = self.nearest(
            point, ts_ms, max_distance_km=max_distance_km, max_age_ms=max_age_ms
        )
        if sample is not None and not sample.is_empty:
            return WeatherVerdict(
                confidence=Confidence.KNOWN,
                conditions=sample,
                distance_km=distance,
                age_ms=age,
            )
        widened, wide_distance, wide_age = self.nearest(
            point,
            ts_ms,
            max_distance_km=max(max_distance_km * 4, max_distance_km),
            max_age_ms=max(max_age_ms * 4, max_age_ms),
        )
        if widened is None or widened.is_empty:
            return UNKNOWN_WEATHER
        return WeatherVerdict(
            confidence=Confidence.STALE,
            conditions=widened,
            distance_km=wide_distance,
            age_ms=wide_age,
        )

    def to_rows(self) -> list[dict[str, Any]]:
        """Return every sample in row form."""
        return [sample.to_row() for sample in self.samples()]


def parse_open_meteo(
    payload: Mapping[str, Any],
    *,
    source: str = "open_meteo",
    fidelity: SourceFidelity | None = None,
    licence: str | None = None,
) -> tuple[MarineConditions, ...]:
    """Read Open-Meteo's hourly response into samples.

    The API returns parallel arrays: one ``time`` list and one list per variable, with ``null``
    where the model has no value. A missing value stays missing here rather than becoming a zero,
    because a zero would read as a flat calm and could suppress a real finding.

    Raises:
        AdapterError: if the payload is not the shape the API documents.
    """
    registration = source_for(source)
    resolved_fidelity = registration.fidelity if fidelity is None else fidelity
    resolved_licence = registration.licence_id if licence is None else licence

    hourly = payload.get("hourly")
    if not isinstance(hourly, Mapping):
        raise AdapterError("marine response has no hourly block", source=source)
    times = hourly.get("time")
    if not isinstance(times, Sequence) or isinstance(times, (str, bytes)):
        raise AdapterError("marine response has no hourly time list", source=source)
    try:
        lat = float(payload["latitude"])
        lon = float(payload["longitude"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AdapterError("marine response has no position", source=source) from exc

    def column(name: str) -> Sequence[Any]:
        values = hourly.get(name)
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            return values
        return ()

    waves = column("wave_height")
    swells = column("swell_wave_height")
    winds = column("wind_speed_10m")
    gusts = column("wind_gusts_10m")

    def value(values: Sequence[Any], index: int) -> float | None:
        if index >= len(values) or values[index] is None:
            return None
        try:
            return float(values[index])
        except (TypeError, ValueError):
            return None

    out: list[MarineConditions] = []
    for index, moment in enumerate(times):
        ts_ms = _hour_to_ms(str(moment))
        if ts_ms is None:
            continue
        out.append(
            MarineConditions(
                lat=lat,
                lon=lon,
                ts_ms=ts_ms,
                wind_kn=value(winds, index),
                gust_kn=value(gusts, index),
                wave_m=value(waves, index),
                swell_m=value(swells, index),
                source=source,
                source_fidelity=resolved_fidelity,
                licence=resolved_licence,
            )
        )
    return tuple(out)


def _hour_to_ms(moment: str) -> int | None:
    """Read Open-Meteo's ``YYYY-MM-DDTHH:MM`` timestamp, which carries no zone and means UTC."""
    from tideline.common.timeutil import parse_iso, to_epoch_ms

    text = moment.strip()
    if not text:
        return None
    if not text.endswith("Z") and "+" not in text:
        text = f"{text}:00Z" if len(text) == 16 else f"{text}Z"
    try:
        return to_epoch_ms(parse_iso(text))
    except (ValueError, OverflowError):
        return None


def fetch_conditions(
    point: Point,
    *,
    client: httpx.Client | None = None,
    settings: Settings | None = None,
    clock: Clock | None = None,
    hours: int = 24,
    timeout_seconds: float = 30.0,
) -> tuple[MarineConditions, ...]:
    """Download the marine forecast for one position.

    The only function in this module that opens a connection. Everything else works from samples,
    so a chaos run or a test is never at the mercy of a forecast service.

    Args:
        point: the position to ask about.
        client: an HTTP client to use. One is created and closed when omitted, and tests pass a
            client with a mock transport.
        settings: configuration, for the endpoint.
        clock: unused for the request itself, present so a caller can pin the window.
        hours: how many hours of forecast to ask for.
        timeout_seconds: request timeout.

    Raises:
        AdapterError: if the service does not answer with a usable payload.
    """
    import httpx as _httpx

    resolved_clock = SystemClock() if clock is None else clock
    url = MARINE_URL if settings is None else settings.open_meteo_marine_url
    params = {
        "latitude": f"{point.lat:.4f}",
        "longitude": f"{point.lon:.4f}",
        "hourly": "wave_height,swell_wave_height,wind_speed_10m,wind_gusts_10m",
        "wind_speed_unit": "kn",
        "forecast_hours": str(max(1, hours)),
        "timezone": "UTC",
    }
    owns_client = client is None
    http = (
        _httpx.Client(timeout=timeout_seconds, follow_redirects=True) if client is None else client
    )
    try:
        response = http.get(url, params=params)
        response.raise_for_status()
        payload = response.json()
    except (_httpx.HTTPError, ValueError) as exc:
        raise AdapterError(
            "could not fetch marine conditions",
            source="open_meteo",
            url=url,
            detail=str(exc),
        ) from exc
    finally:
        if owns_client:
            http.close()
    if not isinstance(payload, Mapping):
        raise AdapterError("marine response was not an object", source="open_meteo", url=url)
    samples = parse_open_meteo(payload)
    # The clock is consulted so a caller that pins time gets a reproducible receipt of the fetch.
    resolved_clock.now_ms()
    return samples


def weather_from_rows(rows: Iterable[Mapping[str, Any]]) -> MarineWeather:
    """Build a store from stored rows, for replay and for evidence packs."""
    samples: list[MarineConditions] = []
    for row in rows:
        samples.append(
            MarineConditions(
                lat=float(row["lat"]),
                lon=float(row["lon"]),
                ts_ms=int(row["ts_ms"]),
                wind_kn=None if row.get("wind_kn") is None else float(row["wind_kn"]),
                gust_kn=None if row.get("gust_kn") is None else float(row["gust_kn"]),
                wave_m=None if row.get("wave_m") is None else float(row["wave_m"]),
                swell_m=None if row.get("swell_m") is None else float(row["swell_m"]),
                source=str(row.get("source", "open_meteo")),
                source_fidelity=SourceFidelity(
                    str(row.get("source_fidelity", SourceFidelity.OFFICIAL_REGISTER))
                ),
                licence=str(row.get("licence", "")),
            )
        )
    return MarineWeather(samples)
