"""Low-latency serving store: Valkey (Redis-compatible) cache for screening look-ups (feature A2).

A screening question is deterministic given the subject and the two time axes (valid time and
system time). The same question asked twice in the same minute produces the same answer, so a
cache keyed on the subject's identity and the time axes avoids repeating the work.

The cache is write-through: the screener always produces the canonical answer, and the cache
stores it for the configured TTL. A list refresh invalidates the cache prefix.

Design:
- Key format: ``screen:{tenant}:{result_id}`` — result_id is already a content hash of
  (subject, as_of_ms, known_at_ms, policy).
- Value: JSON-serialised screening result (``ScreeningResult.to_row()``).
- TTL: configurable, default 5 minutes; a list refresh calls ``invalidate_all()``.
- Fallback: when Valkey is unreachable, the cache is transparent — every call goes to the
  screener, and the caller never sees an error from the cache layer.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

LOG = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS: int = 300


class CacheBackend(Protocol):
    """What the serving store needs from a cache."""

    def get(self, key: str) -> str | None:
        """Return the cached value, or None."""
        ...

    def setex(self, key: str, ttl_seconds: int, value: str) -> None:
        """Set a key with a TTL."""
        ...

    def delete(self, *keys: str) -> int:
        """Delete one or more keys."""
        ...

    def flushdb(self) -> None:
        """Drop everything in the current database."""
        ...

    def ping(self) -> bool:
        """Return True if reachable."""
        ...

    def keys(self, pattern: str) -> list[str]:
        """Return keys matching a pattern."""
        ...


class InMemoryCache:
    """In-process cache for tests and single-process deployments."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        """Return cached value or None."""
        return self._store.get(key)

    def setex(self, key: str, ttl_seconds: int, value: str) -> None:
        """Store a value (TTL ignored in memory)."""
        self._store[key] = value

    def delete(self, *keys: str) -> int:
        """Delete keys, return count deleted."""
        count = 0
        for k in keys:
            if self._store.pop(k, None) is not None:
                count += 1
        return count

    def flushdb(self) -> None:
        """Drop all entries."""
        self._store.clear()

    def ping(self) -> bool:
        """Always reachable."""
        return True

    def keys(self, pattern: str) -> list[str]:
        """Simple prefix matching (supports trailing *)."""
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            return [k for k in self._store if k.startswith(prefix)]
        return [k for k in self._store if k == pattern]

    @property
    def size(self) -> int:
        """Number of entries."""
        return len(self._store)


class ServingStore:
    """Cache-through screening store backed by Valkey (or any Redis-compatible backend).

    Every read checks the cache first. On a miss, the caller supplies the computed result and
    the store caches it. On a Valkey failure, the store degrades transparently — the screener
    is always the source of truth.
    """

    __slots__ = ("_backend", "_hits", "_misses", "_ttl")

    def __init__(
        self,
        backend: CacheBackend,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        """Build a serving store over a cache backend."""
        self._backend = backend
        self._ttl = ttl_seconds
        self._hits = 0
        self._misses = 0

    @staticmethod
    def _key(tenant_id: str, result_id: str) -> str:
        return f"screen:{tenant_id}:{result_id}"

    def get(self, tenant_id: str, result_id: str) -> dict[str, Any] | None:
        """Return a cached screening result, or None on miss or error."""
        key = self._key(tenant_id, result_id)
        try:
            raw = self._backend.get(key)
        except Exception:
            LOG.debug("cache_get_error", exc_info=True)
            self._misses += 1
            return None
        if raw is None:
            self._misses += 1
            return None
        self._hits += 1
        return json.loads(raw)

    def put(self, tenant_id: str, result_id: str, row: dict[str, Any]) -> None:
        """Cache a screening result."""
        key = self._key(tenant_id, result_id)
        try:
            self._backend.setex(key, self._ttl, json.dumps(row, separators=(",", ":")))
        except Exception:
            LOG.debug("cache_put_error", exc_info=True)

    def invalidate(self, tenant_id: str) -> int:
        """Remove all cached results for a tenant. Returns count deleted."""
        try:
            matched = self._backend.keys(f"screen:{tenant_id}:*")
            if matched:
                return self._backend.delete(*matched)
        except Exception:
            LOG.debug("cache_invalidate_error", exc_info=True)
        return 0

    def invalidate_all(self) -> None:
        """Drop the entire cache — called after a list refresh."""
        try:
            self._backend.flushdb()
        except Exception:
            LOG.debug("cache_flush_error", exc_info=True)

    def healthy(self) -> bool:
        """Return True if the backend is reachable."""
        try:
            return self._backend.ping()
        except Exception:
            return False

    @property
    def hits(self) -> int:
        """Cache hits since start."""
        return self._hits

    @property
    def misses(self) -> int:
        """Cache misses since start."""
        return self._misses

    @property
    def hit_rate(self) -> float:
        """Cache hit rate as a fraction."""
        total = self._hits + self._misses
        return self._hits / total if total > 0 else 0.0

    def to_row(self) -> dict[str, Any]:
        """Diagnostic row for the readiness endpoint."""
        return {
            "backend": type(self._backend).__name__,
            "healthy": self.healthy(),
            "ttl_seconds": self._ttl,
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": round(self.hit_rate, 4),
        }


def valkey_backend(url: str = "redis://localhost:6379/0") -> CacheBackend:
    """Build a Valkey (Redis) backend from a URL."""
    import redis

    return redis.Redis.from_url(url, decode_responses=True)  # type: ignore[return-value]
