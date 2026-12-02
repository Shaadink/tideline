"""aisstream.io community live AIS (feature D2).

A free, global, community-contributed websocket stream. Global coverage is why it is here — and
its sparseness is why it can never be the only feed: a gap in aisstream usually means nobody was
listening, not that a vessel went dark. Its licence also forbids redistributing raw positions, so
rows from this source are blocked from bulk and public exports by
``tideline.common.licences`` (see ``LIMITATIONS.md``).

Format notes that matter:

* the envelope is ``{"MessageType": ..., "MetaData": {...}, "Message": {"<MessageType>": {...}}}``
  with **PascalCase** keys, so the inner payload is nested under its own type name;
* ``MetaData.time_utc`` looks like ``2026-12-02 00:00:00.000000000 +0000 UTC`` — a Go
  ``time.Time`` rendering, with nine fractional digits and a trailing ``UTC`` word that
  ``datetime.fromisoformat`` cannot parse. It is normalised here;
* ``Message.PositionReport.Timestamp`` is the AIS second-of-minute field, not an epoch. Using it
  as an event time is the single easiest way to corrupt this feed;
* ``UserID`` is the MMSI inside the message body, while ``MetaData.MMSI`` carries it too; they
  can disagree when the upstream decoder is confused, and a disagreement is reported rather than
  silently resolved.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar, Final

from tideline.common.timeutil import to_epoch_ms
from tideline.ingest.adapters.base import (
    LiveAisAdapter,
    as_float,
    as_int,
    as_optional_int,
    as_text,
)
from tideline.ingest.envelope import EnvelopeFields

#: Message types that carry a usable vessel position or static block.
SUPPORTED_MESSAGE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "PositionReport",
        "ExtendedClassBPositionReport",
        "StandardClassBPositionReport",
        "ShipStaticData",
    }
)

MESSAGE_TYPE_CODES: Final[Mapping[str, int]] = {
    "PositionReport": 1,
    "StandardClassBPositionReport": 18,
    "ExtendedClassBPositionReport": 19,
    "ShipStaticData": 5,
}

_GO_TIME_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[ T]"
    r"(?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d+))?"
    r"\s*(?P<offset>[+-]\d{2}:?\d{2}|Z)?"
    r"(?:\s+\w+)?$"
)


def parse_aisstream_time(value: Any) -> int:
    """Parse ``MetaData.time_utc`` into epoch milliseconds.

    Handles the Go ``time.Time`` rendering with nanosecond precision and a trailing timezone
    name, which the standard library will not accept.

    Raises:
        ValueError: if absent or unrecognised.
    """
    if value is None:
        raise ValueError("MetaData.time_utc is missing")
    text = str(value).strip()
    if not text:
        raise ValueError("MetaData.time_utc is empty")

    match = _GO_TIME_RE.match(text)
    if match is None:
        raise ValueError(f"unrecognised aisstream timestamp: {value!r}")

    fraction = (match.group("frac") or "")[:6].ljust(6, "0")
    offset = match.group("offset") or "+0000"
    if offset == "Z":
        offset = "+0000"
    offset = offset.replace(":", "")

    stamp = f"{match.group('date')} {match.group('time')}.{fraction}{offset}"
    try:
        parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f%z")
    except ValueError as exc:
        raise ValueError(f"unrecognised aisstream timestamp: {value!r}") from exc
    return to_epoch_ms(parsed.astimezone(UTC))


class AisstreamAdapter(LiveAisAdapter):
    """Reads aisstream.io websocket messages."""

    source: ClassVar[str] = "aisstream"
    needs_credential: ClassVar[bool] = True

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Map one aisstream message onto canonical fields.

        Raises:
            ValueError: for an unsupported message type, a missing timestamp, or an MMSI that
                disagrees between the metadata and the message body.
        """
        message_type = str(payload.get("MessageType") or "").strip()
        if message_type not in SUPPORTED_MESSAGE_TYPES:
            raise ValueError(f"unsupported aisstream message type: {message_type!r}")

        metadata = payload.get("MetaData")
        meta: Mapping[str, Any] = metadata if isinstance(metadata, Mapping) else {}
        container = payload.get("Message")
        body_container: Mapping[str, Any] = container if isinstance(container, Mapping) else {}
        inner = body_container.get(message_type)
        body: Mapping[str, Any] = inner if isinstance(inner, Mapping) else {}

        mmsi = as_int(meta.get("MMSI", body.get("UserID")), field="MMSI")
        body_mmsi = as_optional_int(body.get("UserID"), field="UserID")
        if body_mmsi is not None and body_mmsi != mmsi:
            raise ValueError(
                f"MMSI disagreement: MetaData.MMSI={mmsi} but Message.UserID={body_mmsi}; "
                "the upstream decoder is inconsistent and the row must be quarantined"
            )

        lat = as_float(body.get("Latitude", meta.get("latitude")), field="Latitude")
        lon = as_float(body.get("Longitude", meta.get("longitude")), field="Longitude")

        return EnvelopeFields(
            mmsi=mmsi,
            event_ts_ms=parse_aisstream_time(meta.get("time_utc")),
            lat=lat,
            lon=lon,
            sog=as_float(body.get("Sog"), field="Sog"),
            cog=as_float(body.get("Cog"), field="Cog"),
            heading=_true_heading(body.get("TrueHeading")),
            rot=as_float(body.get("RateOfTurn"), field="RateOfTurn"),
            nav_status=as_optional_int(body.get("NavigationalStatus"), field="NavigationalStatus"),
            imo=_imo(body.get("ImoNumber")),
            call_sign=as_text(body.get("CallSign")),
            vessel_name=as_text(body.get("Name") or meta.get("ShipName")),
            ship_type=as_optional_int(body.get("Type"), field="Type"),
            flag=None,
            draught=as_float(body.get("MaximumStaticDraught"), field="MaximumStaticDraught"),
            destination=as_text(body.get("Destination")),
            # aisstream publishes ETA as month/day/hour/minute parts, not an instant.
            eta_ts_ms=None,
            message_type=MESSAGE_TYPE_CODES.get(message_type),
        )

    def subscription_message(
        self, api_key: str, bounding_boxes: list[list[list[float]]]
    ) -> dict[str, Any]:
        """Return the subscription frame aisstream expects on connect.

        Bounding boxes are ``[[[lat1, lon1], [lat2, lon2]], ...]`` — latitude first here, unlike
        GeoJSON. The API key is passed in, never read from the environment inside the adapter, so
        a credential cannot leak into a log line through this object.
        """
        return {
            "APIKey": api_key,
            "BoundingBoxes": bounding_boxes,
            "FilterMessageTypes": sorted(SUPPORTED_MESSAGE_TYPES),
        }


def _true_heading(value: Any) -> int | None:
    """Map the aisstream heading, which uses 511 for 'not available'."""
    heading = as_optional_int(value, field="TrueHeading")
    if heading is None or heading == 511:
        return None
    return heading


def _imo(value: Any) -> int | None:
    """Map an IMO of 0 to None: aisstream uses zero for 'not reported'."""
    imo = as_optional_int(value, field="ImoNumber")
    if imo in (None, 0):
        return None
    return imo
