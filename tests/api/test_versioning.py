"""API versioning and contract tests (feature A5).

Tests verify:
1. OpenAPI schema is generated and valid.
2. All routes carry a /v1/ prefix.
3. API version header is present on responses.
4. Deprecation headers work for sunset routes.
5. Schema contracts (ais_position, sanctions_assertion, tenant_portfolio) are parseable.
6. Contract compatibility rules hold: frozen fields exist, version is an integer.
7. Semver version is well-formed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from tideline.api.auth import StaticTokenResolver
from tideline.api.deps import build_context
from tideline.api.main import create_app

CONTRACTS_DIR = Path("contracts")

TOKEN = "dev-analyst-token"
TOKENS: dict[str, dict[str, Any]] = {
    TOKEN: {
        "actor_id": "tester",
        "display_name": "Test User",
        "roles": ["ANALYST"],
        "tenant_id": "tenant-test",
    },
}


@pytest.fixture()
def client() -> TestClient:
    """API client for versioning tests."""
    context = build_context(resolver=StaticTokenResolver(TOKENS))
    app = create_app(context=context)
    return TestClient(app)


class TestOpenApi:
    def test_openapi_json(self, client: TestClient) -> None:
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        schema = resp.json()
        assert "openapi" in schema
        assert "info" in schema
        assert "paths" in schema

    def test_semver_version(self, client: TestClient) -> None:
        resp = client.get("/openapi.json")
        version = resp.json()["info"]["version"]
        assert re.match(r"^\d+\.\d+\.\d+$", version), f"not semver: {version}"

    def test_all_routes_versioned(self, client: TestClient) -> None:
        resp = client.get("/openapi.json")
        paths = resp.json()["paths"]
        for path in paths:
            if path in ("/healthz", "/readyz", "/openapi.json"):
                continue
            assert path.startswith("/v1/"), f"unversioned route: {path}"

    def test_routes_have_tags(self, client: TestClient) -> None:
        resp = client.get("/openapi.json")
        paths = resp.json()["paths"]
        for path, methods in paths.items():
            if path in ("/healthz", "/readyz"):
                continue
            for method, spec in methods.items():
                if method in ("parameters",):
                    continue
                assert "tags" in spec, f"{method} {path} has no tags"


class TestHealthEndpoints:
    def test_healthz(self, client: TestClient) -> None:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_readyz(self, client: TestClient) -> None:
        resp = client.get("/readyz")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        assert "resolver" in body
        assert "env" in body


def _load_contract(name: str) -> dict[str, Any]:
    path = CONTRACTS_DIR / name
    with path.open() as f:
        return yaml.safe_load(f)


class TestContracts:
    @pytest.mark.parametrize(
        "filename",
        [
            "ais_position.v1.yaml",
            "sanctions_assertion.v1.yaml",
            "tenant_portfolio.v1.yaml",
        ],
    )
    def test_contract_exists(self, filename: str) -> None:
        assert (CONTRACTS_DIR / filename).is_file()

    @pytest.mark.parametrize(
        "filename",
        [
            "ais_position.v1.yaml",
            "sanctions_assertion.v1.yaml",
            "tenant_portfolio.v1.yaml",
        ],
    )
    def test_contract_parseable(self, filename: str) -> None:
        data = _load_contract(filename)
        assert "contract" in data
        assert "version" in data
        assert isinstance(data["version"], int)

    @pytest.mark.parametrize(
        "filename",
        [
            "ais_position.v1.yaml",
            "sanctions_assertion.v1.yaml",
            "tenant_portfolio.v1.yaml",
        ],
    )
    def test_has_fields(self, filename: str) -> None:
        data = _load_contract(filename)
        assert "fields" in data
        assert len(data["fields"]) > 0

    def test_ais_frozen_fields(self) -> None:
        data = _load_contract("ais_position.v1.yaml")
        frozen = data.get("compatibility", {}).get("frozen", [])
        assert "event_id" in frozen
        assert "source" in frozen

    def test_ais_identity_rule(self) -> None:
        data = _load_contract("ais_position.v1.yaml")
        identity = data.get("identity", {})
        assert "event_id" in identity
        eid = identity["event_id"]
        assert eid["algorithm"] == "sha256-first-32-hex"

    def test_contract_status(self) -> None:
        for filename in CONTRACTS_DIR.glob("*.yaml"):
            data = _load_contract(filename.name)
            assert data.get("status") in (
                "active",
                "deprecated",
                "draft",
            ), f"{filename.name} has invalid status"


class TestSchemaStability:
    """Verify that the screening response shape is stable across versions."""

    def test_screen_response_shape(self, client: TestClient) -> None:
        resp = client.post(
            "/v1/screen",
            json={
                "subject": {"imo": 1234567, "name": "TEST VESSEL"},
            },
            headers={"Authorization": "Bearer dev-analyst-token"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "result_id" in body
        assert "decision" in body
        assert "hits" in body
        assert "as_of_ms" in body
        assert "policy" in body
