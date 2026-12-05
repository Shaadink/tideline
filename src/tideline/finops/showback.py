"""Per-tenant showback and unit cost tracking (features P5, P6).

Usage counters per tenant: API calls, screening requests, events ingested,
storage bytes. Shown in the workbench and used for cost allocation.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Final

COST_PER_MILLION_EVENTS: Final[float] = 0.50
COST_PER_MILLION_API_CALLS: Final[float] = 1.00
COST_PER_GB_STORAGE: Final[float] = 0.023


@dataclass(slots=True)
class TenantUsage:
    """Usage counters for one tenant."""

    tenant_id: str
    api_calls: int = 0
    screening_requests: int = 0
    events_ingested: int = 0
    storage_bytes: int = 0
    period_start_ms: int = field(default_factory=lambda: int(time.time() * 1000))

    def record_api_call(self, count: int = 1) -> None:
        """Record API calls."""
        self.api_calls += count

    def record_screening(self, count: int = 1) -> None:
        """Record screening requests."""
        self.screening_requests += count

    def record_events(self, count: int = 1) -> None:
        """Record ingested events."""
        self.events_ingested += count

    def record_storage(self, bytes_: int) -> None:
        """Record storage usage."""
        self.storage_bytes = bytes_

    @property
    def estimated_cost_usd(self) -> float:
        """Estimated cost based on unit rates."""
        events_cost = (self.events_ingested / 1_000_000) * COST_PER_MILLION_EVENTS
        api_cost = (self.api_calls / 1_000_000) * COST_PER_MILLION_API_CALLS
        storage_cost = (self.storage_bytes / (1024**3)) * COST_PER_GB_STORAGE
        return round(events_cost + api_cost + storage_cost, 4)

    def to_row(self) -> dict[str, Any]:
        """Serialise for the workbench showback panel."""
        return {
            "tenant_id": self.tenant_id,
            "api_calls": self.api_calls,
            "screening_requests": self.screening_requests,
            "events_ingested": self.events_ingested,
            "storage_bytes": self.storage_bytes,
            "estimated_cost_usd": self.estimated_cost_usd,
            "period_start_ms": self.period_start_ms,
        }


class ShowbackTracker:
    """Tracks per-tenant usage for showback and cost allocation."""

    __slots__ = ("_tenants",)

    def __init__(self) -> None:
        self._tenants: dict[str, TenantUsage] = {}

    def get_or_create(self, tenant_id: str) -> TenantUsage:
        """Get or create usage counters for a tenant."""
        if tenant_id not in self._tenants:
            self._tenants[tenant_id] = TenantUsage(tenant_id=tenant_id)
        return self._tenants[tenant_id]

    def record_api_call(self, tenant_id: str, count: int = 1) -> None:
        """Record API calls for a tenant."""
        self.get_or_create(tenant_id).record_api_call(count)

    def record_screening(self, tenant_id: str, count: int = 1) -> None:
        """Record screening requests for a tenant."""
        self.get_or_create(tenant_id).record_screening(count)

    def record_events(self, tenant_id: str, count: int = 1) -> None:
        """Record ingested events for a tenant."""
        self.get_or_create(tenant_id).record_events(count)

    def all_usage(self) -> list[TenantUsage]:
        """Return usage for all tenants."""
        return list(self._tenants.values())

    def total_cost_usd(self) -> float:
        """Sum of all tenants' estimated costs."""
        return round(sum(u.estimated_cost_usd for u in self._tenants.values()), 4)

    @property
    def tenant_count(self) -> int:
        """Number of tenants tracked."""
        return len(self._tenants)
