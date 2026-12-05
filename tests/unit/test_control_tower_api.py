"""Tests for the control tower API endpoints (feature M10).

Five panels, each with its own section:
1. Fleet map — GeoJSON shape, positions, severity ordering.
2. Chaos console — scenario listing, run lifecycle (this tests only the synchronous parts;
   the actual chaos run takes seconds and is verified by the chaos test suite).
3. Tenant switcher — tenant list structure and labels.
4. Sanctions time machine — query shape (the ledger is not wired yet).
5. FinOps and proof — guard violations and receipts.

Every response carries a ``mode`` field, and no test asserts LIVE.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tideline.api.deps import build_context
from tideline.api.main import create_app
from tideline.api.routers.control_tower import SourceMode
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.workbench.source import MemorySource

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

HULL_A = "imo:1234567"
HULL_B = "imo:7654321"
ANALYST_TOKEN = "analyst-tower"
TENANT = "alpha-bank"


def _finding(
    vessel_key: str = HULL_A,
    code: DetectionCode = DetectionCode.DARK_GAP,
    severity: Severity = Severity.HIGH,
    start_ms: int = 1_000_000,
    end_ms: int | None = 2_000_000,
) -> Finding:
    return Finding(
        code=code,
        vessel_key=vessel_key,
        window_start_ms=start_ms,
        window_end_ms=end_ms,
        rule_version="detect/1",
        severity=severity,
        factors=(Factor(name="gap_hours", observed=11.0, detail="11 hours dark"),),
    )


@pytest.fixture()
def memory() -> MemorySource:
    """A source seeded with two hulls for the fleet map."""
    source = MemorySource()
    source.set_facts(HULL_A, {"name": "NORDIC EMBER", "imo": 1234567, "flag": "PA",
                               "lat": 55.6, "lon": 12.9, "mmsi": 211000001})
    source.set_facts(HULL_B, {"name": "CASPIAN STAR", "imo": 7654321, "flag": "RU",
                               "lat": 41.0, "lon": 50.0, "mmsi": 273000002})
    source.add_findings([_finding(HULL_A, severity=Severity.HIGH)])
    source.add_findings([_finding(HULL_B, severity=Severity.LOW)])
    return source


@pytest.fixture()
def client(memory: MemorySource) -> TestClient:
    """A test client wired to the seeded source."""
    from tideline.api.auth import StaticTokenResolver

    resolver = StaticTokenResolver({
        ANALYST_TOKEN: {
            "actor_id": "analyst-tower",
            "display_name": "Tower Analyst",
            "roles": ["ANALYST"],
            "tenant_id": TENANT,
        },
    })
    context = build_context(resolver=resolver, source=memory)
    app = create_app(context=context)
    return TestClient(app, headers={"Authorization": f"Bearer {ANALYST_TOKEN}"})


# ---------------------------------------------------------------------------
# Source mode derivation
# ---------------------------------------------------------------------------

class TestSourceMode:
    """The mode derivation is a pure function: test it directly."""

    def test_memory_source_is_captured_replay(self) -> None:
        assert SourceMode.derive("MemorySource") == "CAPTURED REPLAY"

    def test_live_source_is_live(self) -> None:
        assert SourceMode.derive("LiveSource") == "LIVE"

    def test_event_hub_source_is_live(self) -> None:
        assert SourceMode.derive("EventHubSource") == "LIVE"

    def test_synthetic_wins_over_live(self) -> None:
        assert SourceMode.derive("LiveSource", has_synthetic=True) == "SYNTHETIC"

    def test_synthetic_wins_over_replay(self) -> None:
        assert SourceMode.derive("MemorySource", has_synthetic=True) == "SYNTHETIC"

    def test_duckdb_source_is_captured_replay(self) -> None:
        assert SourceMode.derive("DuckDbSource") == "CAPTURED REPLAY"

    def test_synthetic_data_can_never_be_live(self) -> None:
        """Architecture rule: no honest LIVE badge when any synthetic data is present."""
        for name in ("LiveSource", "EventHubSource", "MemorySource", "DuckDbSource"):
            assert SourceMode.derive(name, has_synthetic=True) != "LIVE"


# ---------------------------------------------------------------------------
# 1. Fleet map
# ---------------------------------------------------------------------------

class TestFleetMap:
    """The fleet endpoint returns GeoJSON."""

    def test_returns_feature_collection(self, client: TestClient) -> None:
        response = client.get("/v1/control-tower/fleet")
        assert response.status_code == 200
        body = response.json()
        assert body["type"] == "FeatureCollection"
        assert body["total"] == 2

    def test_features_have_geometry(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/fleet").json()
        for feature in body["features"]:
            assert feature["type"] == "Feature"
            assert feature["geometry"]["type"] == "Point"
            assert len(feature["geometry"]["coordinates"]) == 2

    def test_properties_carry_vessel_data(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/fleet").json()
        props = {f["properties"]["vessel_key"]: f["properties"] for f in body["features"]}
        assert props[HULL_A]["name"] == "NORDIC EMBER"
        assert props[HULL_A]["flag"] == "PA"
        assert props[HULL_A]["open_findings"] == 1
        assert props[HULL_A]["max_severity"] == "HIGH"

    def test_mode_is_not_live(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/fleet").json()
        assert body["mode"] != "LIVE"

    def test_hull_without_position_has_null_geometry(self, client: TestClient) -> None:
        """A hull with facts but no lat/lon gets a null geometry, not an error."""
        from tideline.api.auth import StaticTokenResolver

        source = MemorySource()
        source.set_facts("imo:9999999", {"name": "GHOST SHIP"})
        resolver = StaticTokenResolver({
            ANALYST_TOKEN: {
                "actor_id": "a", "display_name": "A", "roles": ["ANALYST"],
                "tenant_id": TENANT,
            },
        })
        context = build_context(resolver=resolver, source=source)
        app = create_app(context=context)
        response = TestClient(app, headers={"Authorization": f"Bearer {ANALYST_TOKEN}"}).get(
            "/v1/control-tower/fleet"
        )
        body = response.json()
        assert body["total"] == 1
        assert body["features"][0]["geometry"] is None


# ---------------------------------------------------------------------------
# 2. Chaos console
# ---------------------------------------------------------------------------

class TestChaosConsole:
    """Scenario listing and run lifecycle."""

    def test_list_scenarios(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/chaos/scenarios").json()
        assert body["total"] >= 1
        ids = [s["id"] for s in body["scenarios"]]
        assert "s01" in ids

    def test_scenario_has_title_and_proves(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/chaos/scenarios").json()
        s01 = next(s for s in body["scenarios"] if s["id"] == "s01")
        assert isinstance(s01["title"], str)
        assert len(s01["title"]) > 0
        assert isinstance(s01["proves"], list)
        assert len(s01["proves"]) >= 1

    def test_unknown_run_returns_conflict(self, client: TestClient) -> None:
        response = client.get("/v1/control-tower/chaos/runs/nonexistent")
        assert response.status_code == 409

    def test_mode_on_scenarios(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/chaos/scenarios").json()
        assert body["mode"] != "LIVE"


# ---------------------------------------------------------------------------
# 3. Tenant switcher
# ---------------------------------------------------------------------------

class TestTenantSwitcher:
    """The tenant list exposes chaos tenants with their kinds."""

    def test_returns_four_tenants(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/tenants").json()
        assert body["total"] == 4

    def test_each_tenant_has_kind(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/tenants").json()
        kinds = {t["kind"] for t in body["tenants"]}
        assert "BANK" in kinds
        assert "REGULATOR" in kinds

    def test_enforcement_is_pending(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/tenants").json()
        assert "M11" in body["enforcement"]


# ---------------------------------------------------------------------------
# 4. Sanctions time machine
# ---------------------------------------------------------------------------

class TestTimeMachine:
    """The time machine endpoint returns the query structure."""

    def test_returns_empty_designations(self, client: TestClient) -> None:
        body = client.get(
            "/v1/control-tower/time-machine",
            params={"valid_ts_ms": 1_000_000, "system_ts_ms": 2_000_000},
        ).json()
        assert body["total"] == 0
        assert body["designations"] == []

    def test_echoes_timestamps(self, client: TestClient) -> None:
        body = client.get(
            "/v1/control-tower/time-machine",
            params={"valid_ts_ms": 100, "system_ts_ms": 200},
        ).json()
        assert body["valid_ts_ms"] == 100
        assert body["system_ts_ms"] == 200

    def test_missing_params_is_422(self, client: TestClient) -> None:
        response = client.get("/v1/control-tower/time-machine")
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# 5. FinOps and proof
# ---------------------------------------------------------------------------

class TestFinOps:
    """The FinOps guard runs over the Terraform in the repo."""

    def test_guard_returns_violations_list(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/finops/guard").json()
        assert isinstance(body["violations"], list)
        assert isinstance(body["total"], int)

    def test_proof_receipts_returns_list(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/proof/receipts").json()
        assert isinstance(body["receipts"], list)
        assert isinstance(body["total"], int)

    def test_mode_on_finops(self, client: TestClient) -> None:
        body = client.get("/v1/control-tower/finops/guard").json()
        assert body["mode"] != "LIVE"
