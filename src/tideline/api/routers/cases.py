"""The workbench endpoints: cases, notes, attachments, the two steps, the trail (feature M7).

The routers are thin on purpose. Every rule - who may propose, what pauses a clock, what a
rationale has to be - lives in the domain, and a handler's job is to turn a request into one
service call and a service result into rows. A rule implemented in a handler is a rule the chaos
runner and the demo seeder do not get, and the whole point of putting the state machine in
``workbench/cases.py`` is that there is exactly one of it.

Two API decisions worth naming:

* **The published shape is ``to_row()``.** Responses are plain JSON built from the domain's own
  row forms rather than from a parallel set of response models, so the API cannot describe a
  field differently from the evidence pack that carries the same fact.
* **A state change is a POST to a named sub-resource**, not a PATCH with a state field.
  ``POST /cases/{id}/proposal`` and ``POST /cases/{id}/approval`` are different operations with
  different permissions, and a single mutable ``state`` field would invite a client to set
  ``CLOSED`` directly.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Query, Response, UploadFile, status

from tideline.api.deps import NowDep, PrincipalDep, ServiceDep, SourceDep
from tideline.api.schemas.cases import (
    MAX_PAGE,
    ApproveIn,
    AssignIn,
    NoteIn,
    OpenCaseIn,
    PriorityIn,
    ProposeIn,
    ReasonIn,
    ResumeIn,
)
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.workbench.inbox import (
    OPEN_STATES,
    InboxFilter,
    awaiting_my_approval,
    breaching_soon,
    build_inbox,
    my_queue,
)
from tideline.workbench.models import CaseAlert, CaseState, Priority, WorkbenchError

router = APIRouter(prefix="/v1", tags=["cases"])


def _filter_from_query(
    states: list[str],
    priorities: list[str],
    codes: list[str],
    bands: list[str],
    *,
    assignee_id: str | None,
    unassigned: bool,
    breached: bool,
    at_risk: bool,
    vessel_key: str | None,
) -> InboxFilter:
    """Build an inbox filter from query parameters.

    An unrecognised state or priority is an error rather than an empty result: a client with a
    typo in a filter must not be told, in effect, that the queue is empty.
    """
    try:
        wanted_states = frozenset(CaseState(value) for value in states) or OPEN_STATES
        wanted_priorities = frozenset(Priority[value] for value in priorities)
    except (ValueError, KeyError) as exc:
        raise WorkbenchError(
            "a filter value is not one this API knows",
            states=states,
            priorities=priorities,
            known_states=sorted(item.value for item in CaseState),
            known_priorities=sorted(item.label for item in Priority),
            detail=str(exc),
        ) from exc
    return InboxFilter(
        states=wanted_states,
        priorities=wanted_priorities,
        codes=frozenset(codes),
        bands=frozenset(bands),
        assignee_id=assignee_id,
        unassigned_only=unassigned,
        breached_only=breached,
        at_risk_only=at_risk,
        vessel_key=vessel_key,
    )


@router.post("/cases", status_code=status.HTTP_201_CREATED)
def open_case(body: OpenCaseIn, principal: PrincipalDep, service: ServiceDep) -> dict[str, Any]:
    """Open a case on a hull from one or more alerts."""
    case = service.open_case(
        principal.actor,
        vessel_key=body.vessel_key,
        alerts=[
            CaseAlert(
                alert_id=alert.alert_id,
                code=alert.code,
                vessel_key=alert.vessel_key,
                severity=alert.severity_value,
                window_start_ms=alert.window_start_ms,
                window_end_ms=alert.window_end_ms,
                alert_version=alert.alert_version,
                summary=alert.summary,
            )
            for alert in body.alerts
        ],
        tenant_id=principal.actor.tenant_id,
        risk_score=body.risk_score,
        risk_band=body.risk_band,
        labels=body.labels,
    )
    return case.to_row()


@router.get("/cases")
def list_cases(
    principal: PrincipalDep,
    service: ServiceDep,
    now: NowDep,
    state: Annotated[list[str], Query()] = [],  # noqa: B006 - FastAPI reads the default
    priority: Annotated[list[str], Query()] = [],  # noqa: B006
    code: Annotated[list[str], Query()] = [],  # noqa: B006
    band: Annotated[list[str], Query()] = [],  # noqa: B006
    assignee_id: Annotated[str | None, Query(max_length=128)] = None,
    unassigned: bool = False,
    breached: bool = False,
    at_risk: bool = False,
    vessel_key: Annotated[str | None, Query(max_length=64)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> dict[str, Any]:
    """Return the inbox: open cases first, worst within each priority."""
    page = build_inbox(
        service.cases(principal.actor),
        at_ms=now,
        where=_filter_from_query(
            state,
            priority,
            code,
            band,
            assignee_id=assignee_id,
            unassigned=unassigned,
            breached=breached,
            at_risk=at_risk,
            vessel_key=vessel_key,
        ),
        policy=service.policy,
        offset=offset,
        limit=limit,
    )
    return page.to_row()


@router.get("/queues/mine")
def my_cases(principal: PrincipalDep, service: ServiceDep, now: NowDep) -> dict[str, Any]:
    """Return the cases assigned to the caller."""
    return my_queue(
        service.cases(principal.actor), principal.actor, at_ms=now, policy=service.policy
    ).to_row()


@router.get("/queues/approvals")
def approval_queue(principal: PrincipalDep, service: ServiceDep, now: NowDep) -> dict[str, Any]:
    """Return proposals the caller could approve, their own excluded."""
    return awaiting_my_approval(
        service.cases(principal.actor), principal.actor, at_ms=now, policy=service.policy
    ).to_row()


@router.get("/queues/breaching")
def breaching_queue(principal: PrincipalDep, service: ServiceDep, now: NowDep) -> dict[str, Any]:
    """Return open cases at risk of breaching, or already breached."""
    return breaching_soon(service.cases(principal.actor), at_ms=now, policy=service.policy).to_row()


@router.get("/cases/{case_id}")
def read_case(case_id: str, principal: PrincipalDep, service: ServiceDep) -> dict[str, Any]:
    """Return everything about a case. The read itself is recorded in the trail."""
    return service.view(principal.actor, case_id).to_row()


@router.get("/cases/{case_id}/sla")
def read_sla(case_id: str, principal: PrincipalDep, service: ServiceDep) -> dict[str, Any]:
    """Return both SLA clocks for a case."""
    return service.sla(case_id, principal.actor).to_row()


@router.get("/cases/{case_id}/audit")
def read_audit(case_id: str, principal: PrincipalDep, service: ServiceDep) -> dict[str, Any]:
    """Return a case's audit trail, with the verdict of verifying its chain."""
    trail = service.audit(case_id, principal.actor)
    verdict = trail.verify()
    return {
        "case_id": case_id,
        "entries": trail.to_rows(),
        "digest": trail.digest(),
        "verification": verdict.to_row(),
    }


