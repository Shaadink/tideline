"""What a case is, who may touch it, and what may be said about it (feature M7).

The workbench is where a detection stops being a number and becomes a decision a named person
made. Everything in this module exists to make that decision defensible a year later, to a
regulator who was not in the room, so three properties run through all of it.

**Nothing is edited.** A note is never rewritten and an attachment is never replaced: a
correction is a new note that names the one it supersedes, and both stay. An investigator's first
reading being wrong is normal and interesting; a record that quietly became right is neither.

**Every state change names an actor and a reason.** There is no system-initiated close, no
default disposition and no field that changes without someone's id beside it.

**Roles are capabilities, not job titles.** An actor holds a set of roles and each guard asks
whether a required capability is present, so a one-person deployment and a four-team one use the
same code and neither can be configured into letting one person decide alone (see
``four_eyes.py``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import MS_PER_HOUR, iso
from tideline.detect.base import Severity

#: The largest attachment the workbench will accept, in bytes. An investigator attaches a
#: screenshot, a port statement or a PDF of a bill of lading; anything far larger is a data feed
#: wearing an attachment's clothes and belongs in the lake.
MAX_ATTACHMENT_BYTES: Final[int] = 25 * 1024 * 1024

#: Attachment types an investigator genuinely needs. Deliberately a short allow-list: the
#: workbench serves these back to a browser, and an allow-list is the only honest way to keep an
#: uploaded file from being served as something that executes.
ALLOWED_ATTACHMENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
        "text/csv",
        "text/plain",
        "application/json",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
)

#: How long a note may be. Long enough for an investigator's full reasoning, short enough that a
#: field is not used as a file store.
MAX_NOTE_CHARS: Final[int] = 20_000


class WorkbenchError(TidelineError):
    """A workbench operation was refused."""

    code = "workbench_error"


class PermissionDenied(WorkbenchError):
    """An actor asked to do something their roles do not allow."""

    code = "permission_denied"


class InvalidTransition(WorkbenchError):
    """A case cannot move from the state it is in to the one asked for."""

    code = "invalid_transition"


class Role(StrEnum):
    """A capability an actor holds.

    Named for what the holder may decide rather than for a seniority ladder, because the guards
    read better and because a small customer's one analyst and a bank's three teams map onto the
    same words.
    """

    #: Open, triage, investigate, write notes, propose a disposition.
    ANALYST = "ANALYST"
    #: Everything an analyst may do, plus approve or reject another actor's proposal.
    APPROVER = "APPROVER"
    #: Approve, and release a case to a regulator share. Usually a compliance officer.
    COMPLIANCE = "COMPLIANCE"
    #: Read a case and its audit trail; write nothing. Used for regulator shares and for audit.
    OBSERVER = "OBSERVER"
    #: Configure the tenant. Deliberately *not* a disposition capability: administering a system
    #: is not the same as deciding a case about a ship, and conflating them is how one account
    #: ends up able to decide alone.
    ADMIN = "ADMIN"


class CaseState(StrEnum):
    """Where a case is in its life.

    Small on purpose. Every extra state is a place a case can be parked and forgotten, and the
    SLA clock has to have an opinion about each one.
    """

    #: Created from one or more alerts, nobody has picked it up.
    NEW = "NEW"
    #: Assigned and being worked.
    IN_REVIEW = "IN_REVIEW"
    #: Blocked on somebody outside the team: a customer, a port, a registry. The resolve clock
    #: pauses here, and only here.
    AWAITING_INFO = "AWAITING_INFO"
    #: An outcome has been proposed and is waiting for a second pair of eyes.
    PENDING_APPROVAL = "PENDING_APPROVAL"
    #: Decided, with an outcome, an approver and a reason. Reopening makes a new chapter of the
    #: same case rather than erasing this one.
    CLOSED = "CLOSED"

    @property
    def is_open(self) -> bool:
        """True while the case still needs a person."""
        return self is not CaseState.CLOSED


class Outcome(StrEnum):
    """What an investigator concluded.

    Named ``Outcome`` rather than ``Disposition`` so it can never be confused with the ingest
    disposition algebra (``ACCEPTED``, ``DUPLICATE``, ...), which is about a delivery of data and
    not about a ship.
    """

    #: The behaviour is what the detector said it was.
    TRUE_POSITIVE = "TRUE_POSITIVE"
    #: The detector was right about the data and the data was wrong, or the behaviour has an
    #: innocent explanation that was verified.
    FALSE_POSITIVE = "FALSE_POSITIVE"
    #: Genuinely undecidable on the evidence available. A first-class answer, not a failure: the
    #: alternative is an investigator forced to pick a side, and a record that reads as certainty.
    INCONCLUSIVE = "INCONCLUSIVE"
    #: True, and reported onward to an authority or to the customer's own filing process.
    ESCALATED = "ESCALATED"
    #: True but out of scope for this tenant's policy - a hull they do not finance, a route they
    #: do not insure.
    OUT_OF_SCOPE = "OUT_OF_SCOPE"

    @property
    def is_adverse(self) -> bool:
        """True when the conclusion goes against the vessel."""
        return self in (Outcome.TRUE_POSITIVE, Outcome.ESCALATED)


class Priority(IntEnum):
    """How fast a case has to be answered. Ordered so P1 sorts first."""

    P1 = 1
    P2 = 2
    P3 = 3
    P4 = 4

    @property
    def label(self) -> str:
        """The name a UI shows."""
        return self.name


#: Where a priority comes from: the risk band of the hull and the worst severity in the alerts.
#: Written as data so a tenant can be given a different table without a code change, and so the
#: mapping is visible in one place when somebody asks why a case was P1.
PRIORITY_BY_BAND: Final[Mapping[str, Priority]] = {
    "severe": Priority.P1,
    "high": Priority.P1,
    "elevated": Priority.P2,
    "low": Priority.P3,
    "minimal": Priority.P4,
}


def priority_for(*, band: str | None, worst_severity: Severity | None) -> Priority:
    """Return the priority for a case, from the hull's risk band and its worst alert.

    A sanctions-grade band decides it. Where there is no score yet - a case opened the minute an
    alert landed - severity decides, because an unscored case must not wait in P4 for a scoring
    run to notice it.
    """
    if band is not None and band.casefold() in PRIORITY_BY_BAND:
        return PRIORITY_BY_BAND[band.casefold()]
    if worst_severity is None:
        return Priority.P3
    if worst_severity >= Severity.HIGH:
        return Priority.P1
    if worst_severity >= Severity.MEDIUM:
        return Priority.P2
    return Priority.P3


@dataclass(frozen=True, slots=True)
class Actor:
    """Who is acting, and what they are allowed to decide."""

    actor_id: str
    display_name: str
    roles: frozenset[Role] = field(default_factory=frozenset)
    tenant_id: str = ""

    def __post_init__(self) -> None:
        """Check the actor is identifiable.

        Raises:
            WorkbenchError: if the actor has no id, which would make the audit trail anonymous.
        """
        if not self.actor_id.strip():
            raise WorkbenchError("an actor must have an id; an anonymous audit trail is not one")

    def has(self, *roles: Role) -> bool:
        """True when the actor holds any of *roles*."""
        return any(role in self.roles for role in roles)

    def require(self, *roles: Role, action: str) -> None:
        """Check the actor may perform *action*.

        Raises:
            PermissionDenied: if none of *roles* is held.
        """
        if not self.has(*roles):
            raise PermissionDenied(
                f"{action} needs one of {', '.join(sorted(role.value for role in roles))}",
                actor_id=self.actor_id,
                held=sorted(role.value for role in self.roles),
            )

    @property
    def may_approve(self) -> bool:
        """True when this actor can be the second pair of eyes."""
        return self.has(Role.APPROVER, Role.COMPLIANCE)

    def to_row(self) -> dict[str, Any]:
        """Return the row form written into the audit trail."""
        return {
            "actor_id": self.actor_id,
            "display_name": self.display_name,
            "roles": sorted(role.value for role in self.roles),
            "tenant_id": self.tenant_id,
        }


@dataclass(frozen=True, slots=True)
class Note:
    """One thing an investigator wrote. Never edited, never deleted."""

    note_id: str
    case_id: str
    author_id: str
    at_ms: int
    body: str
    #: The note this one corrects. A correction does not remove what it corrects.
    supersedes: str | None = None
    #: True when the note may be shown to a regulator share. Default false: an internal working
    #: note is not a published finding, and the safe default for a field that leaves the tenant
    #: is "no".
    shareable: bool = False

    def __post_init__(self) -> None:
        """Check the note says something.

        Raises:
            WorkbenchError: if the body is empty or longer than ``MAX_NOTE_CHARS``.
        """
        if not self.body.strip():
            raise WorkbenchError("an empty note is not a note", case_id=self.case_id)
        if len(self.body) > MAX_NOTE_CHARS:
            raise WorkbenchError(
                "note is too long for a note field",
                characters=len(self.body),
                limit=MAX_NOTE_CHARS,
            )

    @property
    def is_correction(self) -> bool:
        """True when this note corrects an earlier one."""
        return self.supersedes is not None

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "note_id": self.note_id,
            "case_id": self.case_id,
            "author_id": self.author_id,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "body": self.body,
            "supersedes": self.supersedes,
            "is_correction": self.is_correction,
            "shareable": self.shareable,
        }


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file an investigator attached, identified by what is in it.

    The bytes live in object storage; what the case holds is the digest, so a pack produced a
    year later can prove the file it contains is the file that was attached.
    """

    attachment_id: str
    case_id: str
    uploaded_by: str
    at_ms: int
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    storage_key: str = ""

    def __post_init__(self) -> None:
        """Check the attachment is one.

        Raises:
            WorkbenchError: if it is empty, too large, of a type not on the allow-list, or its
                digest is not a digest.
        """
        if self.size_bytes <= 0:
            raise WorkbenchError("an empty file is not evidence", filename=self.filename)
        if self.size_bytes > MAX_ATTACHMENT_BYTES:
            raise WorkbenchError(
                "attachment is larger than the workbench accepts",
                filename=self.filename,
                size_bytes=self.size_bytes,
                limit=MAX_ATTACHMENT_BYTES,
            )
        if self.content_type not in ALLOWED_ATTACHMENT_TYPES:
            raise WorkbenchError(
                "attachment type is not on the allow-list",
                filename=self.filename,
                content_type=self.content_type,
            )
        if len(self.sha256) != 64 or not all(c in "0123456789abcdef" for c in self.sha256):
            raise WorkbenchError("attachment digest is not a sha256", filename=self.filename)

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "attachment_id": self.attachment_id,
            "case_id": self.case_id,
            "uploaded_by": self.uploaded_by,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "filename": self.filename,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class Proposal:
    """An outcome one actor proposed, waiting for another to approve it."""

    proposed_by: str
    at_ms: int
    outcome: Outcome
    rationale: str

    def __post_init__(self) -> None:
        """Check the proposal gives a reason.

        Raises:
            WorkbenchError: if the rationale is empty. An outcome without a reason is the one
                thing a reviewer cannot review.
        """
        if not self.rationale.strip():
            raise WorkbenchError(
                "a proposed outcome must say why",
                outcome=self.outcome.value,
                proposed_by=self.proposed_by,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "proposed_by": self.proposed_by,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "outcome": self.outcome.value,
            "rationale": self.rationale,
        }


