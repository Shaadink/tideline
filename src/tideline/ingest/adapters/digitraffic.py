"""Fintraffic Digitraffic live AIS (feature D2) — the default live feed.

Digitraffic exposes Finnish and Baltic AIS as free open data: a GeoJSON snapshot over HTTP
(``/api/ais/v1/locations``) and an MQTT-over-websocket stream. Both carry the same
``properties`` block, so one extractor serves both.

Format notes that matter:

* ``properties.timestampExternal`` is already **epoch milliseconds UTC** — the only source here
  that needs no date parsing. ``properties.timestamp`` is the AIS second-of-minute field, which
  is *not* a timestamp: using it would place every position in 1970;
* position lives in GeoJSON ``geometry.coordinates`` as ``[lon, lat]`` — longitude first, which
  is the opposite order to every other source in this repo;
* static vessel data (name, IMO, type, draught) comes from a **separate** metadata endpoint, so a
  position report carries identity only as an MMSI. The entity graph fills in the rest from the
  static feed and from sanctions lists, rather than this adapter inventing it;
* ``navStat`` is the numeric navigational status.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, ClassVar

from tideline.ingest.adapters.base import (
    LiveAisAdapter,
    as_float,
    as_int,
    as_optional_int,
    as_text,
)
from tideline.ingest.envelope import EnvelopeFields


class DigitrafficAdapter(LiveAisAdapter):
    """Reads Fintraffic Digitraffic AIS locations, from the HTTP snapshot or the MQTT stream."""

    source: ClassVar[str] = "digitraffic"

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Map one Digitraffic feature (or bare properties block) onto canonical fields.

        Accepts either a full GeoJSON feature or the ``properties`` object on its own, because the
        MQTT stream publishes the latter.

        Raises:
            ValueError: for a missing MMSI or external timestamp.
        """
        properties = payload.get("properties")
        props: Mapping[str, Any] = properties if isinstance(properties, Mapping) else payload

        lat, lon = _coordinates(payload, props)

        mmsi_value = props.get("mmsi", payload.get("mmsi"))
        event_ts = props.get("timestampExternal", payload.get("timestampExternal"))
        if event_ts is None:
            raise ValueError(
                "timestampExternal is missing; properties.timestamp is the AIS second-of-minute "
                "field and must never be used as an event time"
            )

        return EnvelopeFields(
            mmsi=as_int(mmsi_value, field="mmsi"),
            event_ts_ms=as_int(event_ts, field="timestampExternal"),
            lat=lat,
            lon=lon,
            sog=as_float(props.get("sog"), field="sog"),
            cog=as_float(props.get("cog"), field="cog"),
            heading=as_optional_int(props.get("heading"), field="heading"),
            rot=as_float(props.get("rot"), field="rot"),
            nav_status=as_optional_int(props.get("navStat"), field="navStat"),
            imo=as_optional_int(props.get("imo"), field="imo"),
            call_sign=as_text(props.get("callSign")),
            vessel_name=as_text(props.get("name")),
            ship_type=as_optional_int(props.get("shipType"), field="shipType"),
            flag=None,
            draught=_draught(props.get("draught")),
            destination=as_text(props.get("destination")),
            eta_ts_ms=as_optional_int(props.get("eta"), field="eta"),
            message_type=as_optional_int(props.get("messageType"), field="messageType"),
        )

    def features(self, document: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
        """Yield the features of a Digitraffic GeoJSON snapshot.

        Raises:
            ValueError: if the document is not a feature collection. A changed response shape must
                fail loudly rather than silently yielding nothing, which would look like an
                outage.
        """
        features = document.get("features")
        if not isinstance(features, Sequence):
            raise ValueError("Digitraffic response has no 'features' array")
        for feature in features:
            if isinstance(feature, Mapping):
                yield feature

    def deliveries_from_snapshot(
        self, document: Mapping[str, Any], *, received_ts_ms: int | None = None
    ) -> Iterator[Any]:
        """Yield deliveries from one HTTP snapshot.

        A snapshot is a *point-in-time view*, so the same position is returned until the vessel
        moves. Those repeats are real duplicates and the boundary labels them ``DUPLICATE``; the
        adapter does not filter them, because filtering here would hide them from the conservation
        count.
        """
        stamp = self.clock.now_ms() if received_ts_ms is None else received_ts_ms
        for index, feature in enumerate(self.features(document)):
            yield self.deliver(feature, sequence=index, received_ts_ms=stamp)


def _coordinates(
    payload: Mapping[str, Any], props: Mapping[str, Any]
) -> tuple[float | None, float | None]:
    """Return (lat, lon) from a GeoJSON geometry or from flat properties.

    GeoJSON orders coordinates longitude-first. Getting this backwards puts Baltic traffic in
    Somalia, so it is done in exactly one place.
    """
    geometry = payload.get("geometry")
    if isinstance(geometry, Mapping):
        coordinates = geometry.get("coordinates")
        if isinstance(coordinates, Sequence) and len(coordinates) >= 2:
            lon = as_float(coordinates[0], field="geometry.coordinates[0]")
            lat = as_float(coordinates[1], field="geometry.coordinates[1]")
            return lat, lon
    lat = as_float(props.get("lat", payload.get("lat")), field="lat")
    lon = as_float(props.get("lon", payload.get("lon")), field="lon")
    return lat, lon


def _draught(value: Any) -> float | None:
    """Convert a Digitraffic draught, which is published in decimetres, to metres."""
    decimetres = as_float(value, field="draught")
    if decimetres is None:
        return None
    return decimetres / 10.0
