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

from fastapi import Depends, Header, Request, Response

from tideline.api.auth import ActorResolver, Principal, credential_from_header
from tideline.api.ratelimit import TokenBucketLimiter, Verdict
from tideline.api.webhooks_dispatcher import Dispatcher
from tideline.common.config import Settings, get_settings
from tideline.common.timeutil import Clock, SystemClock
from tideline.evidence.sign import EvidenceSigner, signer_from_settings
from tideline.evidence.store import InMemoryPackStore, PackStore
from tideline.screening.monitor import Monitor
from tideline.screening.screen import Screener
from tideline.screening.store import ScreeningStore, sqlite_engine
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
    screener: Screener
    store: ScreeningStore
    dispatcher: Dispatcher
    limiter: TokenBucketLimiter
    signer: EvidenceSigner
    packs: PackStore

    @property
    def monitor(self) -> Monitor:
        """A monitor over this context's screener and store.

        Built per use rather than held: it owns no state of its own, and one built fresh cannot
        be holding a screener from before the last list refresh.
        """
        return Monitor(self._screener_now(), self.store)

    def _screener_now(self) -> Screener:
        """Return the screener to answer with."""
        return self.screener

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
            "screening": {
                "designations_loaded": len(self.screener.rows),
                "lists": list(self.screener.lists),
                "store": type(self.store).__name__,
                "rate_limit": self.limiter.to_row(),
            },
            "evidence": {
                "key_id": self.signer.key_id,
                "packs": getattr(self.packs, "to_row", dict)(),
            },
        }


def build_context(
    *,
    resolver: ActorResolver,
    service: CaseService | None = None,
    source: Vessel360Source | None = None,
    settings: Settings | None = None,
    clock: Clock | None = None,
    screener: Screener | None = None,
    store: ScreeningStore | None = None,
    dispatcher: Dispatcher | None = None,
    limiter: TokenBucketLimiter | None = None,
    signer: EvidenceSigner | None = None,
    packs: PackStore | None = None,
) -> WorkbenchContext:
    """Build a context, defaulting anything the caller did not supply.

    The screening defaults are deliberately empty rather than absent: a deployment that has not
    loaded any designations answers CLEAR to everything, which is a dangerous thing to do
    quietly, so ``/readyz`` reports how many designations are loaded and which lists they came
    from. An empty screener is visible; a missing one would be a 500 on the first request.
    """
    active_clock = SystemClock() if clock is None else clock
    return WorkbenchContext(
        service=CaseService(clock=active_clock) if service is None else service,
        resolver=resolver,
        source=MemorySource() if source is None else source,
        settings=get_settings() if settings is None else settings,
        clock=active_clock,
        screener=Screener(()) if screener is None else screener,
        store=ScreeningStore(sqlite_engine()) if store is None else store,
        dispatcher=Dispatcher(clock=active_clock) if dispatcher is None else dispatcher,
        limiter=TokenBucketLimiter(clock=active_clock) if limiter is None else limiter,
        signer=(
            signer_from_settings(get_settings() if settings is None else settings)
            if signer is None
            else signer
        ),
        packs=InMemoryPackStore() if packs is None else packs,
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


def get_screener(context: ContextDep) -> Screener:
    """Return the screener this deployment answers from."""
    return context.screener


ScreenerDep = Annotated[Screener, Depends(get_screener)]


def get_store(context: ContextDep) -> ScreeningStore:
    """Return the screening store."""
    return context.store


StoreDep = Annotated[ScreeningStore, Depends(get_store)]


def get_dispatcher(context: ContextDep) -> Dispatcher:
    """Return the webhook dispatcher."""
    return context.dispatcher


DispatcherDep = Annotated[Dispatcher, Depends(get_dispatcher)]


def get_monitor(context: ContextDep) -> Monitor:
    """Return a monitor for this request."""
    return context.monitor


MonitorDep = Annotated[Monitor, Depends(get_monitor)]


def rate_limited(context: ContextDep, principal: PrincipalDep, response: Response) -> Verdict:
    """Spend one token of the caller's tenant allowance, and publish what is left.

    It takes no cost argument on purpose. A plain default on a dependency parameter becomes a
    query parameter in FastAPI, which would have published ``?cost=`` on every endpoint and let
    a caller charge themselves nothing; the batch paths call :func:`spend` instead.

    The headers go on the response whether the request was allowed or refused, so a client can
    see its allowance draining and slow down rather than discovering the limit at the 429.

    Raises:
        RateLimited: if the tenant has nothing left, carrying a real ``Retry-After`` computed
            from the bucket's own refill rate rather than a guessed constant.
    """
    verdict = context.limiter.require(principal.actor.tenant_id or principal.actor_id, cost=1.0)
    response.headers.update(verdict.headers())
    return verdict


RateDep = Annotated[Verdict, Depends(rate_limited)]


def spend(
    context: WorkbenchContext, principal: Principal, response: Response, *, cost: float
) -> Verdict:
    """Spend *cost* tokens for a batch-sized request, from inside a handler.

    A batch costs more than a single answer, and how much more is only known once the body has
    been parsed - which is after dependencies have run. So the cheap path uses :data:`RateDep`
    and the batch paths call this, once, before doing any work.

    Raises:
        RateLimited: if the tenant cannot afford the batch.
    """
    verdict = context.limiter.require(principal.actor.tenant_id or principal.actor_id, cost=cost)
    response.headers.update(verdict.headers())
    return verdict


def get_signer(context: ContextDep) -> EvidenceSigner:
    """Return the key evidence packs are signed with."""
    return context.signer


SignerDep = Annotated[EvidenceSigner, Depends(get_signer)]


def get_packs(context: ContextDep) -> PackStore:
    """Return the pack store."""
    return context.packs


PackStoreDep = Annotated[PackStore, Depends(get_packs)]
