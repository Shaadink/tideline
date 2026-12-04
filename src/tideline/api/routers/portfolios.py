"""Portfolio endpoints: upload a fleet, watch it, rescreen it (feature M8).

A portfolio is the thing a customer actually buys. Screening on demand answers a question they
already thought to ask; a portfolio answers the ones they did not - a hull in their book
designated on a Tuesday, three months after they financed it.

What the endpoints are careful about:

* **An upload is accounted for.** Parsing returns a receipt - offered, accepted, rejected,
  duplicated - and a row that could not be read is listed with its line number and the reason.
  Thirty silently dropped hulls look exactly like thirty clean hulls, and only one of those is
  true.
* **A rescreen reports changes, not answers.** Running it returns what moved since the last run,
  so a customer's integration is not obliged to diff four thousand results itself.
* **A dry run exists.** An operator can see what a rescreen *would* report without consuming the
  change, which is the only safe way to try a policy against a real book.
* **Tenancy is in the query, not in a filter afterwards.** Every store call carries the caller's
  tenant, and a portfolio belonging to somebody else is reported as absent rather than as
  forbidden: telling a caller that an id exists on another tenant is itself a disclosure.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Response, UploadFile, status

from tideline.api.deps import ContextDep, PrincipalDep, RateDep, spend
from tideline.api.ratelimit import batch_cost
from tideline.api.schemas.screening import MAX_PAGE, PortfolioIn, RescreenIn
from tideline.screening.models import ScreeningError
from tideline.screening.portfolio import (
    MAX_UPLOAD_BYTES,
    PortfolioEntry,
    build_portfolio,
    parse_csv,
)
from tideline.screening.screen import subject_from_row
from tideline.workbench.models import Role

router = APIRouter(prefix="/v1/portfolios", tags=["screening"])

#: Who may read a tenant's portfolios.
MAY_READ = (Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, Role.OBSERVER, Role.ADMIN)

#: Who may create, change or delete one. Configuring what a tenant monitors is administration,
#: not investigation, and an observer on a regulator share must not be able to do it.
MAY_CONFIGURE = (Role.ADMIN, Role.COMPLIANCE)


class PortfolioNotFound(ScreeningError):
    """No such portfolio on this tenant."""

    code = "portfolio_not_found"


def _load(context: ContextDep, portfolio_id: str, *, tenant_id: str) -> Any:
    """Return a portfolio, or refuse.

    Raises:
        PortfolioNotFound: for a portfolio that does not exist *and* for one on another tenant.
    """
    found = context.store.portfolio(portfolio_id, tenant_id=tenant_id)
    if found is None:
        raise PortfolioNotFound("no such portfolio", portfolio_id=portfolio_id)
    return found


@router.post("", status_code=status.HTTP_201_CREATED)
def create_portfolio(
    body: PortfolioIn,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Create a watched fleet from hulls given inline."""
    principal.actor.require(*MAY_CONFIGURE, action="creating a portfolio")
    tenant = principal.actor.tenant_id or principal.actor_id
    entries = tuple(
        PortfolioEntry(
            subject=subject_from_row(item.as_row(), index=index),
            added_at_ms=context.now_ms,
            line=index + 1,
        )
        for index, item in enumerate(body.vessels)
    )
    portfolio = build_portfolio(
        tenant_id=tenant,
        name=body.name,
        created_by=principal.actor_id,
        at_ms=context.now_ms,
        entries=entries,
        webhook_url=body.webhook_url,
        labels=body.labels,
    )
    context.store.save_portfolio(portfolio)
    return portfolio.to_row()


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_portfolio(
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
    name: Annotated[str, Form(min_length=1, max_length=200)],
    file: Annotated[UploadFile, File()],
    webhook_url: Annotated[str, Form(max_length=2048)] = "",
) -> dict[str, Any]:
    """Upload a CSV of hulls and create a portfolio from the rows that could be read.

    The response carries the parse receipt beside the portfolio, so the caller sees in one answer
    both what is now being watched and what their file failed to say.

    Raises:
        ScreeningError: if the file is larger than the cap, or if no row in it could be read. An
            empty portfolio is a subscription that will never fire and will look healthy doing
            it.
    """
    principal.actor.require(*MAY_CONFIGURE, action="creating a portfolio")
    tenant = principal.actor.tenant_id or principal.actor_id
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise ScreeningError(
            "this file is larger than one upload may carry",
            bytes_offered=len(content),
            limit=MAX_UPLOAD_BYTES,
        )
    parsed = parse_csv(content, at_ms=context.now_ms)
    portfolio = build_portfolio(
        tenant_id=tenant,
        name=name,
        created_by=principal.actor_id,
        at_ms=context.now_ms,
        entries=parsed.entries,
        webhook_url=webhook_url,
    )
    context.store.save_portfolio(portfolio)
    return {"portfolio": portfolio.to_row(), "upload": parsed.to_row()}


