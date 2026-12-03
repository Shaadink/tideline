"""Deterministic builders shared by the test suite.

Nothing here is random: every value is derived from its inputs, so a failing test can be
reproduced from its parameters alone.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from tests.conftest import T0
from tideline.common.timeutil import MS_PER_MINUTE, to_epoch_ms
from tideline.ingest.envelope import AisPosition, EnvelopeFields, RawDelivery, build_envelope
from tideline.ingest.validate import FieldExtractor
from tideline.streaming.silver import SilverNormaliser, SilverRow
from tideline.streaming.vessel_processor import TrackPoint

#: Reference event time used across the suite.
T0_MS: int = to_epoch_ms(T0)


class PassthroughExtractor(FieldExtractor):
    """Maps an already-canonical payload onto :class:`EnvelopeFields`.

    Used by module 2 tests, which are about validation and identity rather than about any
    particular source format. Real sources get their own adapters in module 3.
    """

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Return the envelope fields taken verbatim from a canonical payload."""
        return EnvelopeFields(
            mmsi=payload["mmsi"],
            event_ts_ms=payload["event_ts_ms"],
            lat=payload.get("lat"),
            lon=payload.get("lon"),
            sog=payload.get("sog"),
            cog=payload.get("cog"),
            heading=payload.get("heading"),
            rot=payload.get("rot"),
            nav_status=payload.get("nav_status"),
            imo=payload.get("imo"),
            call_sign=payload.get("call_sign"),
            vessel_name=payload.get("vessel_name"),
            ship_type=payload.get("ship_type"),
            flag=payload.get("flag"),
            draught=payload.get("draught"),
            destination=payload.get("destination"),
            eta_ts_ms=payload.get("eta_ts_ms"),
            message_type=payload.get("message_type"),
        )


class ExplodingExtractor(FieldExtractor):
    """An extractor that always fails, to prove extraction errors become a parse quarantine."""

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Always raise."""
        raise ValueError("synthetic extraction failure")


def ais_payload(
    *,
    mmsi: int = 219000001,
    event_ts_ms: int = T0_MS,
    lat: float | None = 55.6761,
    lon: float | None = 12.5683,
    sog: float | None = 11.4,
    cog: float | None = 183.2,
    **overrides: Any,
) -> dict[str, Any]:
    """Return a canonical AIS payload with sensible Danish-waters defaults."""
    payload: dict[str, Any] = {
        "mmsi": mmsi,
        "event_ts_ms": event_ts_ms,
        "lat": lat,
        "lon": lon,
        "sog": sog,
        "cog": cog,
        "heading": 183,
        "nav_status": 0,
        "ship_type": 80,
        "message_type": 1,
    }
    payload.update(overrides)
    return {key: value for key, value in payload.items() if value is not None}


def delivery(
    *,
    source: str = "dma",
    payload: Mapping[str, Any] | None = None,
    delay_minutes: float = 1.0,
    receiver: str | None = "station-01",
    sequence: int | None = None,
) -> RawDelivery:
    """Return a :class:`RawDelivery` whose received time is *delay_minutes* after the event."""
    body = dict(payload) if payload is not None else ais_payload()
    event_ts_ms = int(body.get("event_ts_ms", T0_MS))
    return RawDelivery(
        source=source,
        payload=body,
        received_ts_ms=event_ts_ms + int(delay_minutes * MS_PER_MINUTE),
        receiver=receiver,
        sequence=sequence,
    )


def extractors() -> dict[str, FieldExtractor]:
    """Return a passthrough extractor for every source the tests use."""
    shared = PassthroughExtractor()
    return dict.fromkeys(
        ("dma", "marinecadastre", "digitraffic", "kystverket", "aisstream", "chaos", "demo"), shared
    )


def envelope(
    *,
    source: str = "dma",
    delay_minutes: float = 1.0,
    receiver: str | None = "station-01",
    keep_raw_payload: bool = False,
    **payload_overrides: Any,
) -> AisPosition:
    """Return a canonical :class:`AisPosition` built the way ingest builds one.

    Goes through the real extractor and :func:`build_envelope`, so identity, sentinel mapping and
    provenance are all exactly what the pipeline would have produced. Streaming tests need
    envelopes rather than deliveries, but must not hand-construct them: a hand-made envelope could
    carry an ``event_id`` no hashing rule would ever produce.
    """
    body = ais_payload(**payload_overrides)
    raw = delivery(source=source, payload=body, delay_minutes=delay_minutes, receiver=receiver)
    fields = PassthroughExtractor().extract(body)
    return build_envelope(raw, fields, keep_raw_payload=keep_raw_payload)


def track(
    *,
    mmsi: int = 219000001,
    start_ts_ms: int = T0_MS,
    step_seconds: int = 60,
    count: int = 5,
    lat: float = 55.6761,
    lon: float = 12.5683,
    lat_step: float = 0.01,
    **overrides: Any,
) -> list[AisPosition]:
    """Return a deterministic ascending-time track for one vessel."""
    return [
        envelope(
            mmsi=mmsi,
            event_ts_ms=start_ts_ms + index * step_seconds * 1_000,
            lat=lat + index * lat_step,
            lon=lon,
            **overrides,
        )
        for index in range(count)
    ]


def silver_rows(
    envelopes: Sequence[AisPosition], *, normaliser: SilverNormaliser | None = None
) -> list[SilverRow]:
    """Normalise envelopes into Silver rows through the real normaliser.

    Streaming tests need Silver rows, and building them by hand would let a test assert on a row
    the pipeline could never produce — the wrong enrichment, or an impossible combination of
    suppressions.
    """
    engine = SilverNormaliser() if normaliser is None else normaliser
    return [engine.normalise(item) for item in envelopes]


def track_points(
    specs: Sequence[Mapping[str, Any]],
    *,
    mmsi: int = 219000001,
    start_ts_ms: int = T0_MS,
    normaliser: SilverNormaliser | None = None,
    **common: Any,
) -> list[TrackPoint]:
    """Build retained track points the way the pipeline builds them.

    Each spec is an AIS payload override plus ``minutes``, its offset from *start_ts_ms*. The
    payloads go through the real envelope builder and the real Silver normaliser, so a detector
    test can never assert against a point the pipeline could not have produced - the wrong
    enrichment, a sentinel that should have become null, or an impossible combination of fields.

    Points with no position are dropped, exactly as the processor drops them.
    """
    envelopes = []
    for spec in specs:
        payload: dict[str, Any] = dict(common)
        payload.update(spec)
        minutes = float(payload.pop("minutes", 0))
        envelopes.append(
            envelope(
                mmsi=mmsi,
                event_ts_ms=start_ts_ms + int(minutes * MS_PER_MINUTE),
                **payload,
            )
        )
    rows = silver_rows(envelopes, normaliser=normaliser)
    points = [TrackPoint.from_row(row) for row in rows]
    return [point for point in points if point is not None]
