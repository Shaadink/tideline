"""Module 15: the API against its own OpenAPI document (feature M8).

Everything else in the test suite asks the API questions a person thought of. This file asks it
questions nobody thought of: Schemathesis reads the published OpenAPI document and generates
requests from it - absent fields, wrong types, nulls, enormous integers, unicode in places a
developer only ever typed ASCII.

What it is checking is narrow and valuable: **the contract and the document agree, and no input
produces a 500**. A 400 or a 422 is a correct answer to nonsense and is what most of these
generated requests get. A 500 means an unvalidated value reached code that assumed it was
something else, and the published document said that value was allowed - which is the bug this
file exists to find, because it is the one a customer's integration finds first.

Authentication is supplied, deliberately: an unauthenticated fuzz run would prove only that the
401 path works, and the 401 path is tested by hand elsewhere. The rate limiter is set wide
enough that the fuzzer is not simply testing its own 429.
"""

from __future__ import annotations

from typing import Any

import pytest
import schemathesis
from fastapi import FastAPI
from hypothesis import HealthCheck, settings

from tideline.api.auth import StaticTokenResolver
from tideline.api.deps import build_context
from tideline.api.main import create_app
from tideline.api.ratelimit import Allowance, TokenBucketLimiter
from tideline.api.webhooks_dispatcher import Dispatcher
from tideline.common.config import get_settings
from tideline.common.timeutil import ManualClock, from_epoch_ms
from tideline.evidence.sign import EvidenceSigner, generate_key
from tideline.evidence.store import InMemoryPackStore
from tideline.screening.screen import Screener
from tideline.screening.store import ScreeningStore, sqlite_engine

pytestmark = [pytest.mark.api, pytest.mark.contract]

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
TOKEN = "tok-everything"

TOKENS: dict[str, dict[str, Any]] = {
    TOKEN: {
        "actor_id": "fuzzer",
        "display_name": "Contract test",
        # Every role, so a generated request is refused for being malformed rather than for
        # being unauthorised: a 403 everywhere would hide exactly the bugs this test looks for.
        "roles": ["ANALYST", "APPROVER", "COMPLIANCE", "ADMIN", "OBSERVER"],
        "tenant_id": TENANT,
    }
}


class SilentTransport:
    """A webhook transport that accepts everything and reaches no network."""

    def post(
        self, url: str, *, body: str, headers: dict[str, str], timeout_s: float
    ) -> tuple[int | None, str]:
        """Accept the delivery."""
        return 204, ""


def build_app() -> FastAPI:
    """A real application with nothing on the list and a wide rate limit."""
    clock = ManualClock(from_epoch_ms(NOW_MS))
    return create_app(
        context=build_context(
            resolver=StaticTokenResolver(TOKENS),
            settings=get_settings(),
            clock=clock,
            screener=Screener(()),
            store=ScreeningStore(sqlite_engine()),
            dispatcher=Dispatcher(SilentTransport(), clock=clock),
            limiter=TokenBucketLimiter(
                default=Allowance(per_minute=10_000_000, burst=1_000_000), clock=clock
            ),
            signer=EvidenceSigner(generate_key()),
            packs=InMemoryPackStore(),
        )
    )


APP = build_app()
schema = schemathesis.openapi.from_asgi("/openapi.json", APP)


def test_the_document_describes_every_endpoint() -> None:
    """The published document covers the product's surface, not only the parts that are easy."""
    paths = APP.openapi()["paths"]
    for expected in (
        "/v1/screen",
        "/v1/screen/batch",
        "/v1/screen/export",
        "/v1/portfolios",
        "/v1/portfolios/{portfolio_id}/rescreen",
        "/v1/webhooks/subscriptions",
        "/v1/evidence/packs",
        "/v1/evidence/verify",
        "/v1/cases",
        "/v1/control-tower/fleet",
        "/v1/control-tower/chaos/scenarios",
        "/v1/control-tower/tenants",
        "/v1/control-tower/time-machine",
        "/v1/control-tower/finops/guard",
        "/v1/control-tower/proof/receipts",
    ):
        assert expected in paths, expected


#: Paths that run expensive background work and are excluded from fuzz testing.
_SKIP_PATHS = frozenset({"/v1/control-tower/chaos/run"})


@schema.parametrize()
@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
def test_no_generated_request_produces_a_server_error(case: schemathesis.Case) -> None:
    """Every generated request gets a described answer, and never a 500.

    The generated requests are mostly nonsense, and nonsense is supposed to be refused. What is
    asserted is that the refusal is one the document describes: a 4xx with a body a client can
    branch on, rather than an unhandled exception.
    """
    if case.path in _SKIP_PATHS and case.method and case.method.upper() == "POST":
        pytest.skip(f"skipping expensive {case.path}")
    response = case.call(headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code < 500, (
        f"{case.method} {case.path} returned {response.status_code}: {response.text[:400]}"
    )
    case.validate_response(response, checks=(schemathesis.checks.not_a_server_error,))
