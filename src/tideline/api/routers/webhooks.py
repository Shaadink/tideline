"""Webhook subscription endpoints, and the one that proves a receiver works (feature M8).

A signed webhook is only useful if the receiver verifies the signature, and the commonest reason
they do not is that nobody ever sent them one to try. So there is a test endpoint: it delivers a
real, really-signed event to the configured URL and returns every attempt, with the status the
receiver gave and the retry schedule that would follow. An integration that fails here fails
before it matters.

Secrets in this file travel in one direction. A subscription is created with its secret in the
request body; nothing ever returns it, ``to_row()`` does not carry it, and it is not logged. The
signing path needs it, so it is stored - today in the database column, with envelope encryption
in Key Vault still to come in M11, which is written down in LIMITATIONS rather than implied to
be already done.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, status

from tideline.api.deps import ContextDep, PrincipalDep, RateDep
from tideline.api.schemas.screening import MAX_PAGE, SubscriptionIn
from tideline.api.webhooks_dispatcher import (
    EventType,
    Subscription,
    WebhookError,
    event_for,
)
from tideline.common.hashing import sha256_hex
from tideline.workbench.models import Role

router = APIRouter(prefix="/v1/webhooks", tags=["screening"])

#: Configuring where a tenant's events go is administration.
MAY_CONFIGURE = (Role.ADMIN, Role.COMPLIANCE)


class SubscriptionNotFound(WebhookError):
    """No such subscription on this tenant."""

    code = "subscription_not_found"


def subscription_id_for(*, tenant_id: str, url: str, at_ms: int) -> str:
    """Return a deterministic subscription id."""
    return f"sub_{sha256_hex('|'.join([tenant_id, url.strip(), str(at_ms)]).encode())[:24]}"


def _load(context: ContextDep, subscription_id: str, *, tenant_id: str) -> Subscription:
    """Return a subscription, or refuse.

    Raises:
        SubscriptionNotFound: for one that does not exist and for one on another tenant.
    """
    for item in context.store.subscriptions(tenant_id):
        if item.subscription_id == subscription_id:
            return item
    raise SubscriptionNotFound("no such subscription", subscription_id=subscription_id)


@router.post("/subscriptions", status_code=status.HTTP_201_CREATED)
def create_subscription(
    body: SubscriptionIn,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Register an endpoint for this tenant's events.

    Raises:
        WebhookError: if the URL is not https, or the secret is too short. Plain http is refused
            outright: a signature proves who sent a payload and does nothing to stop anybody
            reading it, and these payloads name the vessels a bank is investigating.
    """
    principal.actor.require(*MAY_CONFIGURE, action="registering a webhook")
    tenant = principal.actor.tenant_id or principal.actor_id
    subscription = Subscription(
        subscription_id=subscription_id_for(tenant_id=tenant, url=body.url, at_ms=context.now_ms),
        tenant_id=tenant,
        url=body.url,
        secret=body.secret,
        events=frozenset(body.events),
        active=body.active,
    )
    context.store.save_subscription(subscription, at_ms=context.now_ms)
    return subscription.to_row()


@router.get("/subscriptions", status_code=status.HTTP_200_OK)
def list_subscriptions(
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> dict[str, Any]:
    """List this tenant's subscriptions. No secret is in the answer."""
    principal.actor.require(*MAY_CONFIGURE, action="reading webhooks")
    tenant = principal.actor.tenant_id or principal.actor_id
    found = list(context.store.subscriptions(tenant))
    return {
        "total": len(found),
        "subscriptions": [item.to_row() for item in found[:limit]],
        "events_available": sorted(item.value for item in EventType),
    }


@router.delete("/subscriptions/{subscription_id}", status_code=status.HTTP_200_OK)
def delete_subscription(
    subscription_id: str,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Stop delivering to an endpoint."""
    principal.actor.require(*MAY_CONFIGURE, action="deleting a webhook")
    tenant = principal.actor.tenant_id or principal.actor_id
    _load(context, subscription_id, tenant_id=tenant)
    removed = context.store.delete_subscription(subscription_id, tenant_id=tenant)
    return {"subscription_id": subscription_id, "deleted": removed}


@router.post("/subscriptions/{subscription_id}/test", status_code=status.HTTP_200_OK)
def test_subscription(
    subscription_id: str,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Deliver a signed ping, and return every attempt it took.

    The ping is a real event with a real signature over a real timestamp, because a test that
    skipped the signature would pass against a receiver that ignores it - which is the failure
    this endpoint exists to catch.
    """
    principal.actor.require(*MAY_CONFIGURE, action="testing a webhook")
    tenant = principal.actor.tenant_id or principal.actor_id
    subscription = _load(context, subscription_id, tenant_id=tenant)
    event = event_for(
        event_type=EventType.PING,
        tenant_id=tenant,
        occurred_at_ms=context.now_ms,
        subject=subscription_id,
        payload={
            "message": "If you are reading this, your endpoint is reachable and the signature "
            "header is the one to verify.",
            "signature_header": "X-Tideline-Signature",
            "requested_by": principal.actor_id,
        },
    )
    delivery = context.dispatcher.deliver(subscription, event)
    return delivery.to_row()
