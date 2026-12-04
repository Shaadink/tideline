"""The case service: every change to a case, and the audit entry that goes with it (M7).

One rule shapes this module: **no state change without an audit entry, in the same call.** Not a
hook, not a decorator, not a listener that could be unregistered - the function that changes a
case writes the entry before it stores the result, and there is no path through this file that
does one without the other. An audit trail that is maintained somewhere else eventually is not an
audit trail.

Three further properties worth stating because they are invariants, not preferences:

* **Cases are immutable values.** Every operation builds a new :class:`Case` with
  ``dataclasses.replace``; nothing is edited in place. What is stored is the latest value, and
  the sequence of states is reconstructible from the trail.
* **A tenant cannot see another tenant's case.** Checked here, in the service, as well as by
  Postgres RLS and OPA later (M11). Defence in depth means the check exists where the decision
  is made, not only where the rows live.
* **Notes and attachments are added, never changed.** A correction is a new note naming the one
  it supersedes.

The service takes a clock, so a test can advance time deliberately and an SLA breach is a fact
about a case rather than about how long a test took to run.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import Clock, SystemClock
from tideline.scoring.composite import RiskScore
from tideline.workbench.audit import AuditAction, AuditEntry, AuditTrail, ChainVerdict
from tideline.workbench.four_eyes import (
    check_may_approve,
    check_may_propose,
    check_may_reject,
    check_may_reopen,
    check_may_withdraw,
    check_rationale,
)
from tideline.workbench.models import (
    Actor,
    Attachment,
    Case,
    CaseAlert,
    CaseState,
    Decision,
    InvalidTransition,
    Note,
    Outcome,
    PermissionDenied,
    Priority,
    Proposal,
    Role,
    WorkbenchError,
    case_id_for,
    priority_for,
)
from tideline.workbench.sla import SlaPolicy, SlaReading, default_policy, read_sla


class CaseNotFound(WorkbenchError):
    """A case id does not exist, or does not exist for this tenant."""

    code = "case_not_found"


class Repository(Protocol):
    """What the service needs from storage.

    Narrow on purpose: an in-memory implementation runs the unit tests and the SQLAlchemy one
    (``store.py``) runs the API, and neither is allowed to grow behaviour the other lacks.
    """

    def save(self, case: Case) -> None:
        """Store *case* as its current value."""
        ...

    def get(self, case_id: str) -> Case | None:
        """Return a case, or None."""
        ...

    def cases(self, tenant_id: str) -> Sequence[Case]:
        """Return every case of one tenant."""
        ...

    def trail(self, case_id: str) -> AuditTrail:
        """Return a case's audit trail."""
        ...

    def append_entry(self, entry: AuditEntry) -> None:
        """Persist one audit entry."""
        ...

    def add_note(self, note: Note) -> None:
        """Persist one note."""
        ...

    def notes(self, case_id: str) -> Sequence[Note]:
        """Return a case's notes, oldest first."""
        ...

    def add_attachment(self, attachment: Attachment) -> None:
        """Persist one attachment's metadata."""
        ...

    def attachments(self, case_id: str) -> Sequence[Attachment]:
        """Return a case's attachments, oldest first."""
        ...


class InMemoryRepository:
    """Storage for tests and for the chaos runner. Holds values, enforces nothing."""

    __slots__ = ("_attachments", "_cases", "_notes", "_trails")

    def __init__(self) -> None:
        """Start empty."""
        self._cases: dict[str, Case] = {}
        self._trails: dict[str, AuditTrail] = {}
        self._notes: dict[str, list[Note]] = {}
        self._attachments: dict[str, list[Attachment]] = {}

    def save(self, case: Case) -> None:
        """Store *case*."""
        self._cases[case.case_id] = case

    def get(self, case_id: str) -> Case | None:
        """Return a case, or None."""
        return self._cases.get(case_id)

    def cases(self, tenant_id: str) -> Sequence[Case]:
        """Return every case of one tenant, newest first."""
        return sorted(
            (case for case in self._cases.values() if case.tenant_id == tenant_id),
            key=lambda case: (-case.opened_at_ms, case.case_id),
        )

    def trail(self, case_id: str) -> AuditTrail:
        """Return a case's trail, creating an empty one on first use."""
        return self._trails.setdefault(case_id, AuditTrail())

    def append_entry(self, entry: AuditEntry) -> None:
        """Entries are already in the trail object this repository handed out."""
        return None

    def add_note(self, note: Note) -> None:
        """Store a note."""
        self._notes.setdefault(note.case_id, []).append(note)

    def notes(self, case_id: str) -> Sequence[Note]:
        """Return a case's notes."""
        return tuple(self._notes.get(case_id, ()))

    def add_attachment(self, attachment: Attachment) -> None:
        """Store an attachment's metadata."""
        self._attachments.setdefault(attachment.case_id, []).append(attachment)

    def attachments(self, case_id: str) -> Sequence[Attachment]:
        """Return a case's attachments."""
        return tuple(self._attachments.get(case_id, ()))


