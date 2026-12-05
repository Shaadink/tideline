"""Integration tests: serving store against a real Valkey/Redis instance (feature A2).

Skipped unless ``TIDELINE_VALKEY_TEST=1`` is set and Valkey is reachable.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from tideline.api.cache import ServingStore, valkey_backend
from tideline.common.config import get_settings

SKIP_REASON = "set TIDELINE_VALKEY_TEST=1 and run Valkey to enable"
ENABLED = os.environ.get("TIDELINE_VALKEY_TEST") == "1"

SAMPLE: dict[str, Any] = {
    "result_id": "integ-001",
    "decision": "CLEAR",
    "hits": [],
}


@pytest.fixture()
def store() -> ServingStore:
    """Build a serving store against the configured Valkey instance."""
    settings = get_settings()
    backend = valkey_backend(settings.valkey_url)
    s = ServingStore(backend, ttl_seconds=10)
    s.invalidate_all()
    return s


@pytest.mark.skipif(not ENABLED, reason=SKIP_REASON)
class TestValkeyServingStore:
    def test_healthy(self, store: ServingStore) -> None:
        assert store.healthy() is True

    def test_put_and_get(self, store: ServingStore) -> None:
        store.put("integ-tenant", "r1", SAMPLE)
        cached = store.get("integ-tenant", "r1")
        assert cached is not None
        assert cached["decision"] == "CLEAR"

    def test_miss(self, store: ServingStore) -> None:
        assert store.get("integ-tenant", "nonexistent") is None

    def test_tenant_isolation(self, store: ServingStore) -> None:
        store.put("tenant-a", "r1", SAMPLE)
        assert store.get("tenant-b", "r1") is None

    def test_invalidate_tenant(self, store: ServingStore) -> None:
        store.put("tenant-a", "r1", SAMPLE)
        store.put("tenant-a", "r2", {"decision": "HIT"})
        store.put("tenant-b", "r3", SAMPLE)
        deleted = store.invalidate("tenant-a")
        assert deleted == 2
        assert store.get("tenant-a", "r1") is None
        assert store.get("tenant-b", "r3") is not None

    def test_invalidate_all(self, store: ServingStore) -> None:
        store.put("tenant-a", "r1", SAMPLE)
        store.put("tenant-b", "r2", SAMPLE)
        store.invalidate_all()
        assert store.get("tenant-a", "r1") is None
        assert store.get("tenant-b", "r2") is None

    def test_to_row(self, store: ServingStore) -> None:
        row = store.to_row()
        assert row["healthy"] is True
        assert row["ttl_seconds"] == 10
