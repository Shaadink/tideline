"""US MarineCadastre (NOAA/BOEM) historical AIS (feature D1).

MarineCadastre publishes one zipped CSV per day (``AIS_YYYY_MM_DD.zip``) covering US coastal
waters, the Great Lakes and Hawaii. Public domain, dense, and a useful second geography: it keeps
the detectors honest about behaviour that is normal in one region and unusual in another.

Format notes that matter:

* ``BaseDateTime`` is ISO-like but **carries no timezone** (``2026-12-02T00:00:00``) and is UTC;
  parsing it as local time would shift every position by the reader's offset;
* ``VesselType`` is already an ITU numeric code, unlike the DMA's text labels;
* ``Draft`` (US spelling) is the draught, and 0 means "not reported", handled by the envelope;
* ``Status`` is the numeric navigational status, with empty meaning absent;
* rows for a vessel with no AIS static message carry an empty ``VesselName`` and ``IMO``.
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

MC_TIMESTAMP_FORMATS: Final[tuple[str, ...]] = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
)

#: MarineCadastre prefixes IMO numbers with "IMO" in some vintages.
IMO_PREFIX: Final[str] = "IMO"


def parse_marinecadastre_timestamp(value: Any) -> int:
    """Parse a MarineCadastre ``BaseDateTime`` as UTC epoch milliseconds.

    Raises:
        ValueError: if absent or unrecognised.
    """
    if value is None or str(value).strip() == "":
        raise ValueError("BaseDateTime is missing")
    text = str(value).strip()
    for fmt in MC_TIMESTAMP_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
        return to_epoch_ms(parsed)
    raise ValueError(f"unrecognised MarineCadastre timestamp: {value!r}")


def parse_imo(value: Any) -> int | None:
    """Parse an IMO number that may carry an ``IMO`` prefix, returning None when absent."""
    if value is None:
        return None
    text = str(value).strip().upper()
    if not text:
        return None
    if text.startswith(IMO_PREFIX):
        text = text[len(IMO_PREFIX) :].strip()
    if not text:
        return None
    return as_optional_int(text, field="IMO")


class MarineCadastreAdapter(HistoricalAisAdapter):
    """Reads MarineCadastre daily AIS CSV files."""

    source: ClassVar[str] = "marinecadastre"
    publication_delay_ms: ClassVar[int] = 60_000

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Map one MarineCadastre CSV row onto canonical fields.

        Raises:
            ValueError: for a missing MMSI or timestamp.
        """
        return EnvelopeFields(
            mmsi=as_int(payload.get("MMSI"), field="MMSI"),
            event_ts_ms=parse_marinecadastre_timestamp(payload.get("BaseDateTime")),
            lat=as_float(payload.get("LAT"), field="LAT"),
            lon=as_float(payload.get("LON"), field="LON"),
            sog=as_float(payload.get("SOG"), field="SOG"),
            cog=as_float(payload.get("COG"), field="COG"),
            heading=as_optional_int(payload.get("Heading"), field="Heading"),
            rot=None,  # MarineCadastre does not publish rate of turn
            nav_status=as_optional_int(payload.get("Status"), field="Status"),
            imo=parse_imo(payload.get("IMO")),
            call_sign=as_text(payload.get("CallSign")),
            vessel_name=as_text(payload.get("VesselName")),
            ship_type=as_optional_int(payload.get("VesselType"), field="VesselType"),
            flag=None,
            draught=as_float(payload.get("Draft"), field="Draft"),
            destination=None,  # not published
            eta_ts_ms=None,
            message_type=_message_type(payload.get("TransceiverClass")),
        )

    def read_rows(self, handle: Any) -> Iterator[Mapping[str, Any]]:
        """Yield rows from an open MarineCadastre CSV file."""
        reader = csv.DictReader(handle)
        for row in reader:
            yield {
                key: (value if value not in ("", None) else None)
                for key, value in row.items()
                if key is not None
            }

    def read_file(self, path: Path, *, receiver: str | None = None) -> Iterator[Any]:
        """Yield deliveries from a MarineCadastre CSV file on disk."""
        with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
            yield from self.deliveries_from_rows(self.read_rows(handle), receiver=receiver)


def _message_type(transceiver_class: Any) -> int | None:
    """Map the transceiver class to a representative AIS message type."""
    if transceiver_class is None:
        return None
    text = str(transceiver_class).strip().upper()
    if text.startswith("A"):
        return 1
    if text.startswith("B"):
        return 18
    return None