@dataclass(frozen=True, slots=True)
class CaseView:
    """Everything the workbench shows about one case, in one value."""

    case: Case
    notes: tuple[Note, ...]
    attachments: tuple[Attachment, ...]
    sla: SlaReading
    audit: tuple[AuditEntry, ...]
    audit_verdict: ChainVerdict

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns and the UI renders."""
        return {
            **self.case.to_row(),
            "notes": [note.to_row() for note in self.notes],
            "attachments": [item.to_row() for item in self.attachments],
            "sla": self.sla.to_row(),
            "audit": [entry.to_row() for entry in self.audit],
            "audit_intact": self.audit_verdict.intact,
        }


class CaseService:
    """Every operation an investigator can perform, and nothing else."""

    __slots__ = ("_clock", "_policy", "_repository")

    def __init__(
        self,
        repository: Repository | None = None,
        *,
        clock: Clock | None = None,
        policy: SlaPolicy | None = None,
    ) -> None:
        """Build a service over *repository*."""
        self._repository = InMemoryRepository() if repository is None else repository
        self._clock = SystemClock() if clock is None else clock
        self._policy = default_policy() if policy is None else policy

    @property
    def repository(self) -> Repository:
        """The storage this service writes to."""
        return self._repository

    @property
    def policy(self) -> SlaPolicy:
        """The SLA policy in force."""
        return self._policy

    # ----- internals -------------------------------------------------------------------

    def _now(self) -> int:
        """The current moment, from the injected clock."""
        return self._clock.now_ms()

    def _load(self, case_id: str, actor: Actor) -> Case:
        """Return a case the actor is entitled to see.

        Raises:
            CaseNotFound: if there is no such case, or it belongs to another tenant. The same
                error either way, deliberately: telling an actor that a case exists but is not
                theirs is itself a disclosure.
        """
        case = self._repository.get(case_id)
        if case is None or (actor.tenant_id and case.tenant_id != actor.tenant_id):
            raise CaseNotFound("no such case", case_id=case_id, tenant_id=actor.tenant_id)
        return case

    def _record(
        self,
        case: Case,
        actor: Actor,
        action: AuditAction,
        detail: Mapping[str, Any] | None = None,
        *,
        at_ms: int | None = None,
    ) -> AuditEntry:
        """Append an audit entry for *case*. Called by every mutation, before the save."""
        trail = self._repository.trail(case.case_id)
        entry = trail.append(
            case_id=case.case_id,
            tenant_id=case.tenant_id,
            at_ms=self._now() if at_ms is None else at_ms,
            actor=actor,
            action=action,
            detail=detail,
        )
        self._repository.append_entry(entry)
        return entry

    def _store(self, case: Case) -> Case:
        """Save and return *case*."""
        self._repository.save(case)
        return case

    def _touch(self, case: Case, at_ms: int) -> Case:
        """Return *case* with its first-touch moment set, if this is the first touch."""
        if case.first_touch_ms is not None:
            return case
        return replace(case, first_touch_ms=at_ms)

    # ----- opening and triage ----------------------------------------------------------

    def open_case(
        self,
        actor: Actor,
        *,
        vessel_key: str,
        alerts: Iterable[CaseAlert],
        tenant_id: str | None = None,
        risk_score: float | None = None,
        risk_band: str | None = None,
        labels: Sequence[str] = (),
        at_ms: int | None = None,
    ) -> Case:
        """Open a case on a hull from one or more alerts.

        Raises:
            PermissionDenied: if the actor may not open cases.
            WorkbenchError: if there are no alerts. A case with no alert is a case about
                nothing, and it is how an inbox fills with rows nobody can action.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="opening a case")
        found = tuple(alerts)
        if not found:
            raise WorkbenchError("a case needs at least one alert", vessel_key=vessel_key)
        tenant = tenant_id or actor.tenant_id
        if not tenant:
            raise WorkbenchError("a case must belong to a tenant", vessel_key=vessel_key)
        moment = self._now() if at_ms is None else at_ms
        worst = max(alert.severity for alert in found)
        case = Case(
            case_id=case_id_for(
                tenant_id=tenant,
                vessel_key=vessel_key,
                opened_at_ms=moment,
                alert_ids=[alert.alert_id for alert in found],
            ),
            tenant_id=tenant,
            vessel_key=vessel_key,
            opened_at_ms=moment,
            opened_by=actor.actor_id,
            state=CaseState.NEW,
            priority=priority_for(band=risk_band, worst_severity=worst),
            alerts=found,
            risk_score=risk_score,
            risk_band=risk_band,
            labels=tuple(labels),
        )
        self._record(
            case,
            actor,
            AuditAction.CASE_OPENED,
            {
                "vessel_key": vessel_key,
                "alert_ids": list(case.alert_ids),
                "codes": list(case.codes),
                "priority": case.priority.label,
                "risk_band": risk_band,
                "risk_score": risk_score,
            },
            at_ms=moment,
        )
        return self._store(case)

    def add_alert(self, actor: Actor, case_id: str, alert: CaseAlert) -> Case:
        """Attach another alert to an open case, re-deriving its priority.

        Raises:
            InvalidTransition: if the case is closed.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="adding an alert")
        case = self._load(case_id, actor)
        if case.state is CaseState.CLOSED:
            raise InvalidTransition(
                "a closed case cannot take new alerts; a new alert opens a new case",
                case_id=case_id,
            )
        if alert.alert_id in case.alert_ids:
            return case
        alerts = (*case.alerts, alert)
        worst = max(item.severity for item in alerts)
        updated = replace(
            case, alerts=alerts, priority=priority_for(band=case.risk_band, worst_severity=worst)
        )
        self._record(
            updated,
            actor,
            AuditAction.ALERT_ADDED,
            {"alert_id": alert.alert_id, "code": alert.code, "priority": updated.priority.label},
        )
        return self._store(updated)

    def assign(self, actor: Actor, case_id: str, *, assignee_id: str) -> Case:
        """Assign a case and move it into review.

        The first assignment stops the first-touch clock: somebody has it. Reassignment does not
        restart that clock, because the question it answers - did anyone look - has already been
        answered.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="assigning a case")
        case = self._load(case_id, actor)
        if case.state is CaseState.CLOSED:
            raise InvalidTransition("a closed case cannot be assigned", case_id=case_id)
        moment = self._now()
        state = CaseState.IN_REVIEW if case.state is CaseState.NEW else case.state
        updated = self._touch(replace(case, assignee_id=assignee_id, state=state), moment)
        self._record(
            updated,
            actor,
            AuditAction.CASE_ASSIGNED,
            {"assignee_id": assignee_id, "state": updated.state.value},
            at_ms=moment,
        )
        return self._store(updated)

    def attach_score(self, actor: Actor, case_id: str, score: RiskScore) -> Case:
        """Record the composite score for the hull and re-derive the priority.

        The score is attached rather than computed here: the workbench renders decisions, it does
        not score. A re-score that changes the band changes the priority, and the change is
        audited with both bands, because "why did this become P1 overnight" is a question
        somebody will ask.
        """
        actor.require(
            Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, Role.ADMIN, action="attaching a score"
        )
        case = self._load(case_id, actor)
        priority = priority_for(band=score.band, worst_severity=case.worst_severity)
        updated = replace(case, risk_score=score.score, risk_band=score.band, priority=priority)
        self._record(
            updated,
            actor,
            AuditAction.SCORE_ATTACHED,
            {
                "score": round(score.score, 2),
                "band": score.band,
                "model_version": score.model_version,
                "was_band": case.risk_band,
                "was_priority": case.priority.label,
                "priority": priority.label,
            },
        )
        return self._store(updated)

    def set_priority(self, actor: Actor, case_id: str, *, priority: Priority, reason: str) -> Case:
        """Override a case's priority by hand.

        Allowed, audited, and it requires a reason: an analyst who knows something the score does
        not is the reason a human queue exists. The override does not survive a re-score, and the
        audit trail shows both.
        """
        actor.require(Role.APPROVER, Role.COMPLIANCE, action="changing a priority by hand")
        case = self._load(case_id, actor)
        explained = check_rationale(reason, what="a priority override")
        updated = replace(case, priority=priority)
        self._record(
            updated,
            actor,
            AuditAction.PRIORITY_CHANGED,
            {"from": case.priority.label, "to": priority.label, "reason": explained},
        )
        return self._store(updated)

    def view(self, actor: Actor, case_id: str) -> CaseView:
        """Return everything about a case, and record that this actor read it.

        Reads are audited because "who looked at this hull" is a question a sanctions audit asks,
        and because an observer role that leaves no trace is a hole in the same trail the product
        sells.
        """
        case = self._load(case_id, actor)
        self._record(case, actor, AuditAction.CASE_VIEWED, {"state": case.state.value})
        trail = self._repository.trail(case_id)
        return CaseView(
            case=case,
            notes=tuple(self._repository.notes(case_id)),
            attachments=tuple(self._repository.attachments(case_id)),
            sla=read_sla(case, at_ms=self._now(), policy=self._policy),
            audit=trail.entries,
            audit_verdict=trail.verify(),
        )

    # ----- notes and attachments -------------------------------------------------------

    def add_note(
        self,
        actor: Actor,
        case_id: str,
        *,
        body: str,
        supersedes: str | None = None,
        shareable: bool = False,
    ) -> Note:
        """Add a note to a case.

        Notes are append-only. Correcting one means writing another that names it; both stay, and
        the trail shows the order. An investigator's first reading being wrong is normal, and a
        record that quietly became right is worth less than one that shows its working.

        Raises:
            PermissionDenied: if the actor may not write, which an observer may not.
            CaseNotFound: if the case is not this tenant's.
            WorkbenchError: if the note supersedes a note that is not on this case.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="writing a note")
        case = self._load(case_id, actor)
        moment = self._now()
        if supersedes is not None and supersedes not in {
            note.note_id for note in self._repository.notes(case_id)
        }:
            raise WorkbenchError(
                "a correction must name a note on this case",
                case_id=case_id,
                supersedes=supersedes,
            )
        note = Note(
            note_id=f"note_{sha256_hex(f'{case_id}|{moment}|{actor.actor_id}|{body}'.encode())[:20]}",
            case_id=case_id,
            author_id=actor.actor_id,
            at_ms=moment,
            body=body,
            supersedes=supersedes,
            shareable=shareable,
        )
        self._repository.add_note(note)
        touched = self._touch(case, moment)
        self._record(
            touched,
            actor,
            AuditAction.NOTE_ADDED,
            {
                "note_id": note.note_id,
                "characters": len(note.body),
                "supersedes": supersedes,
                "shareable": shareable,
            },
            at_ms=moment,
        )
        self._store(touched)
        return note

    def add_attachment(
        self,
        actor: Actor,
        case_id: str,
        *,
        filename: str,
        content_type: str,
        content: bytes,
        storage_key: str = "",
    ) -> Attachment:
        """Attach a file, identified by the digest of what is in it.

        The digest is computed here from the bytes rather than taken from the caller, so an
        evidence pack a year later can prove the file it carries is the file that was attached.

        Raises:
            PermissionDenied: if the actor may not write.
            WorkbenchError: if the file is empty, too large or of a type not on the allow-list.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="attaching a file")
        case = self._load(case_id, actor)
        moment = self._now()
        digest = sha256_hex(content)
        attachment = Attachment(
            attachment_id=f"att_{digest[:20]}",
            case_id=case_id,
            uploaded_by=actor.actor_id,
            at_ms=moment,
            filename=filename,
            content_type=content_type,
            size_bytes=len(content),
            sha256=digest,
            storage_key=storage_key or f"{case.tenant_id}/{case_id}/{digest}",
        )
        self._repository.add_attachment(attachment)
        touched = self._touch(case, moment)
        self._record(
            touched,
            actor,
            AuditAction.ATTACHMENT_ADDED,
            {
                "attachment_id": attachment.attachment_id,
                "filename": filename,
                "content_type": content_type,
                "size_bytes": attachment.size_bytes,
                "sha256": digest,
            },
            at_ms=moment,
        )
        self._store(touched)
        return attachment

    # ----- waiting on somebody else ----------------------------------------------------

    def request_info(self, actor: Actor, case_id: str, *, reason: str) -> Case:
        """Park a case while somebody outside the team is asked for something.

        This is the only state that stops the resolution clock, so it needs a reason and it is
        audited with one. Everything about the pause stays visible: the reading carries
        ``paused_ms`` beside the elapsed time, so a breach cannot be made to disappear quietly.

        Raises:
            InvalidTransition: if the case is closed or already waiting.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="pausing a case")
        case = self._load(case_id, actor)
        if case.state is CaseState.CLOSED:
            raise InvalidTransition("a closed case is not waiting for anything", case_id=case_id)
        if case.state is CaseState.AWAITING_INFO:
            raise InvalidTransition("this case is already waiting", case_id=case_id)
        explained = check_rationale(reason, what="pausing the resolution clock")
        moment = self._now()
        updated = self._touch(
            replace(case, state=CaseState.AWAITING_INFO, paused_since_ms=moment), moment
        )
        self._record(
            updated,
            actor,
            AuditAction.INFO_REQUESTED,
            {"reason": explained, "paused_since_ms": moment},
            at_ms=moment,
        )
        return self._store(updated)

    def receive_info(self, actor: Actor, case_id: str, *, note: str = "") -> Case:
        """Restart a paused case, adding the wait to the excluded total.

        Raises:
            InvalidTransition: if the case is not waiting.
        """
        actor.require(Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, action="resuming a case")
        case = self._load(case_id, actor)
        if case.state is not CaseState.AWAITING_INFO or case.paused_since_ms is None:
            raise InvalidTransition("this case is not waiting for anything", case_id=case_id)
        moment = self._now()
        waited = max(0, moment - case.paused_since_ms)
        updated = replace(
            case,
            state=CaseState.IN_REVIEW,
            paused_ms=case.paused_ms + waited,
            paused_since_ms=None,
        )
        self._record(
            updated,
            actor,
            AuditAction.INFO_RECEIVED,
            {"waited_ms": waited, "paused_ms_total": updated.paused_ms, "note": note.strip()},
            at_ms=moment,
        )
        return self._store(updated)

    # ----- the two steps ---------------------------------------------------------------

    def propose(self, actor: Actor, case_id: str, *, outcome: Outcome, rationale: str) -> Case:
        """Propose an outcome. It is not a decision until somebody else approves it.

        Raises:
            PermissionDenied: if the actor may not propose, or may not propose this outcome.
            InvalidTransition: if the case is closed or already has a proposal waiting.
            FourEyesError: if the rationale is not a reason.
        """
        case = self._load(case_id, actor)
        check_may_propose(case, actor, outcome)
        explained = check_rationale(rationale, what="a proposed outcome")
        moment = self._now()
        proposal = Proposal(
            proposed_by=actor.actor_id, at_ms=moment, outcome=outcome, rationale=explained
        )
        updated = self._touch(
            replace(case, state=CaseState.PENDING_APPROVAL, proposal=proposal), moment
        )
        self._record(
            updated,
            actor,
            AuditAction.OUTCOME_PROPOSED,
            {"outcome": outcome.value, "rationale": explained},
            at_ms=moment,
        )
        return self._store(updated)

    def approve(self, actor: Actor, case_id: str, *, note: str = "") -> Case:
        """Approve the waiting proposal, which closes the case with a decision of record.

        Raises:
            SelfApproval: if the actor proposed it.
            PermissionDenied: if the actor may not approve, or may not approve this outcome.
            InvalidTransition: if nothing is waiting.
        """
        case = self._load(case_id, actor)
        proposal = check_may_approve(case, actor)
        moment = self._now()
        decision = Decision(
            outcome=proposal.outcome,
            proposed_by=proposal.proposed_by,
            approved_by=actor.actor_id,
            proposed_at_ms=proposal.at_ms,
            approved_at_ms=moment,
            rationale=proposal.rationale,
            approval_note=note.strip(),
        )
        updated = replace(
            case,
            state=CaseState.CLOSED,
            proposal=None,
            decision=decision,
            closed_at_ms=moment,
            paused_since_ms=None,
            paused_ms=case.paused_ms
            + (0 if case.paused_since_ms is None else max(0, moment - case.paused_since_ms)),
        )
        self._record(
            updated,
            actor,
            AuditAction.OUTCOME_APPROVED,
            {
                "outcome": decision.outcome.value,
                "proposed_by": decision.proposed_by,
                "approved_by": decision.approved_by,
                "approval_note": decision.approval_note,
            },
            at_ms=moment,
        )
        return self._store(updated)

    def reject(self, actor: Actor, case_id: str, *, reason: str) -> Case:
        """Reject the waiting proposal and send the case back for more work.

        A rejection is not an outcome: the case returns to review with no decision, and the
        rejected proposal stays in the trail with the reason it was rejected.

        Raises:
            SelfApproval: if the actor proposed it.
            PermissionDenied: if the actor may not approve.
            InvalidTransition: if nothing is waiting.
            FourEyesError: if the reason is not a reason.
        """
        case = self._load(case_id, actor)
        proposal = check_may_reject(case, actor)
        explained = check_rationale(reason, what="rejecting a proposed outcome")
        updated = replace(case, state=CaseState.IN_REVIEW, proposal=None)
        self._record(
            updated,
            actor,
            AuditAction.OUTCOME_REJECTED,
            {
                "outcome": proposal.outcome.value,
                "proposed_by": proposal.proposed_by,
                "rejected_by": actor.actor_id,
                "reason": explained,
            },
        )
        return self._store(updated)

    def withdraw(self, actor: Actor, case_id: str, *, reason: str) -> Case:
        """Withdraw one's own proposal.

        Recorded as a withdrawal rather than a rejection, so nobody reading the trail later sees
        a second pair of eyes where there was none.

        Raises:
            PermissionDenied: if the actor is not the proposer.
            InvalidTransition: if nothing is waiting.
        """
        case = self._load(case_id, actor)
        proposal = check_may_withdraw(case, actor)
        explained = check_rationale(reason, what="withdrawing a proposed outcome")
        updated = replace(case, state=CaseState.IN_REVIEW, proposal=None)
        self._record(
            updated,
            actor,
            AuditAction.OUTCOME_REJECTED,
            {
                "outcome": proposal.outcome.value,
                "proposed_by": proposal.proposed_by,
                "withdrawn_by": actor.actor_id,
                "reason": explained,
                "withdrawn": True,
            },
        )
        return self._store(updated)

    def reopen(self, actor: Actor, case_id: str, *, reason: str) -> Case:
        """Reopen a closed case, keeping the decision that was made.

        The previous decision is not erased: it stays on the trail, the reopen is counted, and
        the new work ends in a new decision. "What did we decide, and when did we change our
        minds" has to be answerable, which it is not if a reopen overwrites the first answer.

        Raises:
            PermissionDenied: if the actor may not approve.
            InvalidTransition: if the case is not closed.
            FourEyesError: if the reason is not a reason.
        """
        case = self._load(case_id, actor)
        check_may_reopen(case, actor)
        explained = check_rationale(reason, what="reopening a closed case")
        moment = self._now()
        updated = replace(
            case,
            state=CaseState.IN_REVIEW,
            decision=case.decision,
            closed_at_ms=None,
            reopened_count=case.reopened_count + 1,
        )
        self._record(
            updated,
            actor,
            AuditAction.CASE_REOPENED,
            {
                "reason": explained,
                "previous_outcome": None if case.decision is None else case.decision.outcome.value,
                "reopened_count": updated.reopened_count,
                "was_closed_at_ms": case.closed_at_ms,
            },
            at_ms=moment,
        )
        return self._store(updated)

    # ----- reading -----------------------------------------------------------------------

    def sla(self, case_id: str, actor: Actor, *, at_ms: int | None = None) -> SlaReading:
        """Return both SLA clocks for a case."""
        case = self._load(case_id, actor)
        return read_sla(case, at_ms=self._now() if at_ms is None else at_ms, policy=self._policy)

    def audit(self, case_id: str, actor: Actor) -> AuditTrail:
        """Return a case's audit trail.

        Readable by an observer, which is the point of the role: an auditor or a regulator can be
        given the trail without being given the ability to change the case.
        """
        self._load(case_id, actor)
        return self._repository.trail(case_id)

    def verify_audit(self, case_id: str, actor: Actor) -> ChainVerdict:
        """Check a case's audit trail end to end."""
        return self.audit(case_id, actor).verify()

    def cases(self, actor: Actor) -> tuple[Case, ...]:
        """Return every case this actor's tenant has."""
        if not actor.tenant_id:
            raise PermissionDenied(
                "an actor with no tenant cannot list cases", actor_id=actor.actor_id
            )
        return tuple(self._repository.cases(actor.tenant_id))