@router.post("/cases/{case_id}/assignment")
def assign_case(
    case_id: str, body: AssignIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Assign a case, which stops the first-touch clock."""
    return service.assign(principal.actor, case_id, assignee_id=body.assignee_id).to_row()


@router.post("/cases/{case_id}/priority")
def change_priority(
    case_id: str, body: PriorityIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Override a case's priority by hand, with a reason."""
    return service.set_priority(
        principal.actor, case_id, priority=body.priority, reason=body.reason
    ).to_row()


@router.post("/cases/{case_id}/notes", status_code=status.HTTP_201_CREATED)
def add_note(
    case_id: str, body: NoteIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Write a note. Notes are append-only; a correction names the note it supersedes."""
    note = service.add_note(
        principal.actor,
        case_id,
        body=body.body,
        supersedes=body.supersedes,
        shareable=body.shareable,
    )
    return note.to_row()


@router.get("/cases/{case_id}/notes")
def list_notes(case_id: str, principal: PrincipalDep, service: ServiceDep) -> dict[str, Any]:
    """Return a case's notes, oldest first, corrections included."""
    view = service.view(principal.actor, case_id)
    return {"case_id": case_id, "notes": [note.to_row() for note in view.notes]}


@router.post("/cases/{case_id}/attachments", status_code=status.HTTP_201_CREATED)
async def add_attachment(
    case_id: str,
    principal: PrincipalDep,
    service: ServiceDep,
    file: Annotated[UploadFile, File()],
) -> dict[str, Any]:
    """Attach a file.

    The digest is computed from the bytes received, never taken from the client, so an evidence
    pack a year later can prove the file it carries is the file that was attached. The content
    type is checked against an allow-list in the domain, because this file is served back to a
    browser.
    """
    content = await file.read()
    attachment = service.add_attachment(
        principal.actor,
        case_id,
        filename=file.filename or "attachment",
        content_type=file.content_type or "application/octet-stream",
        content=content,
    )
    return attachment.to_row()


@router.post("/cases/{case_id}/info-request")
def request_info(
    case_id: str, body: ReasonIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Park a case while somebody outside the team is asked for something.

    The only state that stops the resolution clock, which is why it needs a reason.
    """
    return service.request_info(principal.actor, case_id, reason=body.reason).to_row()


@router.post("/cases/{case_id}/resumption")
def resume_case(
    case_id: str, body: ResumeIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Restart a paused case, adding the wait to the excluded total."""
    return service.receive_info(principal.actor, case_id, note=body.note).to_row()


@router.post("/cases/{case_id}/proposal")
def propose_outcome(
    case_id: str, body: ProposeIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Propose an outcome. Not a decision until a different actor approves it."""
    return service.propose(
        principal.actor, case_id, outcome=body.outcome, rationale=body.rationale
    ).to_row()


@router.delete("/cases/{case_id}/proposal")
def withdraw_outcome(
    case_id: str,
    reason: Annotated[str, Query(min_length=12, max_length=4000)],
    principal: PrincipalDep,
    service: ServiceDep,
) -> dict[str, Any]:
    """Withdraw one's own proposal. Recorded as a withdrawal, never as a review."""
    return service.withdraw(principal.actor, case_id, reason=reason).to_row()


@router.post("/cases/{case_id}/approval")
def approve_outcome(
    case_id: str, body: ApproveIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Approve the waiting proposal, closing the case with a decision of record.

    Refused when the caller is the proposer, whatever roles they hold.
    """
    return service.approve(principal.actor, case_id, note=body.note).to_row()


@router.post("/cases/{case_id}/rejection")
def reject_outcome(
    case_id: str, body: ReasonIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Reject the waiting proposal and send the case back for more work."""
    return service.reject(principal.actor, case_id, reason=body.reason).to_row()


@router.post("/cases/{case_id}/reopening")
def reopen_case(
    case_id: str, body: ReasonIn, principal: PrincipalDep, service: ServiceDep
) -> dict[str, Any]:
    """Reopen a closed case, keeping the decision that was made."""
    return service.reopen(principal.actor, case_id, reason=body.reason).to_row()


@router.get("/vessels/{vessel_key}")
def vessel_360(
    vessel_key: str,
    principal: PrincipalDep,
    service: ServiceDep,
    source: SourceDep,
    now: NowDep,
    as_of_ms: Annotated[int | None, Query(ge=0, le=SENTINEL_END_MS)] = None,
    known_at_ms: Annotated[int | None, Query(ge=0, le=SENTINEL_END_MS)] = None,
    lookback_days: Annotated[int, Query(ge=1, le=3650)] = 365,
) -> dict[str, Any]:
    """Return the hull screen: identity, behaviour, sanctions, risk, history and the gaps.

    Both time axes are parameters. A caller cannot ask for "the latest" without saying when,
    which is what keeps the screen reproducible after a restatement.
    """
    from tideline.workbench.source import view_for

    moment = now if as_of_ms is None else as_of_ms
    cases = [case for case in service.cases(principal.actor) if case.vessel_key == vessel_key]
    view = view_for(
        source,
        vessel_key=vessel_key,
        as_of_ms=moment,
        known_at_ms=known_at_ms,
        cases=cases,
        lookback_days=lookback_days,
    )
    return view.to_row()


@router.get("/cases/{case_id}/attachments/{attachment_id}/metadata")
def attachment_metadata(
    case_id: str, attachment_id: str, principal: PrincipalDep, service: ServiceDep
) -> Response:
    """Return one attachment's metadata, or 404.

    The bytes are not served from here: they live in object storage and are fetched through a
    signed, expiring link issued by the evidence module (M9). An endpoint that streams an
    uploaded file back out of the application is how a content-type allow-list gets bypassed.
    """
    from fastapi.responses import JSONResponse

    view = service.view(principal.actor, case_id)
    for attachment in view.attachments:
        if attachment.attachment_id == attachment_id:
            return JSONResponse(attachment.to_row())
    return JSONResponse(
        {"error": "not_found", "message": "no such attachment on this case"},
        status_code=status.HTTP_404_NOT_FOUND,
    )
