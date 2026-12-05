"""Commercial tiers and feature flags (feature B1).

Four tiers: SCREEN, MONITOR, ENTERPRISE, SOVEREIGN.
Each tier gates access to product capabilities via flags.
Flags are evaluated from config, not from a remote service.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final


class Tier(StrEnum):
    """Commercial product tier."""

    SCREEN = "screen"
    MONITOR = "monitor"
    ENTERPRISE = "enterprise"
    SOVEREIGN = "sovereign"


class Feature(StrEnum):
    """Gated product feature."""

    SCREENING_API = "screening_api"
    BATCH_SCREENING = "batch_screening"
    PORTFOLIO_MONITORING = "portfolio_monitoring"
    WEBHOOKS = "webhooks"
    SIEM_EXPORT = "siem_export"
    EVIDENCE_PACKS = "evidence_packs"
    WORKBENCH = "workbench"
    FOUR_EYES = "four_eyes"
    COPILOT = "copilot"
    DELTA_SHARING = "delta_sharing"
    REGULATOR_SHARE = "regulator_share"
    PHYSICAL_ISOLATION = "physical_isolation"
    CUSTOM_DETECTORS = "custom_detectors"
    DEDICATED_INFRA = "dedicated_infra"


TIER_FEATURES: Final[dict[Tier, frozenset[Feature]]] = {
    Tier.SCREEN: frozenset(
        {
            Feature.SCREENING_API,
            Feature.BATCH_SCREENING,
        }
    ),
    Tier.MONITOR: frozenset(
        {
            Feature.SCREENING_API,
            Feature.BATCH_SCREENING,
            Feature.PORTFOLIO_MONITORING,
            Feature.WEBHOOKS,
            Feature.SIEM_EXPORT,
            Feature.EVIDENCE_PACKS,
        }
    ),
    Tier.ENTERPRISE: frozenset(
        {
            Feature.SCREENING_API,
            Feature.BATCH_SCREENING,
            Feature.PORTFOLIO_MONITORING,
            Feature.WEBHOOKS,
            Feature.SIEM_EXPORT,
            Feature.EVIDENCE_PACKS,
            Feature.WORKBENCH,
            Feature.FOUR_EYES,
            Feature.COPILOT,
            Feature.DELTA_SHARING,
        }
    ),
    Tier.SOVEREIGN: frozenset(
        {
            Feature.SCREENING_API,
            Feature.BATCH_SCREENING,
            Feature.PORTFOLIO_MONITORING,
            Feature.WEBHOOKS,
            Feature.SIEM_EXPORT,
            Feature.EVIDENCE_PACKS,
            Feature.WORKBENCH,
            Feature.FOUR_EYES,
            Feature.COPILOT,
            Feature.DELTA_SHARING,
            Feature.REGULATOR_SHARE,
            Feature.PHYSICAL_ISOLATION,
            Feature.CUSTOM_DETECTORS,
            Feature.DEDICATED_INFRA,
        }
    ),
}


@dataclass(frozen=True, slots=True)
class TenantEntitlement:
    """What a tenant is allowed to use."""

    tenant_id: str
    tier: Tier
    overrides: frozenset[Feature] = field(default_factory=frozenset)

    @property
    def enabled_features(self) -> frozenset[Feature]:
        """Features available to this tenant."""
        return TIER_FEATURES[self.tier] | self.overrides

    def has(self, feature: Feature) -> bool:
        """Check if a feature is enabled."""
        return feature in self.enabled_features


class FeatureGate:
    """Evaluates feature access for tenants."""

    __slots__ = ("_entitlements",)

    def __init__(self) -> None:
        self._entitlements: dict[str, TenantEntitlement] = {}

    def register(self, entitlement: TenantEntitlement) -> None:
        """Register a tenant's entitlement."""
        self._entitlements[entitlement.tenant_id] = entitlement

    def check(self, tenant_id: str, feature: Feature) -> bool:
        """Check if tenant has access to feature. Unknown tenant = denied."""
        ent = self._entitlements.get(tenant_id)
        if ent is None:
            return False
        return ent.has(feature)

    def tier_for(self, tenant_id: str) -> Tier | None:
        """Return the tenant's tier, or None if unknown."""
        ent = self._entitlements.get(tenant_id)
        return ent.tier if ent is not None else None

    @property
    def tenant_count(self) -> int:
        """Number of registered tenants."""
        return len(self._entitlements)
