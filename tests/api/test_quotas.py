"""API quota tests: rate limiting through the HTTP layer (feature A1).

Tests verify:
1. Rate limit headers appear on every response.
2. Exceeding the limit returns 429 with Retry-After.
3. Different tenants have independent quotas.
4. The gateway config (Traefik) files exist and are well-formed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from tideline.api.ratelimit import Allowance, TokenBucketLimiter
from tideline.common.timeutil import Clock


class FakeClock(Clock):
    """Clock for tests."""

    def __init__(self, start_ms: int = 0) -> None:
        self._now = start_ms

    def now_ms(self) -> int:
        return self._now


@pytest.fixture()
def tight_client() -> TestClient:
    """API client with a very tight rate limit."""
    from tideline.api.auth import StaticTokenResolver
    from tideline.api.deps import build_context
    from tideline.api.main import create_app

    clock = FakeClock(1_000_000)
    resolver = StaticTokenResolver({
        "test-token-a": {
            "actor_id": "alice",
            "display_name": "Alice",
            "roles": ["ANALYST"],
            "tenant_id": "tenant-a",
        },
        "test-token-b": {
            "actor_id": "bob",
            "display_name": "Bob",
            "roles": ["ANALYST"],
            "tenant_id": "tenant-b",
        },
    })
    context = build_context(
        resolver=resolver,
        clock=clock,
        limiter=TokenBucketLimiter(clock=clock, default=Allowance(per_minute=5)),
    )
    app = create_app(context=context)
    return TestClient(app)


RATE_LIMITED_ENDPOINT = "/v1/control-tower/fleet"


class TestRateLimitHeaders:
    def test_headers_present(self, tight_client: TestClient) -> None:
        resp = tight_client.get(
            RATE_LIMITED_ENDPOINT,
            headers={"Authorization": "Bearer test-token-a"},
        )
        assert "X-RateLimit-Remaining" in resp.headers
        assert "X-RateLimit-Limit" in resp.headers

    def test_429_on_exhaustion(self, tight_client: TestClient) -> None:
        for _ in range(5):
            tight_client.get(
                RATE_LIMITED_ENDPOINT,
                headers={"Authorization": "Bearer test-token-a"},
            )
        resp = tight_client.get(
            RATE_LIMITED_ENDPOINT,
            headers={"Authorization": "Bearer test-token-a"},
        )
        assert resp.status_code == 429
        assert "Retry-After" in resp.headers

    def test_independent_tenants(self, tight_client: TestClient) -> None:
        for _ in range(5):
            tight_client.get(
                RATE_LIMITED_ENDPOINT,
                headers={"Authorization": "Bearer test-token-a"},
            )
        resp = tight_client.get(
            RATE_LIMITED_ENDPOINT,
            headers={"Authorization": "Bearer test-token-b"},
        )
        assert resp.status_code != 429


TRAEFIK_YML = Path("docker/traefik/traefik.yml")
MIDDLEWARES_YML = Path("docker/traefik/dynamic/middlewares.yml")


def _load_yaml(path: Path) -> Any:
    with path.open() as f:
        return yaml.safe_load(f)


class TestTraefikConfig:
    """Gateway configuration files exist and are parseable."""

    def test_traefik_yml_exists(self) -> None:
        assert TRAEFIK_YML.is_file()

    def test_traefik_yml_valid_yaml(self) -> None:
        data = _load_yaml(TRAEFIK_YML)
        assert "entryPoints" in data
        assert "websecure" in data["entryPoints"]

    def test_tls_min_version(self) -> None:
        data = _load_yaml(TRAEFIK_YML)
        assert data["tls"]["options"]["default"]["minVersion"] == "VersionTLS12"

    def test_mtls_option_exists(self) -> None:
        data = _load_yaml(TRAEFIK_YML)
        mtls = data["tls"]["options"]["mtls"]
        assert mtls["clientAuth"]["clientAuthType"] == "RequireAndVerifyClientCert"

    def test_middlewares_yml_exists(self) -> None:
        assert MIDDLEWARES_YML.is_file()

    def test_middlewares_valid_yaml(self) -> None:
        data = _load_yaml(MIDDLEWARES_YML)
        mw = data["http"]["middlewares"]
        assert "tideline-ratelimit" in mw
        assert "tideline-headers" in mw
        assert "tideline-waf" in mw

    def test_ratelimit_config(self) -> None:
        data = _load_yaml(MIDDLEWARES_YML)
        rl = data["http"]["middlewares"]["tideline-ratelimit"]["rateLimit"]
        assert rl["average"] > 0
        assert rl["burst"] > 0

    def test_security_headers(self) -> None:
        data = _load_yaml(MIDDLEWARES_YML)
        headers = data["http"]["middlewares"]["tideline-headers"]["headers"]
        assert headers["contentTypeNosniff"] is True
        assert headers["frameDeny"] is True

    def test_http_redirects_to_https(self) -> None:
        data = _load_yaml(TRAEFIK_YML)
        web = data["entryPoints"]["web"]
        redirect = web["http"]["redirections"]["entryPoint"]
        assert redirect["scheme"] == "https"
