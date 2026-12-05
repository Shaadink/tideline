"""Business and delivery tests (features B1-B3).

Tests verify:
B1: Commercial tiers and feature flags.
B2: Team model documentation.
B3: ADRs 001-008 exist with required sections and revisit triggers.
"""

from __future__ import annotations

from pathlib import Path

from tideline.common.feature_flags import (
    TIER_FEATURES,
    Feature,
    FeatureGate,
    TenantEntitlement,
    Tier,
)

REPO_ROOT = Path()
ADR_DIR = REPO_ROOT / "docs" / "adr"
DOCS_DIR = REPO_ROOT / "docs"


class TestTiersB1:
    def test_four_tiers(self) -> None:
        assert len(Tier) == 4
        assert set(Tier) == {Tier.SCREEN, Tier.MONITOR, Tier.ENTERPRISE, Tier.SOVEREIGN}

    def test_tier_hierarchy(self) -> None:
        for lower, higher in [
            (Tier.SCREEN, Tier.MONITOR),
            (Tier.MONITOR, Tier.ENTERPRISE),
            (Tier.ENTERPRISE, Tier.SOVEREIGN),
        ]:
            assert TIER_FEATURES[lower] <= TIER_FEATURES[higher], (
                f"{lower} should be subset of {higher}"
            )

    def test_screen_has_screening(self) -> None:
        assert Feature.SCREENING_API in TIER_FEATURES[Tier.SCREEN]
        assert Feature.BATCH_SCREENING in TIER_FEATURES[Tier.SCREEN]

    def test_screen_no_workbench(self) -> None:
        assert Feature.WORKBENCH not in TIER_FEATURES[Tier.SCREEN]

    def test_sovereign_has_all(self) -> None:
        assert Feature.PHYSICAL_ISOLATION in TIER_FEATURES[Tier.SOVEREIGN]
        assert Feature.DEDICATED_INFRA in TIER_FEATURES[Tier.SOVEREIGN]
        assert Feature.REGULATOR_SHARE in TIER_FEATURES[Tier.SOVEREIGN]

    def test_enterprise_has_copilot(self) -> None:
        assert Feature.COPILOT in TIER_FEATURES[Tier.ENTERPRISE]

    def test_monitor_has_webhooks(self) -> None:
        assert Feature.WEBHOOKS in TIER_FEATURES[Tier.MONITOR]
        assert Feature.SIEM_EXPORT in TIER_FEATURES[Tier.MONITOR]


class TestFeatureGateB1:
    def test_gate_check(self) -> None:
        gate = FeatureGate()
        gate.register(TenantEntitlement(tenant_id="t1", tier=Tier.SCREEN))
        assert gate.check("t1", Feature.SCREENING_API)
        assert not gate.check("t1", Feature.WORKBENCH)

    def test_unknown_tenant_denied(self) -> None:
        gate = FeatureGate()
        assert not gate.check("unknown", Feature.SCREENING_API)

    def test_override(self) -> None:
        gate = FeatureGate()
        ent = TenantEntitlement(
            tenant_id="t1",
            tier=Tier.SCREEN,
            overrides=frozenset({Feature.COPILOT}),
        )
        gate.register(ent)
        assert gate.check("t1", Feature.COPILOT)
        assert gate.check("t1", Feature.SCREENING_API)

    def test_tier_for(self) -> None:
        gate = FeatureGate()
        gate.register(TenantEntitlement(tenant_id="t1", tier=Tier.ENTERPRISE))
        assert gate.tier_for("t1") == Tier.ENTERPRISE
        assert gate.tier_for("unknown") is None

    def test_tenant_count(self) -> None:
        gate = FeatureGate()
        gate.register(TenantEntitlement(tenant_id="t1", tier=Tier.SCREEN))
        gate.register(TenantEntitlement(tenant_id="t2", tier=Tier.MONITOR))
        assert gate.tenant_count == 2


class TestTeamB2:
    def test_team_doc_exists(self) -> None:
        assert (DOCS_DIR / "team.md").is_file()

    def test_team_doc_has_sections(self) -> None:
        content = (DOCS_DIR / "team.md").read_text()
        assert "## Current team" in content
        assert "## Design partner" in content
        assert "## Scaling plan" in content

    def test_team_mentions_claude_code(self) -> None:
        content = (DOCS_DIR / "team.md").read_text()
        assert "Claude Code" in content

    def test_team_mentions_design_partners(self) -> None:
        content = (DOCS_DIR / "team.md").read_text()
        assert "design partner" in content.lower()


class TestAdrsB3:
    REQUIRED_ADRS = [
        "0001-event-time-truth-and-lanes.md",
        "0002-spark-stateful-api.md",
        "0003-pure-python-core.md",
        "0004-bitemporal-sanctions-ledger.md",
        "0005-deterministic-chaos-and-oracle.md",
        "0006-per-tenant-envelope-encryption.md",
        "0007-compute-public-facts-once.md",
        "0008-no-ml-in-hot-path.md",
    ]

    def test_adr_dir_exists(self) -> None:
        assert ADR_DIR.is_dir()

    def test_all_eight_adrs_exist(self) -> None:
        for name in self.REQUIRED_ADRS:
            assert (ADR_DIR / name).is_file(), f"Missing ADR: {name}"

    def test_adrs_have_status(self) -> None:
        for name in self.REQUIRED_ADRS:
            content = (ADR_DIR / name).read_text()
            assert "**Status:**" in content, f"{name} missing Status"

    def test_adrs_have_context(self) -> None:
        for name in self.REQUIRED_ADRS:
            content = (ADR_DIR / name).read_text()
            assert "## Context" in content, f"{name} missing Context"

    def test_adrs_have_decision(self) -> None:
        for name in self.REQUIRED_ADRS:
            content = (ADR_DIR / name).read_text()
            assert "## Decision" in content, f"{name} missing Decision"

    def test_adrs_have_consequences(self) -> None:
        for name in self.REQUIRED_ADRS:
            content = (ADR_DIR / name).read_text()
            assert "## Consequences" in content, f"{name} missing Consequences"

    def test_adrs_have_revisit_trigger(self) -> None:
        for name in self.REQUIRED_ADRS:
            content = (ADR_DIR / name).read_text()
            assert "revisit" in content.lower(), f"{name} missing revisit trigger"

    def test_adr_numbering_contiguous(self) -> None:
        numbers = sorted(
            int(f.stem.split("-")[0])
            for f in ADR_DIR.glob("*.md")
            if f.stem[0].isdigit()
        )
        assert numbers == list(range(1, len(numbers) + 1))
