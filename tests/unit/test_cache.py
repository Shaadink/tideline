"""Serving store cache tests (feature A2).

Tests verify:
1. Cache hit returns stored result.
2. Cache miss returns None.
3. Per-tenant isolation: one tenant's cache doesn't serve another.
4. Invalidate removes a tenant's entries.
5. Invalidate-all clears everything.
6. Backend errors degrade transparently (never raise).
7. Hit/miss counters track correctly.
8. Health check reflects backend state.
9. Diagnostic row is well-formed.
"""

from __future__ import annotations

from typing import Any

import pytest

from tideline.api.cache import DEFAULT_TTL_SECONDS, InMemoryCache, ServingStore

SAMPLE_RESULT: dict[str, Any] = {
    "result_id": "abc123",
    "decision": "CLEAR",
    "hits": [],
    "policy": "v1",
}


class BrokenCache:
    """A cache backend that always raises."""

    def get(self, key: str) -> str | None:
        raise ConnectionError("gone")

    def setex(self, key: str, ttl_seconds: int, value: str) -> None:
        raise ConnectionError("gone")

    def delete(self, *keys: str) -> int:
        raise ConnectionError("gone")

    def flushdb(self) -> None:
        raise ConnectionError("gone")

    def ping(self) -> bool:
        raise ConnectionError("gone")

    def keys(self, pattern: str) -> list[str]:
        raise ConnectionError("gone")


class TestInMemoryCache:
    def test_get_miss(self) -> None:
        cache = InMemoryCache()
        assert cache.get("missing") is None

    def test_setex_and_get(self) -> None:
        cache = InMemoryCache()
        cache.setex("k", 60, "v")
        assert cache.get("k") == "v"

    def test_delete(self) -> None:
        cache = InMemoryCache()
        cache.setex("k", 60, "v")
        assert cache.delete("k") == 1
        assert cache.get("k") is None

    def test_delete_missing(self) -> None:
        cache = InMemoryCache()
        assert cache.delete("nope") == 0

    def test_flushdb(self) -> None:
        cache = InMemoryCache()
        cache.setex("a", 60, "1")
        cache.setex("b", 60, "2")
        cache.flushdb()
        assert cache.size == 0

    def test_ping(self) -> None:
        assert InMemoryCache().ping() is True

    def test_keys_prefix(self) -> None:
        cache = InMemoryCache()
        cache.setex("screen:t1:a", 60, "1")
        cache.setex("screen:t1:b", 60, "2")
        cache.setex("screen:t2:c", 60, "3")
        assert sorted(cache.keys("screen:t1:*")) == ["screen:t1:a", "screen:t1:b"]

    def test_keys_exact(self) -> None:
        cache = InMemoryCache()
        cache.setex("exact", 60, "1")
        assert cache.keys("exact") == ["exact"]


class TestServingStore:
    def test_miss_returns_none(self) -> None:
        store = ServingStore(InMemoryCache())
        assert store.get("t1", "r1") is None

    def test_put_and_get(self) -> None:
        store = ServingStore(InMemoryCache())
        store.put("t1", "r1", SAMPLE_RESULT)
        cached = store.get("t1", "r1")
        assert cached is not None
        assert cached["decision"] == "CLEAR"

    def test_tenant_isolation(self) -> None:
        store = ServingStore(InMemoryCache())
        store.put("t1", "r1", SAMPLE_RESULT)
        assert store.get("t2", "r1") is None

    def test_invalidate_tenant(self) -> None:
        store = ServingStore(InMemoryCache())
        store.put("t1", "r1", SAMPLE_RESULT)
        store.put("t1", "r2", {"decision": "HIT"})
        store.put("t2", "r3", {"decision": "CLEAR"})
        deleted = store.invalidate("t1")
        assert deleted == 2
        assert store.get("t1", "r1") is None
        assert store.get("t2", "r3") is not None

    def test_invalidate_all(self) -> None:
        backend = InMemoryCache()
        store = ServingStore(backend)
        store.put("t1", "r1", SAMPLE_RESULT)
        store.put("t2", "r2", {"decision": "HIT"})
        store.invalidate_all()
        assert backend.size == 0

    def test_hit_miss_counters(self) -> None:
        store = ServingStore(InMemoryCache())
        store.get("t1", "r1")
        store.put("t1", "r1", SAMPLE_RESULT)
        store.get("t1", "r1")
        store.get("t1", "r1")
        assert store.hits == 2
        assert store.misses == 1

    def test_hit_rate(self) -> None:
        store = ServingStore(InMemoryCache())
        store.get("t1", "miss")
        store.put("t1", "r1", SAMPLE_RESULT)
        store.get("t1", "r1")
        assert store.hit_rate == pytest.approx(0.5)

    def test_hit_rate_zero_total(self) -> None:
        store = ServingStore(InMemoryCache())
        assert store.hit_rate == 0.0

    def test_healthy(self) -> None:
        store = ServingStore(InMemoryCache())
        assert store.healthy() is True

    def test_custom_ttl(self) -> None:
        store = ServingStore(InMemoryCache(), ttl_seconds=60)
        row = store.to_row()
        assert row["ttl_seconds"] == 60

    def test_default_ttl(self) -> None:
        store = ServingStore(InMemoryCache())
        assert store.to_row()["ttl_seconds"] == DEFAULT_TTL_SECONDS

    def test_to_row(self) -> None:
        store = ServingStore(InMemoryCache())
        store.put("t1", "r1", SAMPLE_RESULT)
        store.get("t1", "r1")
        row = store.to_row()
        assert row["backend"] == "InMemoryCache"
        assert row["healthy"] is True
        assert row["hits"] == 1
        assert row["misses"] == 0
        assert "hit_rate" in row


class TestBrokenBackend:
    """When Valkey is down, the serving store degrades transparently."""

    def test_get_returns_none(self) -> None:
        store = ServingStore(BrokenCache())  # type: ignore[arg-type]
        assert store.get("t1", "r1") is None

    def test_put_does_not_raise(self) -> None:
        store = ServingStore(BrokenCache())  # type: ignore[arg-type]
        store.put("t1", "r1", SAMPLE_RESULT)

    def test_invalidate_returns_zero(self) -> None:
        store = ServingStore(BrokenCache())  # type: ignore[arg-type]
        assert store.invalidate("t1") == 0

    def test_invalidate_all_does_not_raise(self) -> None:
        store = ServingStore(BrokenCache())  # type: ignore[arg-type]
        store.invalidate_all()

    def test_healthy_returns_false(self) -> None:
        store = ServingStore(BrokenCache())  # type: ignore[arg-type]
        assert store.healthy() is False

    def test_miss_counted_on_error(self) -> None:
        store = ServingStore(BrokenCache())  # type: ignore[arg-type]
        store.get("t1", "r1")
        assert store.misses == 1
