"""TIDELINE — maritime dark-fleet, sanctions and voyage-risk intelligence.

Package layout (see ``CLAUDE.md`` section 7):

``common``
    Configuration, deterministic hashing, time helpers, licences, logging, OpenTelemetry.
``ingest``
    Source adapters, the canonical envelope, validation, dispositions and quarantine.
``reference``
    Sanctions snapshots, ports, zones tessellated to H3, Wikidata, port-state control, weather.
``streaming``
    Lane routing, Bronze/Silver/Gold, the per-vessel stateful processor and late corrections.
``detect``
    The deterministic, versioned detectors.
``ledger``
    The bitemporal sanctions ledger (valid time x system time).
``entity``
    IMO-anchored identity history, the entity graph and fuzzy name screening.
``scoring``
    Explainable composite risk scoring and the asynchronous ML model.
``chaos``
    Deterministic fault injection, the truth ledger and scenarios 1-11.
``oracle``
    The independent DuckDB oracle, the three pillars and proof receipts.
``tenancy``
    Row-level security, OPA, per-tenant crypto and regulator shares.
``evidence``
    Signed, reproducible evidence packs.
``api``
    The FastAPI screening and monitoring surface.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
