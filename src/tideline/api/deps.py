"""What a request is given, and where it comes from (feature M7).

FastAPI dependencies, kept in one file so the wiring is visible in one place. The important part
is :class:`WorkbenchContext`: every collaborator a request needs - the case service, the actor
resolver, the hull-screen source, the clock - is held on the application rather than reached for
through a module global. A test builds a context with a manual clock and an in-memory repository;
a deployment builds one with Postgres and OIDC; no code in a router knows the difference.

The clock is part of the context for the same reason it is part of the service: an SLA breach has
to be a fact about a case at a stated moment, which it cannot be if a router reads the wall
clock.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, Request

from tideline.api.auth import ActorResolver, Principal, credential_from_header
from tideline.common.config import Settings, get_settings
from tideline.common.timeutil import Clock, SystemClock
from tideline.workbench.cases import CaseService
from tideline.workbench.source import MemorySource, Vessel360Source


@dataclass(frozen=True, slots=True)
class WorkbenchContext:
    """Everything a request needs, built once when the app starts."""

    service: CaseService
    resolver: ActorResolver
    source: Vessel360Source
    settings: Settings
    clock: Clock

    @property
    def now_ms(self) -> int:
        """The current moment, from the injected clock."""
        return self.clock.now_ms()

    def to_row(self) -> dict[str, Any]:
        """Return what the health endpoint reports about the wiring."""
        return {
            "resolver": self.resolver.issuer,
            "source": type(self.source).__name__,
            "repository": type(self.service.repository).__name__,
            "clock": type(self.clock).__name__,
            "env": self.settings.env,
        }


def build_context(
    *,
    resolver: ActorResolver,
    service: CaseService | None = None,
    source: Vessel360Source | None = None,
    settings: Settings | None = None,
    clock: Clock | None = None,
) -> WorkbenchContext:
    """Build a context, defaulting anything the caller did not supply."""
    active_clock = SystemClock() if clock is None else clock
    return WorkbenchContext(
        service=CaseService(clock=active_clock) if service is None else service,
        resolver=resolver,
        source=MemorySource() if source is None else source,
        settings=get_settings() if settings is None else settings,
        clock=active_clock,
    )


def get_context(request: Request) -> WorkbenchContext:
    """Return the context held on the application.

    Raises:
        RuntimeError: if the app was started without one, which is a wiring bug rather than a
            request problem and must not be reported to a caller as a 500 with no explanation.
    """
    context = getattr(request.app.state, "workbench", None)
    if not isinstance(context, WorkbenchContext):  # pragma: no cover - a wiring bug, not a request
        raise RuntimeError("the application was started without a workbench context")
    return context


ContextDep = Annotated[WorkbenchContext, Depends(get_context)]


def get_principal(
    context: ContextDep,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> Principal:
    """Identify the caller.

    Raises:
        AuthError: if there is no usable credential. There is no anonymous path: an audit entry
            that says "system" proves nothing about who decided.
    """
    return context.resolver.resolve(credential_from_header(authorization))


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def get_service(context: ContextDep) -> CaseService:
    """Return the case service."""
    return context.service


ServiceDep = Annotated[CaseService, Depends(get_service)]


def get_source(context: ContextDep) -> Vessel360Source:
    """Return the hull-screen source."""
    return context.source


SourceDep = Annotated[Vessel360Source, Depends(get_source)]


def now_ms(context: ContextDep) -> int:
    """Return the moment this request is being served at."""
    return context.now_ms


NowDep = Annotated[int, Depends(now_ms)]


def moment_or_now(context: WorkbenchContext) -> Callable[[int | None], int]:
    """Return a resolver for an optional ``as_of`` query parameter.

    Kept as a function so an endpoint that accepts "as at" and one that does not read the same
    way, and so the default is always the request's own moment rather than a fresh clock read
    half way down a handler.
    """

    def resolve(value: int | None) -> int:
        return context.now_ms if value is None else value

    return resolve
