"""Source adapters and their registry (features D1, D2).

Adding a source is three steps and no more: write an adapter, register it in
:data:`ADAPTER_CLASSES`, and give it a licence entry in :mod:`tideline.common.licences`. Identity,
normalisation, validation, dispositions and provenance are never touched.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from tideline.common.timeutil import Clock
from tideline.ingest.adapters.aishub import AishubAdapter
from tideline.ingest.adapters.aisstream import AisstreamAdapter
from tideline.ingest.adapters.base import (
    AisAdapter,
    FeedHealth,
    HistoricalAisAdapter,
    LiveAisAdapter,
)
from tideline.ingest.adapters.digitraffic import DigitrafficAdapter
from tideline.ingest.adapters.dma import DmaAdapter
from tideline.ingest.adapters.kystverket import KystverketAdapter
from tideline.ingest.adapters.marinecadastre import MarineCadastreAdapter

__all__ = [
    "ADAPTER_CLASSES",
    "AisAdapter",
    "AishubAdapter",
    "AisstreamAdapter",
    "DigitrafficAdapter",
    "DmaAdapter",
    "FeedHealth",
    "HistoricalAisAdapter",
    "KystverketAdapter",
    "LiveAisAdapter",
    "MarineCadastreAdapter",
    "build_adapters",
    "build_extractors",
    "historical_sources",
    "live_sources",
]

#: Every adapter, keyed by its registered source id.
ADAPTER_CLASSES: Final[Mapping[str, type[AisAdapter]]] = {
    DmaAdapter.source: DmaAdapter,
    MarineCadastreAdapter.source: MarineCadastreAdapter,
    DigitrafficAdapter.source: DigitrafficAdapter,
    KystverketAdapter.source: KystverketAdapter,
    AisstreamAdapter.source: AisstreamAdapter,
    AishubAdapter.source: AishubAdapter,
}


def build_adapters(*, clock: Clock | None = None) -> dict[str, AisAdapter]:
    """Instantiate every adapter."""
    return {source: cls(clock=clock) for source, cls in ADAPTER_CLASSES.items()}


def build_extractors(*, clock: Clock | None = None) -> dict[str, AisAdapter]:
    """Return the extractor map the ingest boundary needs.

    Every registered source is included, even those whose live fetch needs a credential: a
    delivery that arrives from a replay or a chaos scenario must still be extractable, and a
    missing extractor is treated as a deployment fault rather than bad data.
    """
    return build_adapters(clock=clock)


def live_sources() -> list[str]:
    """Return the ids of adapters that stream live data, sorted."""
    return sorted(source for source, cls in ADAPTER_CLASSES.items() if cls.live)


def historical_sources() -> list[str]:
    """Return the ids of adapters that read historical files, sorted."""
    return sorted(source for source, cls in ADAPTER_CLASSES.items() if cls.historical)
