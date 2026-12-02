"""Danish Maritime Authority historical AIS (feature D1).

The DMA publishes one zipped CSV per day (``aisdk-YYYY-MM-DD.csv``) covering Danish waters and
the western Baltic. It is the backbone of replay, backfill and the chaos scenarios because it is
free, dense, and has a stable schema.

Format notes that matter:

* the header's first column is ``# Timestamp`` and the timestamp is ``dd/mm/yyyy HH:MM:SS`` in
  **UTC** — a European day-first format, so parsing it with a month-first parser silently
  mis-dates everything after the twelfth of a month;
* ``Type of mobile`` distinguishes Class A, Class B, base stations, aids to navigation and SAR
  aircraft. Only vessel classes are vessels: a base station reporting its own fixed position
  would otherwise look like a permanently moored ship, and an aid to navigation would look like a
  vessel loitering forever;
* unknown numeric fields are the literal string ``Unknown`` or empty;
* ``Draught`` is absent for Class B, which carries no static draught at all.
"""

from __future__ import annotations

import csv
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Final

from tideline.common.timeutil import to_epoch_ms
from tideline.ingest.adapters.base import (
    HistoricalAisAdapter,
    as_float,
    as_int,
    as_optional_int,
    as_text,
)
from tideline.ingest.envelope import EnvelopeFields

#: ``Type of mobile`` values that are actual vessels.
VESSEL_MOBILE_TYPES: Final[frozenset[str]] = frozenset(
    {"Class A", "Class B", "Class B Vessel", "AtoN Vessel"}
)

#: Values the DMA uses for "no value".
BLANK_TOKENS: Final[frozenset[str]] = frozenset({"", "unknown", "undefined", "n/a", "na", "null"})

DMA_TIMESTAMP_FORMATS: Final[tuple[str, ...]] = (
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
)


def _clean(value: Any) -> Any:
    """Map the DMA's textual "no value" tokens to None, leaving everything else alone."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in BLANK_TOKENS:
        return None
    return text


def parse_dma_timestamp(value: Any) -> int:
    """Parse a DMA timestamp into epoch milliseconds (UTC).

    Raises:
        ValueError: if the value is absent or in no recognised format. Guessing a date format is
            how a whole day of positions ends up in the wrong month.
    """
    text = _clean(value)
    if text is None:
        raise ValueError("timestamp is missing")
    for fmt in DMA_TIMESTAMP_FORMATS:
        try:
            parsed = datetime.strptime(str(text), fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
        return to_epoch_ms(parsed)
    raise ValueError(f"unrecognised DMA timestamp: {value!r}")


class DmaAdapter(HistoricalAisAdapter):
    """Reads Danish Maritime Authority daily AIS CSV files."""

    source: ClassVar[str] = "dma"
    #: The DMA publishes the previous day's file, but within the file a receiver's own delivery
    #: delay is seconds. One minute reconstructs HOT-lane behaviour faithfully for replay.
    publication_delay_ms: ClassVar[int] = 60_000

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Map one DMA CSV row onto canonical fields.

        Raises:
            ValueError: for a missing MMSI or timestamp, or for a non-vessel mobile type.
        """
        mobile_type = _clean(payload.get("Type of mobile")) or ""
        if mobile_type and mobile_type not in VESSEL_MOBILE_TYPES:
            raise ValueError(f"not a vessel report: Type of mobile={mobile_type!r}")

        event_ts_ms = parse_dma_timestamp(payload.get("# Timestamp") or payload.get("Timestamp"))

        return EnvelopeFields(
            mmsi=as_int(_clean(payload.get("MMSI")), field="MMSI"),
            event_ts_ms=event_ts_ms,
            lat=as_float(_clean(payload.get("Latitude")), field="Latitude"),
            lon=as_float(_clean(payload.get("Longitude")), field="Longitude"),
            sog=as_float(_clean(payload.get("SOG")), field="SOG"),
            cog=as_float(_clean(payload.get("COG")), field="COG"),
            heading=as_optional_int(_clean(payload.get("Heading")), field="Heading"),
            rot=as_float(_clean(payload.get("ROT")), field="ROT"),
            nav_status=_nav_status_code(_clean(payload.get("Navigational status"))),
            imo=as_optional_int(_clean(payload.get("IMO")), field="IMO"),
            call_sign=as_text(_clean(payload.get("Callsign"))),
            vessel_name=as_text(_clean(payload.get("Name"))),
            ship_type=_ship_type_code(_clean(payload.get("Ship type"))),
            flag=None,  # the DMA does not publish a flag; it is derived from the MMSI MID
            draught=as_float(_clean(payload.get("Draught")), field="Draught"),
            destination=as_text(_clean(payload.get("Destination"))),
            eta_ts_ms=None,
            message_type=1 if mobile_type == "Class A" else 18,
        )

    def read_rows(self, handle: Any) -> Iterator[Mapping[str, Any]]:
        """Yield rows from an open DMA CSV file."""
        reader = csv.DictReader(handle)
        for row in reader:
            yield {key: value for key, value in row.items() if key is not None}

    def read_file(self, path: Path, *, receiver: str | None = None) -> Iterator[Any]:
        """Yield deliveries from a DMA CSV file on disk."""
        with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
            yield from self.deliveries_from_rows(self.read_rows(handle), receiver=receiver)


#: DMA publishes navigational status as text; ITU-R M.1371 numbers them.
NAV_STATUS_BY_NAME: Final[Mapping[str, int]] = {
    "under way using engine": 0,
    "at anchor": 1,
    "not under command": 2,
    "restricted manoeuvrability": 3,
    "constrained by her draught": 4,
    "moored": 5,
    "aground": 6,
    "engaged in fishing": 7,
    "under way sailing": 8,
    "reserved for future use [9]": 9,
    "reserved for future use [10]": 10,
    "reserved for future use [11]": 11,
    "reserved for future use [12]": 12,
    "reserved for future use [13]": 13,
    "ais-sart": 14,
    "unknown value": None,  # type: ignore[dict-item]
}

#: DMA publishes ship type as text; these are the ITU ranges the detectors care about.
SHIP_TYPE_BY_NAME: Final[Mapping[str, int]] = {
    "tanker": 80,
    "cargo": 70,
    "passenger": 60,
    "fishing": 30,
    "tug": 52,
    "towing": 31,
    "dredging": 33,
    "diving": 34,
    "military": 35,
    "sailing": 36,
    "pleasure": 37,
    "high speed craft": 40,
    "pilot": 50,
    "search and rescue": 51,
    "port tender": 53,
    "anti-pollution": 54,
    "law enforcement": 55,
    "medical": 58,
    "undefined": None,  # type: ignore[dict-item]
    "other": 90,
    "not party to conflict": 59,
    "reserved": None,  # type: ignore[dict-item]
    "wing in ground": 20,
    "spare": None,  # type: ignore[dict-item]
}


def _nav_status_code(value: Any) -> int | None:
    """Map a DMA navigational-status label to its ITU code, or None when unmapped."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text.isdigit():
        code = int(text)
        return code if 0 <= code <= 15 else None
    return NAV_STATUS_BY_NAME.get(text)


def _ship_type_code(value: Any) -> int | None:
    """Map a DMA ship-type label to a representative ITU code, or None when unmapped.

    The mapping is deliberately coarse: the detectors only need the tanker and cargo ranges, and
    inventing a precise sub-type from a text label would be fabricating precision the source does
    not have.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if text.isdigit():
        code = int(text)
        return code if 0 <= code <= 255 else None
    return SHIP_TYPE_BY_NAME.get(text)