@dataclass(frozen=True, slots=True)
class Decision:
    """The decision of record: who proposed, who approved, and when."""

    outcome: Outcome
    proposed_by: str
    approved_by: str
    proposed_at_ms: int
    approved_at_ms: int
    rationale: str
    approval_note: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which is what an evidence pack carries."""
        return {
            "outcome": self.outcome.value,
            "adverse": self.outcome.is_adverse,
            "proposed_by": self.proposed_by,
            "approved_by": self.approved_by,
            "proposed_at_ms": self.proposed_at_ms,
            "proposed_at": iso(self.proposed_at_ms),
            "approved_at_ms": self.approved_at_ms,
            "approved_at": iso(self.approved_at_ms),
            "rationale": self.rationale,
            "approval_note": self.approval_note,
        }


def case_id_for(
    *, tenant_id: str, vessel_key: str, opened_at_ms: int, alert_ids: Sequence[str]
) -> str:
    """Return a deterministic case id.

    Derived rather than random so that replaying the same chaos scenario produces the same case
    ids and a diff of two runs is readable. The alert ids are sorted: the same alerts in a
    different order are the same case.
    """
    material = "|".join(
        [tenant_id, vessel_key, str(opened_at_ms), ",".join(sorted(alert_ids))]
    ).encode()
    return f"case_{sha256_hex(material)[:24]}"


@dataclass(frozen=True, slots=True)
class CaseAlert:
    """An alert as the workbench holds it: the identity, and enough to triage without a join."""

    alert_id: str
    code: str
    vessel_key: str
    severity: Severity
    window_start_ms: int
    window_end_ms: int | None = None
    alert_version: int = 1
    summary: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "alert_id": self.alert_id,
            "code": self.code,
            "vessel_key": self.vessel_key,
            "severity": self.severity.name,
            "window_start_ms": self.window_start_ms,
            "window_start": iso(self.window_start_ms),
            "window_end_ms": self.window_end_ms,
            "alert_version": self.alert_version,
            "summary": self.summary,
        }


@dataclass(frozen=True, slots=True)
class Case:
    """A case as it stands now.

    Immutable: every operation in ``cases.py`` returns a new ``Case``, which is what makes a
    history of states reconstructible rather than overwritten.
    """

    case_id: str
    tenant_id: str
    vessel_key: str
    opened_at_ms: int
    opened_by: str
    state: CaseState = CaseState.NEW
    priority: Priority = Priority.P3
    alerts: tuple[CaseAlert, ...] = ()
    assignee_id: str | None = None
    first_touch_ms: int | None = None
    risk_score: float | None = None
    risk_band: str | None = None
    proposal: Proposal | None = None
    decision: Decision | None = None
    #: Total time spent in AWAITING_INFO, which the resolve clock does not count.
    paused_ms: int = 0
    #: When the current pause began, while the case is AWAITING_INFO.
    paused_since_ms: int | None = None
    reopened_count: int = 0
    closed_at_ms: int | None = None
    labels: tuple[str, ...] = ()

    @property
    def is_open(self) -> bool:
        """True while the case still needs a person."""
        return self.state.is_open

    @property
    def worst_severity(self) -> Severity | None:
        """The highest severity among the case's alerts."""
        return max((alert.severity for alert in self.alerts), default=None)

    @property
    def alert_ids(self) -> tuple[str, ...]:
        """The alert ids this case covers, sorted."""
        return tuple(sorted(alert.alert_id for alert in self.alerts))

    @property
    def codes(self) -> tuple[str, ...]:
        """The distinct detection codes in the case, sorted."""
        return tuple(sorted({alert.code for alert in self.alerts}))

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API and the control tower read."""
        return {
            "case_id": self.case_id,
            "tenant_id": self.tenant_id,
            "vessel_key": self.vessel_key,
            "state": self.state.value,
            "priority": self.priority.label,
            "opened_at_ms": self.opened_at_ms,
            "opened_at": iso(self.opened_at_ms),
            "opened_by": self.opened_by,
            "assignee_id": self.assignee_id,
            "first_touch_ms": self.first_touch_ms,
            "risk_score": self.risk_score,
            "risk_band": self.risk_band,
            "codes": list(self.codes),
            "alert_ids": list(self.alert_ids),
            "alerts": [alert.to_row() for alert in self.alerts],
            "proposal": None if self.proposal is None else self.proposal.to_row(),
            "decision": None if self.decision is None else self.decision.to_row(),
            "paused_ms": self.paused_ms,
            "reopened_count": self.reopened_count,
            "closed_at_ms": self.closed_at_ms,
            "labels": list(self.labels),
        }


def hours(value: float) -> int:
    """Return *value* hours in milliseconds. Keeps the SLA table readable."""
    return int(value * MS_PER_HOUR)
