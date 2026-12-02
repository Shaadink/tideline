"""Norwegian Coastal Administration (Kystverket) / BarentsWatch AIS (feature D2).

Kystverket publishes Norwegian coastal and Barents Sea AIS under NLOD 2.0. The geography is the
reason it is here: the Barents and the Norwegian Sea are where shadow-fleet tankers transit and
where terrestrial coverage thins out fast, which is exactly where a dark gap is ambiguous and the
coverage model has to be honest about it.

Format notes that matter:

* ``msgtime`` is ISO-8601 **with** an offset (``2026-12-02T00:00:00+00:00`` or ``...Z``) — unlike
  MarineCadastre, so it must be parsed as an aware timestamp and converted, not assumed UTC;
* field names are spelled out (``speedOverGround``, ``courseOverGround``, ``trueHeading``);
* ``messageType`` is a string (``PositionReport``, ``StaticData``), not a number;
* static data arrives as separate messages, so a position report carries no name or IMO.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar, Final

from tideline.common.timeutil import TimeError, parse_iso, to_epoch_ms
from tideline.ingest.adapters.base import (
    LiveAisAdapter,
    as_float,
    as_int,
    as_optional_int,
    as_text,
)
from tideline.ingest.envelope import EnvelopeFields

#: Message types that carry a position.
POSITION_MESSAGE_TYPES: Final[frozenset[str]] = frozenset(
    {"positionreport", "position", "extendedclassbposition", "classbposition"}
)

#: Message types that carry static and voyage data.
STATIC_MESSAGE_TYPES: Final[frozenset[str]] = frozenset(
    {"staticdata", "static", "shipstaticdata", "staticdatareport"}
)

MESSAGE_TYPE_CODES: Final[Mapping[str, int]] = {
    "positionreport": 1,
    "position": 1,
    "classbposition": 18,
    "extendedclassbposition": 19,
    "staticdata": 5,
    "shipstaticdata": 5,
    "static": 5,
    "staticdatareport": 24,
}


class KystverketAdapter(LiveAisAdapter):
    """Reads Kystverket / BarentsWatch AIS messages."""

    source: ClassVar[str] = "kystverket"

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Map one Kystverket AIS message onto canonical fields.

        Raises:
            ValueError: for a missing MMSI or ``msgtime``, or for a message type that is neither
                a position nor static data (a base-station or safety message is not a vessel
                report and must not be turned into one).
        """
        raw_type = str(payload.get("messageType") or "").strip().lower()
        if raw_type and raw_type not in POSITION_MESSAGE_TYPES | STATIC_MESSAGE_TYPES:
            raise ValueError(f"not a vessel position or static message: {raw_type!r}")

        msgtime = payload.get("msgtime") or payload.get("msgTime")
        if msgtime is None:
            raise ValueError("msgtime is missing")

        return EnvelopeFields(
            mmsi=as_int(payload.get("mmsi"), field="mmsi"),
            event_ts_ms=to_epoch_ms(parse_iso(str(msgtime))),
            lat=as_float(payload.get("latitude"), field="latitude"),
            lon=as_float(payload.get("longitude"), field="longitude"),
            sog=as_float(payload.get("speedOverGround"), field="speedOverGround"),
            cog=as_float(payload.get("courseOverGround"), field="courseOverGround"),
            heading=as_optional_int(payload.get("trueHeading"), field="trueHeading"),
            rot=as_float(payload.get("rateOfTurn"), field="rateOfTurn"),
            nav_status=as_optional_int(
                payload.get("navigationalStatus"), field="navigationalStatus"
            ),
            imo=as_optional_int(payload.get("imoNumber") or payload.get("imo"), field="imoNumber"),
            call_sign=as_text(payload.get("callSign")),
            vessel_name=as_text(payload.get("name") or payload.get("shipName")),
            ship_type=as_optional_int(
                payload.get("shipType") or payload.get("shipAndCargoType"), field="shipType"
            ),
            flag=as_text(payload.get("flag")),
            draught=as_float(
                payload.get("draught") or payload.get("maximumDraught"), field="draught"
            ),
            destination=as_text(payload.get("destination")),
            eta_ts_ms=_eta_ms(payload.get("eta")),
            message_type=MESSAGE_TYPE_CODES.get(raw_type),
        )


def _eta_ms(value: Any) -> int | None:
    """Parse an ETA that may be an ISO string or already epoch milliseconds."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return to_epoch_ms(parse_iso(text))
    except (TimeError, ValueError):
        # An unparseable ETA is crew-keyed free text; it must not cost us a valid position.
        return None
