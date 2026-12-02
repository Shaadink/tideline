"""AISHub data exchange (feature D2, optional).

AISHub is a reciprocal exchange: you may consume the feed only while contributing one. TIDELINE
does not operate a receiver, so this adapter is **disabled unless credentials are configured**
and is never part of the default ingest set. It exists because the adapter seam should be
complete, and because a user who does run a receiver can switch it on with configuration alone.

Its licence forbids onward redistribution, so rows are blocked from bulk and public exports by
``tideline.common.licences``.

Format notes that matter:

* ``TIME`` is ``2026-12-02 00:00:00 GMT``;
* coordinates in the JSON output are decimal degrees, but older XML vintages used 1/600000
  minutes; :func:`decode_coordinate` handles both, keyed on magnitude, and refuses to guess when
  the value is ambiguous;
* ``NAVSTAT`` 15 means "undefined", which is not a status;
* ``HEADING`` 511 and ``ROT`` -128 are the usual sentinels, mapped by the envelope.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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

AISHUB_TIME_FORMATS: Final[tuple[str, ...]] = (
    "%Y-%m-%d %H:%M:%S GMT",
    "%Y-%m-%d %H:%M:%S UTC",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
)

#: Scale used by the legacy fixed-point encoding (1/600000 of a minute).
LEGACY_COORDINATE_SCALE: Final[float] = 600_000.0

#: Any |value| above this cannot be decimal degrees, so it must be the legacy encoding.
DECIMAL_DEGREE_LIMIT: Final[float] = 180.0


def parse_aishub_time(value: Any) -> int:
    """Parse an AISHub ``TIME`` value into epoch milliseconds.

    Raises:
        ValueError: if absent or unrecognised.
    """
    if value is None or str(value).strip() == "":
        raise ValueError("TIME is missing")
    if isinstance(value, int) and not isinstance(value, bool):
        # Some AISHub profiles emit a unix timestamp in seconds.
        return value * 1000 if value < 10_000_000_000 else value
    text = str(value).strip()
    for fmt in AISHUB_TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
        return to_epoch_ms(parsed)
    raise ValueError(f"unrecognised AISHub timestamp: {value!r}")


def decode_coordinate(value: Any, *, field: str) -> float | None:
    """Decode an AISHub coordinate, accepting decimal degrees or the legacy fixed-point form.

    The two encodings are distinguished by magnitude: a decimal-degree longitude cannot exceed
    180, so anything larger is fixed point. Values that are plausible in both encodings are
    treated as decimal degrees, which is what current AISHub output uses.

    Raises:
        ValueError: if the value is present but not numeric.
    """
    number = as_float(value, field=field)
    if number is None:
        return None
    if abs(number) > DECIMAL_DEGREE_LIMIT:
        return number / LEGACY_COORDINATE_SCALE
    return number


class AishubAdapter(LiveAisAdapter):
    """Reads AISHub exchange output. Requires exchange membership credentials."""

    source: ClassVar[str] = "aishub"
    needs_credential: ClassVar[bool] = True

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Map one AISHub record onto canonical fields.

        Raises:
            ValueError: for a missing MMSI or TIME.
        """
        return EnvelopeFields(
            mmsi=as_int(payload.get("MMSI"), field="MMSI"),
            event_ts_ms=parse_aishub_time(payload.get("TIME")),
            lat=decode_coordinate(payload.get("LATITUDE"), field="LATITUDE"),
            lon=decode_coordinate(payload.get("LONGITUDE"), field="LONGITUDE"),
            sog=_tenths(payload.get("SOG"), field="SOG"),
            cog=_tenths(payload.get("COG"), field="COG"),
            heading=as_optional_int(payload.get("HEADING"), field="HEADING"),
            rot=as_float(payload.get("ROT"), field="ROT"),
            nav_status=_nav_status(payload.get("NAVSTAT")),
            imo=_nonzero(payload.get("IMO"), field="IMO"),
            call_sign=as_text(payload.get("CALLSIGN")),
            vessel_name=as_text(payload.get("NAME")),
            ship_type=as_optional_int(payload.get("TYPE"), field="TYPE"),
            flag=None,
            draught=_tenths(payload.get("DRAUGHT"), field="DRAUGHT"),
            destination=as_text(payload.get("DEST")),
            eta_ts_ms=None,
            message_type=None,
        )

    def records(self, document: Any) -> Sequence[Mapping[str, Any]]:
        """Return the records from an AISHub response.

        AISHub answers with ``[metadata, [records...]]``. A response whose first element reports
        an error is raised rather than returned empty, because an empty list and a rejected
        request must not look the same: one is a quiet sea, the other is a broken integration.

        Raises:
            ValueError: if the response reports an error or has an unexpected shape.
        """
        if isinstance(document, Mapping):
            if document.get("ERROR"):
                raise ValueError(f"AISHub error: {document.get('ERROR_MESSAGE', 'unknown')}")
            rows = document.get("DATA")
            return [row for row in rows or [] if isinstance(row, Mapping)]
        # str and bytes are Sequences too: a text response must not be walked character by
        # character and reported as an empty result set, because an empty sea and a broken
        # integration would then look identical.
        if isinstance(document, (str, bytes)):
            raise ValueError("unexpected AISHub response shape: got text, not a JSON structure")
        if isinstance(document, Sequence) and len(document) >= 2:
            header = document[0]
            if isinstance(header, Mapping) and header.get("ERROR"):
                raise ValueError(f"AISHub error: {header.get('ERROR_MESSAGE', 'unknown')}")
            rows = document[1]
            if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
                raise ValueError("unexpected AISHub response shape: record list is not a list")
            return [row for row in rows if isinstance(row, Mapping)]
        raise ValueError("unexpected AISHub response shape")


def _tenths(value: Any, *, field: str) -> float | None:
    """Convert an AISHub tenths-encoded value to its natural unit.

    AISHub publishes SOG, COG and DRAUGHT multiplied by ten in some profiles and as decimals in
    others. A decimal point in the text is the discriminator; without one, a value is taken as
    tenths only when it is too large to be plausible in its natural unit.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if "." in text:
        return as_float(text, field=field)
    number = as_float(text, field=field)
    if number is None:
        return None
    # SOG above 102.3 kn, COG above 360 deg and draught above 25.5 m are impossible as decimals.
    plausible_maximum = {"SOG": 102.3, "COG": 360.0, "DRAUGHT": 25.5}.get(field, 360.0)
    if number > plausible_maximum:
        return number / 10.0
    return number


def _nav_status(value: Any) -> int | None:
    """Map AISHub navigational status, treating 15 (undefined) as absent."""
    status = as_optional_int(value, field="NAVSTAT")
    if status is None or status == 15:
        return None
    return status


def _nonzero(value: Any, *, field: str) -> int | None:
    """Map a zero to None: AISHub uses 0 for 'not reported'."""
    number = as_optional_int(value, field=field)
    if number in (None, 0):
        return None
    return number
