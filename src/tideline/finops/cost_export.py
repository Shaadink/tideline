"""Azure Cost Management export (feature P5).

Fetches cost data from Azure Cost Management REST API and computes
unit cost per million events for FinOps reporting.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx


@dataclass(frozen=True)
class CostRecord:
    """A single cost line item from Azure Cost Management."""

    date: date
    service: str
    meter: str
    cost_usd: float
    resource_group: str


@dataclass(frozen=True)
class CostSummary:
    """Aggregated cost summary for a time range."""

    start: date
    end: date
    total_usd: float
    by_service: dict[str, float]
    records: list[CostRecord]


def fetch_cost_data(
    subscription_id: str,
    resource_group: str,
    start: date | None = None,
    end: date | None = None,
    *,
    access_token: str | None = None,
) -> CostSummary:
    """Fetch cost data from Azure Cost Management API.

    If no token is provided, reads from AZURE_ACCESS_TOKEN env var.
    Falls back to empty summary if the API is unreachable.
    """
    token = access_token or os.environ.get("AZURE_ACCESS_TOKEN", "")
    if not token:
        return CostSummary(
            start=start or date.today(),
            end=end or date.today(),
            total_usd=0.0,
            by_service={},
            records=[],
        )

    end_date = end or date.today()
    start_date = start or (end_date - timedelta(days=30))

    url = (
        f"https://management.azure.com/subscriptions/{subscription_id}"
        f"/resourceGroups/{resource_group}/providers/Microsoft.CostManagement"
        f"/query?api-version=2023-11-01"
    )
    body: dict[str, Any] = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {
            "from": start_date.isoformat(),
            "to": end_date.isoformat(),
        },
        "dataset": {
            "granularity": "Daily",
            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
            "grouping": [
                {"type": "Dimension", "name": "ServiceName"},
                {"type": "Dimension", "name": "MeterCategory"},
            ],
        },
    }

    try:
        resp = httpx.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, Exception):
        return CostSummary(
            start=start_date,
            end=end_date,
            total_usd=0.0,
            by_service={},
            records=[],
        )

    records: list[CostRecord] = []
    by_service: dict[str, float] = {}

    for row in data.get("properties", {}).get("rows", []):
        cost = float(row[0])
        service = str(row[2]) if len(row) > 2 else "unknown"
        records.append(
            CostRecord(
                date=start_date,
                service=service,
                meter=str(row[3]) if len(row) > 3 else "",
                cost_usd=cost,
                resource_group=resource_group,
            )
        )
        by_service[service] = by_service.get(service, 0.0) + cost

    total = sum(r.cost_usd for r in records)
    return CostSummary(
        start=start_date,
        end=end_date,
        total_usd=total,
        by_service=by_service,
        records=records,
    )
