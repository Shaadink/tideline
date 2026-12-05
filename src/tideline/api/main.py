"""The application: wiring, error mapping, and what a caller is told (feature M7).

Two things in here are worth more than the wiring.

**Domain errors become HTTP statuses in one place.** A refusal from the workbench - a
self-approval, a note on somebody else's tenant, a rationale that is not a reason - is raised by
the domain as a typed error and mapped here, once. A handler that caught its own exceptions and
chose its own status code would eventually disagree with another handler about what a 403 means,
and a client would have to learn both.

**A refusal says what was refused, and nothing else.** The body carries the error code, a
message written for a person, and the context the domain attached - never a stack trace, never a
hint about whether a case exists on another tenant. ``CaseNotFound`` is returned for a case that
is not there *and* for one that belongs to somebody else, deliberately: telling a caller that a
case exists but is not theirs is itself a disclosure.

Every response carries a request id, and every refusal is logged with it, so a support
conversation can start from one string the caller can read off their screen.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Final

import structlog
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from tideline.api.auth import ActorResolver, AuthError, static_resolver_from_env
from tideline.api.deps import WorkbenchContext, build_context
from tideline.api.ratelimit import RateLimited, TokenBucketLimiter
from tideline.api.routers import cases as cases_router
from tideline.api.routers import control_tower as control_tower_router
from tideline.api.routers import evidence as evidence_router
from tideline.api.routers import portfolios as portfolios_router
from tideline.api.routers import screen as screen_router
from tideline.api.routers import webhooks as webhooks_router
from tideline.api.siem import SiemError
from tideline.api.webhooks_dispatcher import Dispatcher, WebhookError
from tideline.common.config import Settings, get_settings
from tideline.common.errors import ConfigError, TidelineError
from tideline.common.timeutil import TimeError
from tideline.evidence.manifest import ManifestError
from tideline.evidence.pack import PackError
from tideline.evidence.report import ReportError
from tideline.evidence.sign import SigningError
from tideline.evidence.store import PackNotFound
from tideline.screening.models import ScreeningError
from tideline.screening.screen import Screener
from tideline.screening.store import ScreeningStore
from tideline.workbench.cases import CaseNotFound, CaseService
from tideline.workbench.four_eyes import FourEyesError, SelfApproval
from tideline.workbench.models import (
    InvalidTransition,
    PermissionDenied,
    WorkbenchError,
)
from tideline.workbench.source import Vessel360Source

#: The header a caller can quote back to support.
REQUEST_ID_HEADER: Final[str] = "X-Request-Id"

#: Which HTTP status each domain error means. Written as data so the mapping can be read in one
#: glance, and so a new error type cannot quietly default to 500.
STATUS_FOR: Final[dict[type[Exception], int]] = {
    AuthError: status.HTTP_401_UNAUTHORIZED,
    PermissionDenied: status.HTTP_403_FORBIDDEN,
    SelfApproval: status.HTTP_403_FORBIDDEN,
    CaseNotFound: status.HTTP_404_NOT_FOUND,
    portfolios_router.PortfolioNotFound: status.HTTP_404_NOT_FOUND,
    webhooks_router.SubscriptionNotFound: status.HTTP_404_NOT_FOUND,
    PackNotFound: status.HTTP_404_NOT_FOUND,
    InvalidTransition: status.HTTP_409_CONFLICT,
    FourEyesError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
    WorkbenchError: status.HTTP_400_BAD_REQUEST,
    # An instant a caller sent that no timestamp can hold is a bad request, not a fault here.
    TimeError: status.HTTP_400_BAD_REQUEST,
    ScreeningError: status.HTTP_400_BAD_REQUEST,
    WebhookError: status.HTTP_400_BAD_REQUEST,
    SiemError: status.HTTP_400_BAD_REQUEST,
    PackError: status.HTTP_400_BAD_REQUEST,
    ManifestError: status.HTTP_400_BAD_REQUEST,
    SigningError: status.HTTP_400_BAD_REQUEST,
    ReportError: status.HTTP_400_BAD_REQUEST,
    control_tower_router.ChaosError: status.HTTP_409_CONFLICT,
    ConfigError: status.HTTP_500_INTERNAL_SERVER_ERROR,
}

LOG = structlog.get_logger(__name__)


def status_for(error: Exception) -> int:
    """Return the HTTP status for a domain error, most specific type first."""
    for kind in type(error).__mro__:
        if kind in STATUS_FOR:
            return STATUS_FOR[kind]
    return status.HTTP_500_INTERNAL_SERVER_ERROR  # pragma: no cover - unreachable for TidelineError


def error_body(error: Exception, *, request_id: str) -> dict[str, Any]:
    """Return the body of a refusal.

    The domain's own context is included because it is written for a caller - "this case already
    has an outcome waiting", with the proposer's id - and withholding it would turn a workable
    message into a mystery. Nothing is added here that the domain did not choose to say.
    """
    if isinstance(error, TidelineError):
        return {
            "error": getattr(error, "code", "error"),
            "message": str(error).split(" (")[0],
            "detail": error.to_dict().get("context", {}),
            "request_id": request_id,
        }
    return {  # pragma: no cover - the handler only registers for TidelineError
        "error": "internal_error",
        "message": "the request could not be completed",
        "request_id": request_id,
    }


def create_app(
    *,
    resolver: ActorResolver | None = None,
    service: CaseService | None = None,
    source: Vessel360Source | None = None,
    settings: Settings | None = None,
    context: WorkbenchContext | None = None,
    screener: Screener | None = None,
    store: ScreeningStore | None = None,
    dispatcher: Dispatcher | None = None,
    limiter: TokenBucketLimiter | None = None,
) -> FastAPI:
    """Build the API.

    Everything a request needs is passed in or defaulted here and held on the app, so a test and
    a deployment differ by their arguments rather than by their code path. When no resolver is
    given, the static token resolver is built from the environment - and that resolver refuses to
    run in a production-like environment unless the deployment has explicitly said so.
    """
    active_settings = get_settings() if settings is None else settings
    app = FastAPI(
        title="TIDELINE API",
        version="0.2.0",
        summary=(
            "Sanctions screening, portfolio monitoring, signed webhooks and the investigator "
            "workbench for maritime risk."
        ),
        description=(
            "Every operation names an actor and appends to a hash-chained audit trail. A "
            "disposition needs two different people: one to propose, one to approve. Every "
            "screening answer carries both time axes - the valid time it is about and the "
            "system time it was believed at - the policy version behind it, and the caveats "
            "that apply, so an answer given today can be reproduced in front of an auditor "
            "next year."
        ),
    )
    app.state.workbench = (
        build_context(
            resolver=static_resolver_from_env(active_settings) if resolver is None else resolver,
            service=service,
            source=source,
            settings=active_settings,
            screener=screener,
            store=store,
            dispatcher=dispatcher,
            limiter=limiter,
        )
        if context is None
        else context
    )
    app.include_router(cases_router.router)
    app.include_router(screen_router.router)
    app.include_router(portfolios_router.router)
    app.include_router(webhooks_router.router)
    app.include_router(evidence_router.router)
    app.include_router(control_tower_router.router)

    @app.middleware("http")
    async def attach_request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Any]]
    ) -> Any:
        """Give every request an id, and return it on every response."""
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
        response.headers[REQUEST_ID_HEADER] = request_id
        return response

    @app.exception_handler(TidelineError)
    async def domain_error(request: Request, error: Exception) -> JSONResponse:
        """Turn a domain refusal into a status and a body a caller can act on."""
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        code = status_for(error)
        LOG.info(
            "request_refused",
            request_id=request_id,
            status=code,
            error=getattr(error, "code", "error"),
            path=request.url.path,
        )
        response = JSONResponse(
            error_body(error, request_id=request_id),
            status_code=code,
        )
        response.headers[REQUEST_ID_HEADER] = request_id
        if isinstance(error, RateLimited):
            # A 429 without a Retry-After tells a client to back off by guesswork, and the
            # guesses are either rude or useless. This one is computed from the bucket's own
            # refill rate.
            response.headers["Retry-After"] = str(error.retry_after_seconds)
        return response

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, Any]:
        """Liveness: the process is up. No dependency is touched."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz() -> dict[str, Any]:
        """Readiness: the wiring this app was built with, so a deployment can be checked.

        It reports which resolver and which repository are in use, because "the static token
        resolver is live in staging" is exactly the sort of thing that should be visible rather
        than discovered.
        """
        context = app.state.workbench
        return {"status": "ready", **context.to_row()}

    return app


def app() -> FastAPI:
    """Entry point for ``uvicorn tideline.api.main:app --factory``."""
    return create_app()