@router.get("", status_code=status.HTTP_200_OK)
def list_portfolios(
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> dict[str, Any]:
    """List this tenant's portfolios, newest first."""
    principal.actor.require(*MAY_READ, action="reading portfolios")
    tenant = principal.actor.tenant_id or principal.actor_id
    found = list(context.store.portfolios(tenant))
    return {
        "total": len(found),
        "limit": limit,
        "portfolios": [item.to_row() for item in found[:limit]],
    }


@router.get("/{portfolio_id}", status_code=status.HTTP_200_OK)
def read_portfolio(
    portfolio_id: str,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
    include_vessels: bool = False,
) -> dict[str, Any]:
    """Read one portfolio. The hull list is opt-in: a 50,000-hull fleet is not a response."""
    principal.actor.require(*MAY_READ, action="reading a portfolio")
    tenant = principal.actor.tenant_id or principal.actor_id
    portfolio = _load(context, portfolio_id, tenant_id=tenant)
    row: dict[str, Any] = portfolio.to_row(include_entries=include_vessels)
    return row


@router.delete("/{portfolio_id}", status_code=status.HTTP_200_OK)
def delete_portfolio(
    portfolio_id: str,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Stop watching a fleet."""
    principal.actor.require(*MAY_CONFIGURE, action="deleting a portfolio")
    tenant = principal.actor.tenant_id or principal.actor_id
    _load(context, portfolio_id, tenant_id=tenant)
    removed = context.store.delete_portfolio(portfolio_id, tenant_id=tenant)
    return {"portfolio_id": portfolio_id, "deleted": removed}


@router.post("/{portfolio_id}/rescreen", status_code=status.HTTP_200_OK)
def rescreen_portfolio(
    portfolio_id: str,
    body: RescreenIn,
    context: ContextDep,
    principal: PrincipalDep,
    response: Response,
) -> dict[str, Any]:
    """Rescreen a fleet and report what changed since the last run.

    Delivery is opt-in. A run that computes the changes and a run that also posts them to a
    customer's endpoint are different operations with different failure modes, and a rescreen
    whose answers are already stored must be re-runnable after a webhook outage without
    screening anything twice.
    """
    principal.actor.require(*MAY_READ, action="rescreening a portfolio")
    tenant = principal.actor.tenant_id or principal.actor_id
    portfolio = _load(context, portfolio_id, tenant_id=tenant)
    spend(context, principal, response, cost=batch_cost(len(portfolio)))
    run = context.monitor.rescreen(
        portfolio,
        at_ms=context.now_ms,
        as_of_ms=body.as_of_ms,
        known_at_ms=body.known_at_ms,
        remember=not body.dry_run,
    )
    row = run.to_row()
    if body.deliver and run.events:
        subscriptions = [item for item in context.store.subscriptions(tenant) if item.active]
        deliveries = [
            delivery
            for event in run.events
            for delivery in context.dispatcher.fan_out(subscriptions, event)
        ]
        row["deliveries"] = [item.to_row() for item in deliveries]
    else:
        row["deliveries"] = []
    return row
