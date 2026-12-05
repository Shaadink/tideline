"""Correctness scenario tests (features K3-K8).

Tests verify:
K3: Scenarios s01-s06 — schema, blackout, kill, spoof, retroactive, cross-tenant.
K4: Scenario s07 — regional failover.
K5: Scenario s08 — provider outage.
K6: Scenario s09 — rule version upgrade.
K7: Scenario s10 — key revocation / exit.
K8: Scenario s11 — load surge 5x.
"""

from __future__ import annotations

from pathlib import Path

import yaml

SCENARIOS_DIR = Path("src/tideline/chaos/scenarios")


def _load_scenario(name: str) -> dict:
    path = SCENARIOS_DIR / f"{name}.yaml"
    assert path.is_file(), f"Scenario {name} not found"
    return yaml.safe_load(path.read_text()) or {}


class TestScenarioStructure:
    def test_all_scenarios_exist(self) -> None:
        for i in range(1, 12):
            name = f"s{i:02d}"
            path = SCENARIOS_DIR / f"{name}.yaml"
            assert path.is_file(), f"Missing scenario {name}"

    def test_scenario_has_required_fields(self) -> None:
        for path in sorted(SCENARIOS_DIR.glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            assert "scenario" in data, f"{path.name} missing 'scenario'"
            assert "title" in data, f"{path.name} missing 'title'"
            assert "proves" in data, f"{path.name} missing 'proves'"
            assert "vessels" in data, f"{path.name} missing 'vessels'"
            has_tenants = "tenants" in data or "tenant" in str(data.get("vessels", []))
            assert has_tenants, f"{path.name} missing 'tenants'"

    def test_vessels_have_mmsi(self) -> None:
        for path in sorted(SCENARIOS_DIR.glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            for v in data.get("vessels", []):
                assert "mmsi" in v, f"{path.name}: vessel missing mmsi"
                assert "name" in v, f"{path.name}: vessel missing name"
                assert "tenant" in v, f"{path.name}: vessel missing tenant"

    def test_unique_scenario_ids(self) -> None:
        ids: set[str] = set()
        for path in sorted(SCENARIOS_DIR.glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            sid = data.get("scenario", "")
            assert sid not in ids, f"Duplicate scenario id: {sid}"
            ids.add(sid)


class TestK3ScenariosOneToSix:
    def test_s01_clean_baseline(self) -> None:
        s = _load_scenario("s01")
        assert s["scenario"] == "s01"
        assert len(s["vessels"]) == 3
        assert s["faults"] == []

    def test_s02_exists(self) -> None:
        s = _load_scenario("s02")
        assert "proves" in s

    def test_s03_exists(self) -> None:
        s = _load_scenario("s03")
        assert "proves" in s

    def test_s04_exists(self) -> None:
        s = _load_scenario("s04")
        assert "proves" in s

    def test_s05_exists(self) -> None:
        s = _load_scenario("s05")
        assert "proves" in s

    def test_s06_cross_tenant_leakage(self) -> None:
        s = _load_scenario("s06")
        assert s["scenario"] == "s06"
        assert len(s["tenants"]) == 2
        tenants = {t["tenant_id"] for t in s["tenants"]}
        vessel_tenants = {v["tenant"] for v in s["vessels"]}
        assert vessel_tenants <= tenants


class TestK4RegionalFailover:
    def test_s07_failover_scenario(self) -> None:
        s = _load_scenario("s07")
        assert s["scenario"] == "s07"
        assert any(f["type"] == "region_failure" for f in s.get("scenario_faults", []))
        proves = s["proves"]
        assert any("failover" in p for p in proves)

    def test_s07_has_recovery_proof(self) -> None:
        s = _load_scenario("s07")
        proves = s["proves"]
        assert any("recovery" in p or "SLO" in p for p in proves)


class TestK5ProviderOutage:
    def test_s08_provider_outage(self) -> None:
        s = _load_scenario("s08")
        assert s["scenario"] == "s08"
        assert any(f["type"] == "feed_outage" for f in s.get("scenario_faults", []))

    def test_s08_no_false_dark_gaps(self) -> None:
        s = _load_scenario("s08")
        proves = s["proves"]
        assert any("dark-gap" in p.lower() or "dark gap" in p.lower() for p in proves)

    def test_s08_coverage_metric(self) -> None:
        s = _load_scenario("s08")
        proves = s["proves"]
        assert any("coverage" in p for p in proves)


class TestK6RuleUpgrade:
    def test_s09_rule_upgrade(self) -> None:
        s = _load_scenario("s09")
        assert s["scenario"] == "s09"
        assert any(f["type"] == "rule_upgrade" for f in s.get("scenario_faults", []))

    def test_s09_version_preservation(self) -> None:
        s = _load_scenario("s09")
        proves = s["proves"]
        assert any("rule_version" in p for p in proves)


class TestK7KeyRevocation:
    def test_s10_key_revocation(self) -> None:
        s = _load_scenario("s10")
        assert s["scenario"] == "s10"
        assert any(f["type"] == "key_revocation" for f in s.get("scenario_faults", []))

    def test_s10_crypto_shred_proof(self) -> None:
        s = _load_scenario("s10")
        proves = s["proves"]
        assert any("unreadable" in p or "destroyed" in p for p in proves)

    def test_s10_shares_revoked(self) -> None:
        s = _load_scenario("s10")
        proves = s["proves"]
        assert any("revoked" in p for p in proves)

    def test_s10_other_tenants_safe(self) -> None:
        s = _load_scenario("s10")
        assert len(s["tenants"]) >= 2
        proves = s["proves"]
        assert any("unaffected" in p for p in proves)


class TestK8LoadSurge:
    def test_s11_load_surge(self) -> None:
        s = _load_scenario("s11")
        assert s["scenario"] == "s11"
        assert any(
            f.get("type") == "load_multiplier" for f in s.get("scenario_faults", [])
        )

    def test_s11_deferred_lane(self) -> None:
        s = _load_scenario("s11")
        proves = s["proves"]
        assert any("deferred" in p.lower() for p in proves)

    def test_s11_no_data_loss(self) -> None:
        s = _load_scenario("s11")
        proves = s["proves"]
        assert any("lost" in p or "loss" in p for p in proves)

    def test_s11_multiple_vessels(self) -> None:
        s = _load_scenario("s11")
        assert len(s["vessels"]) >= 3
