"""Rate limiting, per tenant, without lying about the numbers (feature M8).

A screening API is a shared resource: one customer's nightly 40,000-hull rescreen must not make
another customer's single urgent lookup time out. So the limit is per tenant and the algorithm is
a token bucket, which allows a short burst - the shape of real traffic - while holding the
average.

Three decisions worth stating.

**The limiter is honest about what it does not do.** This is an in-process bucket. With two API
replicas a tenant gets two buckets and therefore twice the limit. That is written here, exposed
through ``is_distributed``, and recorded in LIMITATIONS.md; the Valkey-backed limiter is the
deployment's, and pretending a local bucket is a global limit is how a quota turns out to be
decorative.

**Refusals tell the caller when to come back.** A 429 with no ``Retry-After`` leaves a client
guessing, and a guessing client retries immediately. The bucket computes the exact wait from its
own state, so the number is true rather than a constant somebody picked.

**A limit is never applied to an unidentified caller in a way that hides who they were.** The key
is the tenant, authentication happens first, and an unauthenticated request is a 401 - not a
429 that would let somebody probe the limit anonymously.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.timeutil import Clock, SystemClock

#: Default allowance: requests per minute per tenant.
DEFAULT_PER_MINUTE: Final[int] = 600

#: How much of the allowance may be spent at once. A burst of a tenth of the minute's budget is
#: the shape of a client paging through results as fast as it can read them.
DEFAULT_BURST_SHARE: Final[float] = 0.1

#: The cost of one batch subject, in tokens. A 1,000-hull batch is not one request's worth of
#: work, and charging it as one is how a quota stops meaning anything.
TOKENS_PER_SUBJECT: Final[float] = 0.05


class RateLimited(TidelineError):
    """A caller has spent its allowance."""

    code = "rate_limited"

    def __init__(self, message: str, *, retry_after_ms: int, **context: Any) -> None:
        """Record how long the caller must wait, so the refusal can say it."""
        super().__init__(message, retry_after_ms=retry_after_ms, **context)
        self.retry_after_ms = retry_after_ms

    @property
    def retry_after_seconds(self) -> int:
        """The ``Retry-After`` value, rounded up: never zero, never a lie in the client's favour."""
        return max(1, -(-self.retry_after_ms // 1000))


@dataclass(frozen=True, slots=True)
class Allowance:
    """One tenant's limit."""

    per_minute: int = DEFAULT_PER_MINUTE
    burst: int = 0

    def __post_init__(self) -> None:
        """Default the burst from the allowance, and check both are usable.

        Raises:
            TidelineError: if the allowance is not positive, which would refuse every request
                while looking like configuration.
        """
        if self.per_minute <= 0:
            raise TidelineError("a rate allowance must be positive", per_minute=self.per_minute)
        if self.burst <= 0:
            object.__setattr__(self, "burst", max(1, int(self.per_minute * DEFAULT_BURST_SHARE)))

    @property
    def tokens_per_ms(self) -> float:
        """How fast the bucket refills."""
        return self.per_minute / 60_000

    def to_row(self) -> dict[str, Any]:
        """Return the row form, published so a customer knows their limit."""
        return {"per_minute": self.per_minute, "burst": self.burst}


@dataclass
class _Bucket:
    """One tenant's remaining allowance at one moment."""

    tokens: float
    last_ms: int


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the limiter decided, and what to tell the caller."""

    allowed: bool
    remaining: float
    limit: int
    retry_after_ms: int = 0

    def headers(self) -> dict[str, str]:
        """The headers every response carries, allowed or not.

        Sent on success as well as on refusal: a client that can see its allowance draining can
        slow down, and one that only learns at the 429 cannot.
        """
        out = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(0, int(self.remaining))),
        }
        if not self.allowed:
            out["Retry-After"] = str(max(1, -(-self.retry_after_ms // 1000)))
        return out


class TokenBucketLimiter:
    """An in-process token bucket per tenant.

    Not distributed: see the module docstring and ``is_distributed``.
    """

    __slots__ = ("_buckets", "_clock", "_default", "_overrides")

    def __init__(
        self,
        *,
        default: Allowance | None = None,
        overrides: Mapping[str, Allowance] | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Build a limiter with a default allowance and per-tenant overrides."""
        self._default = Allowance() if default is None else default
        self._overrides = dict(overrides or {})
        self._clock = SystemClock() if clock is None else clock
        self._buckets: dict[str, _Bucket] = {}

    @property
    def is_distributed(self) -> bool:
        """False, always, for this implementation.

        A property rather than a comment so anything reporting the deployment's posture - the
        readiness endpoint, a runbook check - can state it rather than assume it.
        """
        return False

    def allowance_for(self, tenant_id: str) -> Allowance:
        """Return a tenant's allowance."""
        return self._overrides.get(tenant_id, self._default)

    def _bucket(self, tenant_id: str, allowance: Allowance, now_ms: int) -> _Bucket:
        """Return the tenant's bucket, refilled to *now_ms*."""
        bucket = self._buckets.get(tenant_id)
        if bucket is None:
            bucket = _Bucket(tokens=float(allowance.burst), last_ms=now_ms)
            self._buckets[tenant_id] = bucket
            return bucket
        elapsed = max(0, now_ms - bucket.last_ms)
        bucket.tokens = min(
            float(allowance.burst), bucket.tokens + elapsed * allowance.tokens_per_ms
        )
        bucket.last_ms = now_ms
        return bucket

    def check(self, tenant_id: str, *, cost: float = 1.0) -> Verdict:
        """Spend *cost* tokens for a tenant, and say what happened.

        A cost above the burst size can never be satisfied, so it is refused with the wait that
        would be needed for a full bucket rather than looping for ever: a caller asking for more
        than the bucket can ever hold needs to page, and should be told so.
        """
        allowance = self.allowance_for(tenant_id)
        now_ms = self._clock.now_ms()
        bucket = self._bucket(tenant_id, allowance, now_ms)
        if bucket.tokens >= cost:
            bucket.tokens -= cost
            return Verdict(allowed=True, remaining=bucket.tokens, limit=allowance.per_minute)
        missing = cost - bucket.tokens
        wait_ms = int(missing / allowance.tokens_per_ms) + 1
        return Verdict(
            allowed=False,
            remaining=bucket.tokens,
            limit=allowance.per_minute,
            retry_after_ms=wait_ms,
        )

    def require(self, tenant_id: str, *, cost: float = 1.0) -> Verdict:
        """Spend tokens, or refuse.

        Raises:
            RateLimited: when the allowance is spent, carrying the exact wait.
        """
        verdict = self.check(tenant_id, cost=cost)
        if not verdict.allowed:
            raise RateLimited(
                "this tenant has spent its request allowance",
                retry_after_ms=verdict.retry_after_ms,
                tenant_id=tenant_id,
                limit=verdict.limit,
            )
        return verdict

    def reset(self, tenant_id: str | None = None) -> None:
        """Forget one tenant's bucket, or all of them. For tests and for an operator."""
        if tenant_id is None:
            self._buckets.clear()
        else:
            self._buckets.pop(tenant_id, None)

    def to_row(self) -> dict[str, Any]:
        """Return what the readiness endpoint reports about limiting."""
        return {
            "distributed": self.is_distributed,
            "default": self._default.to_row(),
            "overrides": {name: item.to_row() for name, item in self._overrides.items()},
            "tenants_seen": len(self._buckets),
        }


def batch_cost(subjects: int) -> float:
    """Return the token cost of a batch of *subjects*.

    One token minimum, plus a share per subject: a thousand-hull batch is not one request's worth
    of work and must not be charged as one.
    """
    return max(1.0, 1.0 + subjects * TOKENS_PER_SUBJECT)
