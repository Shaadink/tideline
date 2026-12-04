"""Screening endpoints: one hull, a batch, and the SIEM rendering of either (feature M8).

Three decisions in here are worth naming, because they are what separates a screening API a
compliance team can rely on from one that merely returns JSON.

**Every answer carries both time axes, the policy version and its caveats.** They are not
optional fields a client may ignore: they are what makes an answer reproducible six months later
in front of an auditor, and they come straight off the domain's ``to_row()`` rather than being
assembled here.

**A batch is accounted for, not just answered.** The response carries a conservation receipt -
offered, decided, rejected, by decision - and the domain asserts it balances before the response
is built. A customer who uploads nine hundred hulls and gets eight hundred and ninety answers
must be told about the ten, not left to count.

**A batch costs more than a question.** The rate limiter is charged per subject, after the body
is parsed, so a thousand-hull batch cannot be sent at single-request rates. ``Retry-After`` is
computed from the bucket's own refill rate.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response, status

from tideline.api.deps import ContextDep, PrincipalDep, RateDep, spend
from tideline.api.ratelimit import batch_cost
from tideline.api.schemas.screening import ScreenBatchIn, ScreenIn, SiemExportIn
from tideline.api.siem import (
    SiemFormat,
    as_ndjson,
    as_syslog,
    from_screening_row,
    render_batch,
)
from tideline.screening.models import BatchResult, ScreeningResult, Subject
from tideline.screening.screen import subject_from_row
from tideline.workbench.models import Role

router = APIRouter(prefix="/v1/screen", tags=["screening"])

#: Who may ask a screening question. An observer may: a regulator with a read-only share is
#: entitled to ask what a list said about a hull, and screening changes nothing.
MAY_SCREEN = (Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, Role.OBSERVER)


def _subjects(body: ScreenBatchIn | SiemExportIn) -> list[Subject]:
    """Build the domain's subjects from a validated batch body."""
    return [
        subject_from_row(item.as_row(), index=index) for index, item in enumerate(body.subjects)
    ]


def _moments(context: ContextDep, body: ScreenIn | ScreenBatchIn) -> tuple[int, int]:
    """Return the valid time and system time to answer at."""
    as_of = context.now_ms if body.as_of_ms is None else body.as_of_ms
    known = as_of if body.known_at_ms is None else body.known_at_ms
    return as_of, known


@router.post("", status_code=status.HTTP_200_OK)
def screen_one(
    body: ScreenIn,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Screen one hull against the designations in force at a stated moment."""
    principal.actor.require(*MAY_SCREEN, action="screening")
    as_of, known = _moments(context, body)
    result: ScreeningResult = context.screener.screen(
        subject_from_row(body.subject.as_row()),
        as_of_ms=as_of,
        known_at_ms=known,
        include_ownership=body.include_ownership,
    )
    return result.to_row()


@router.post("/batch", status_code=status.HTTP_200_OK)
def screen_batch(
    body: ScreenBatchIn,
    context: ContextDep,
    principal: PrincipalDep,
    response: Response,
) -> dict[str, Any]:
    """Screen a batch of hulls, with a receipt that accounts for every one offered."""
    principal.actor.require(*MAY_SCREEN, action="screening")
    spend(context, principal, response, cost=batch_cost(len(body.subjects)))
    as_of, known = _moments(context, body)
    batch: BatchResult = context.screener.screen_many(
        _subjects(body),
        as_of_ms=as_of,
        known_at_ms=known,
        include_ownership=body.include_ownership,
    )
    return batch.to_row()


@router.post("/export", status_code=status.HTTP_200_OK)
def export_for_siem(
    body: SiemExportIn,
    context: ContextDep,
    principal: PrincipalDep,
    response: Response,
) -> Response:
    """Screen a batch and return the answers in a SIEM's own wire format.

    Returned as text rather than as JSON holding strings, because what a log shipper wants is the
    bytes it would read off a file or a syslog socket. ECS comes back as newline-delimited JSON;
    CEF and LEEF come back one event per line, escaped for their own grammars - a vessel name
    with a pipe in it shifts a CEF field if it is not, which is how a SIEM silently mis-parses a
    whole feed.
    """
    principal.actor.require(*MAY_SCREEN, action="screening")
    spend(context, principal, response, cost=batch_cost(len(body.subjects)))
    as_of, known = _moments(context, body)
    batch = context.screener.screen_many(
        _subjects(body),
        as_of_ms=as_of,
        known_at_ms=known,
        include_ownership=body.include_ownership,
    )
    tenant = principal.actor.tenant_id or principal.actor_id
    events = [from_screening_row(item.to_row(), tenant_id=tenant) for item in batch.results]
    wanted = SiemFormat(body.siem_format)
    if wanted is SiemFormat.ECS and not body.syslog:
        text = as_ndjson(events)
    elif body.syslog:
        text = "\n".join(
            as_syslog(event, siem_format=SiemFormat.CEF if wanted is SiemFormat.ECS else wanted)
            for event in events
        )
    else:
        text = "\n".join(str(line) for line in render_batch(events, siem_format=wanted))
    out = Response(
        content=text,
        media_type="application/x-ndjson" if wanted is SiemFormat.ECS else "text/plain",
        status_code=status.HTTP_200_OK,
    )
    out.headers["X-Tideline-Events"] = str(len(events))
    out.headers["X-Tideline-Offered"] = str(batch.receipt.offered)
    for key, value in response.headers.items():
        out.headers.setdefault(key, value)
    return out
