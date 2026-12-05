"""Physical isolation provisioning (feature T4).

Per-tenant schema, storage bucket and encryption key provisioned by script.
This module defines the isolation manifest and a provisioning plan — actual
cloud resource creation happens in the infra layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from tideline.common.errors import TidelineError


class IsolationError(TidelineError):
    """A tenant isolation operation failed."""

    code = "isolation_error"


class IsolationLevel(StrEnum):
    """How strongly a tenant's data is separated."""

    SHARED = "SHARED"
    SCHEMA = "SCHEMA"
    PHYSICAL = "PHYSICAL"


@dataclass(frozen=True, slots=True)
class IsolationManifest:
    """The isolation resources provisioned for one tenant."""

    tenant_id: str
    level: IsolationLevel
    db_schema: str
    storage_prefix: str
    key_id: str

    def to_row(self) -> dict[str, Any]:
        """Serialise for diagnostics."""
        return {
            "tenant_id": self.tenant_id,
            "level": self.level.value,
            "db_schema": self.db_schema,
            "storage_prefix": self.storage_prefix,
            "key_id": self.key_id,
        }


MAX_TENANTS: Final[int] = 100


class IsolationProvisioner:
    """Plans and tracks per-tenant isolation resources."""

    __slots__ = ("_manifests",)

    def __init__(self) -> None:
        self._manifests: dict[str, IsolationManifest] = {}

    def provision(
        self,
        tenant_id: str,
        level: IsolationLevel = IsolationLevel.SCHEMA,
        key_id: str = "",
    ) -> IsolationManifest:
        """Create isolation resources for a tenant."""
        if tenant_id in self._manifests:
            raise IsolationError("tenant already provisioned", tenant_id=tenant_id)
        if len(self._manifests) >= MAX_TENANTS:
            raise IsolationError("tenant limit reached", limit=MAX_TENANTS)
        manifest = IsolationManifest(
            tenant_id=tenant_id,
            level=level,
            db_schema=f"tenant_{tenant_id.replace('-', '_')}",
            storage_prefix=f"tenants/{tenant_id}/",
            key_id=key_id or f"dek-{tenant_id[:8]}",
        )
        self._manifests[tenant_id] = manifest
        return manifest

    def get(self, tenant_id: str) -> IsolationManifest:
        """Return the manifest for a tenant."""
        m = self._manifests.get(tenant_id)
        if m is None:
            raise IsolationError("tenant not provisioned", tenant_id=tenant_id)
        return m

    def deprovision(self, tenant_id: str) -> bool:
        """Remove a tenant's isolation resources."""
        return self._manifests.pop(tenant_id, None) is not None

    @property
    def count(self) -> int:
        """Number of provisioned tenants."""
        return len(self._manifests)

    def all_manifests(self) -> list[IsolationManifest]:
        """Return all provisioned manifests."""
        return list(self._manifests.values())
