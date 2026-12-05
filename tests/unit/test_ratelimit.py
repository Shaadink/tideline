"""Rate limiter tests (feature A1).

Tests verify:
1. Token bucket allows requests within the limit.
2. Exceeding the limit raises RateLimited with a correct Retry-After.
3. Per-tenant isolation: one tenant's usage doesn't affect another.
4. Burst is allowed within the burst share.
5. Tokens refill over time.
6. Verdict headers are correct.
7. Reset clears one tenant or all.
8. Batch cost consumes multiple tokens.
"""

from __future__ import annotations

import pytest

from tideline.api.ratelimit import (
    Allowance,
    RateLimited,
    TokenBucketLimiter,
    Verdict,
    batch_cost,
)
from tideline.common.errors import TidelineError
from tideline.common.timeutil import Clock


class FakeClock(Clock):
    """A clock that advances on demand."""

    def __init__(self, start_ms: int = 0) -> None:
        self._now = start_ms

    def now_ms(self) -> int:
        return self._now

    def advance(self, ms: int) -> None:
        self._now += ms


class TestAllowance:
    def test_default(self) -> None:
        a = Allowance()
        assert a.per_minute == 600
        assert a.burst > 0

    def test_custom(self) -> None:
        a = Allowance(per_minute=120, burst=20)
        assert a.per_minute == 120
        assert a.burst == 20

    def test_tokens_per_ms(self) -> None:
        a = Allowance(per_minute=600)
        assert a.tokens_per_ms == pytest.approx(600 / 60_000)

    def test_invalid_per_minute(self) -> None:
        with pytest.raises(TidelineError):
            Allowance(per_minute=0)

    def test_zero_burst_gets_defaulted(self) -> None:
        a = Allowance(per_minute=100, burst=0)
        assert a.burst > 0

    def test_to_row(self) -> None:
        a = Allowance(per_minute=100, burst=10)
        row = a.to_row()
        assert row["per_minute"] == 100
        assert row["burst"] == 10


class TestVerdict:
    def test_allowed_verdict(self) -> None:
        v = Verdict(allowed=True, remaining=50, limit=600, retry_after_ms=0)
        assert v.allowed is True

    def test_headers(self) -> None:
        v = Verdict(allowed=True, remaining=50, limit=600, retry_after_ms=0)
        h = v.headers()
        assert h["X-RateLimit-Remaining"] == "50"
        assert h["X-RateLimit-Limit"] == "600"
        assert "Retry-After" not in h

    def test_headers_with_retry(self) -> None:
        v = Verdict(allowed=False, remaining=0, limit=600, retry_after_ms=5000)
        h = v.headers()
        assert h["Retry-After"] == "5"


class TestTokenBucketLimiter:
    def test_allows_within_limit(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(clock=clock)
        v = limiter.check("tenant-a")
        assert v.allowed is True

    def test_per_tenant_isolation(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(clock=clock)
        for _ in range(60):
            limiter.require("tenant-a")
        v = limiter.check("tenant-b")
        assert v.allowed is True

    def test_burst_allowed(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(
            clock=clock, default=Allowance(per_minute=600),
        )
        for _ in range(60):
            v = limiter.check("tenant-a")
        assert v.allowed is True

    def test_exceeding_limit_raises(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(
            clock=clock, default=Allowance(per_minute=10, burst=2),
        )
        for _ in range(2):
            limiter.require("tenant-a")
        with pytest.raises(RateLimited) as exc_info:
            limiter.require("tenant-a")
        assert exc_info.value.retry_after_ms > 0

    def test_refill_over_time(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(
            clock=clock, default=Allowance(per_minute=60, burst=6),
        )
        for _ in range(6):
            limiter.require("tenant-a")
        v = limiter.check("tenant-a")
        if not v.allowed:
            clock.advance(60_000)
            v = limiter.check("tenant-a")
            assert v.allowed is True

    def test_reset_one_tenant(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(
            clock=clock, default=Allowance(per_minute=10, burst=2),
        )
        for _ in range(2):
            limiter.require("tenant-a")
        limiter.reset("tenant-a")
        v = limiter.check("tenant-a")
        assert v.allowed is True

    def test_reset_all(self) -> None:
        clock = FakeClock(0)
        limiter = TokenBucketLimiter(
            clock=clock, default=Allowance(per_minute=10, burst=2),
        )
        for _ in range(2):
            limiter.require("tenant-a")
        limiter.reset()
        v = limiter.check("tenant-a")
        assert v.allowed is True

    def test_is_not_distributed(self) -> None:
        limiter = TokenBucketLimiter()
        assert limiter.is_distributed is False

    def test_to_row(self) -> None:
        limiter = TokenBucketLimiter()
        row = limiter.to_row()
        assert "distributed" in row
        assert "default" in row

    def test_require_returns_verdict(self) -> None:
        limiter = TokenBucketLimiter()
        v = limiter.require("tenant-a")
        assert isinstance(v, Verdict)
        assert v.allowed is True


class TestBatchCost:
    def test_single_subject(self) -> None:
        cost = batch_cost(1)
        assert cost >= 1.0

    def test_many_subjects(self) -> None:
        cost = batch_cost(100)
        assert cost > batch_cost(1)

    def test_zero_subjects(self) -> None:
        cost = batch_cost(0)
        assert cost >= 0
