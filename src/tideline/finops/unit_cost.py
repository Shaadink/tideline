"""Unit cost calculator (feature P5).

Computes USD per 1M events from Azure Cost Management data and
Databricks system tables. Used by the FinOps panel in the control tower.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

EVENTS_PER_UNIT: Final[int] = 1_000_000


@dataclass(frozen=True)
class UnitCost:
    """Cost per million events, broken down by component."""

    ingest_usd: float
    compute_usd: float
    storage_usd: float
    total_usd: float
    events_counted: int
    label: str


def compute_unit_cost(
    total_cost_usd: float,
    events_ingested: int,
    *,
    ingest_fraction: float = 0.15,
    compute_fraction: float = 0.65,
    storage_fraction: float = 0.20,
) -> UnitCost:
    """Compute unit cost per million events.

    Splits total Azure cost into ingest/compute/storage using the given
    fractions (defaults from typical TIDELINE workload profiling).
    """
    if events_ingested <= 0:
        return UnitCost(
            ingest_usd=0.0,
            compute_usd=0.0,
            storage_usd=0.0,
            total_usd=0.0,
            events_counted=0,
            label="no events",
        )

    scale = EVENTS_PER_UNIT / events_ingested
    total_per_m = total_cost_usd * scale

    return UnitCost(
        ingest_usd=round(total_per_m * ingest_fraction, 4),
        compute_usd=round(total_per_m * compute_fraction, 4),
        storage_usd=round(total_per_m * storage_fraction, 4),
        total_usd=round(total_per_m, 4),
        events_counted=events_ingested,
        label=f"${total_per_m:.2f} per 1M events",
    )


def compute_databricks_unit_cost(
    dbu_cost_usd: float,
    events_processed: int,
) -> UnitCost:
    """Compute unit cost from Databricks system table billing data."""
    if events_processed <= 0:
        return UnitCost(
            ingest_usd=0.0,
            compute_usd=0.0,
            storage_usd=0.0,
            total_usd=0.0,
            events_counted=0,
            label="no events (databricks)",
        )

    scale = EVENTS_PER_UNIT / events_processed
    total_per_m = dbu_cost_usd * scale

    return UnitCost(
        ingest_usd=0.0,
        compute_usd=round(total_per_m, 4),
        storage_usd=0.0,
        total_usd=round(total_per_m, 4),
        events_counted=events_processed,
        label=f"${total_per_m:.2f} per 1M events (databricks)",
    )
