"""Adapters for TIDELINE's own generated feeds: the chaos engine and the demo storyline.

These are the only adapters whose payloads are already canonical, because the generator writes
them in the platform's own field names. They still go through the ordinary adapter contract rather
than being injected past it: a chaos run that skipped extraction and validation would be testing
a pipeline nobody ships.

Nothing here repairs a payload. The chaos engine deliberately emits broken ones, and the boundary
has to be the thing that rejects them, with a cause.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, ClassVar

from tideline.ingest.adapters.base import AisAdapter
from tideline.ingest.envelope import EnvelopeFields, RawDelivery


class CanonicalPayloadAdapter(AisAdapter):
    """Maps an already-canonical payload onto :class:`EnvelopeFields`.

    The mapping is deliberately literal: every field is read by its canonical name and nothing is
    defaulted, coerced or inferred. A payload missing its ``mmsi`` raises ``KeyError``, which the
    boundary turns into a parse quarantine - which is exactly what a damaged synthetic message is
    meant to prove.
    """

    historical: ClassVar[bool] = True

    def extract(self, payload: Mapping[str, Any]) -> EnvelopeFields:
        """Return the canonical fields carried by a generated payload."""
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

    def received_ts_ms(self, event_ts_ms: int | None = None) -> int:
        """Return the delivery time: the event time, since a generator supplies its own.

        Reading the wall clock here would make every generated run non-reproducible, and would
        mark a whole replayed scenario DEFERRED because its event times are in the past.
        """
        if event_ts_ms is None:
            return self._clock.now_ms()
        return event_ts_ms

    def fetch(self, payloads: Iterator[Mapping[str, Any]]) -> Iterator[RawDelivery]:
        """Wrap an iterable of generated payloads as deliveries, in order."""
        for sequence, payload in enumerate(payloads):
            event_ts_ms = payload.get("event_ts_ms")
            yield self.deliver(
                payload,
                sequence=sequence,
                received_ts_ms=self.received_ts_ms(
                    event_ts_ms if isinstance(event_ts_ms, int) else None
                ),
            )


class ChaosAdapter(CanonicalPayloadAdapter):
    """The chaos engine's feed (SYNTHETIC fidelity, architecture rule 9)."""

    source: ClassVar[str] = "chaos"


class DemoAdapter(CanonicalPayloadAdapter):
    """The demo storyline's feed (SYNTHETIC fidelity, architecture rule 9)."""

    source: ClassVar[str] = "demo"
