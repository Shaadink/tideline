"""Two pairs of eyes, and why one actor can never be both (feature M7).

A disposition on a sanctions case is a decision with legal weight: it says a bank may proceed, or
that a hull is reported onward. The control that makes such a decision defensible is the oldest
one there is - one person proposes, a different person approves - and the control is worth exactly
as much as the code that refuses to let the same person do both.

So the rules here are stated as guards that raise, not as booleans a caller may ignore, and each
one is written to resist the plausible way round it:

* the approver's id must differ from the proposer's, **whatever roles they hold** - an actor with
  both capabilities is still one person;
* the approver needs an approval capability, which ``ADMIN`` deliberately is not: administering a
  tenant is not deciding a case about a ship, and a deployment with one administrator must not be
  a deployment where one account can decide alone;
* a proposal must carry a rationale, because a reviewer who is handed an outcome with no reason
  cannot review anything, and an audit trail of bare outcomes proves only that buttons were
  pressed;
* a rejection also needs a reason, and sends the case back to review rather than closing it. A
  rejection is not an outcome.

:func:`single_approver_warning` exists for the honest edge case: a tenant with exactly one person
who may approve. The code does not quietly permit self-approval there; it says the tenant cannot
operate four-eyes and leaves the choice to them (see LIMITATIONS.md).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from tideline.workbench.models import (
    Actor,
    Case,
    CaseState,
    InvalidTransition,
    Outcome,
    PermissionDenied,
    Proposal,
    Role,
    WorkbenchError,
)

#: Roles that may propose an outcome.
PROPOSER_ROLES: Final[tuple[Role, ...]] = (Role.ANALYST, Role.APPROVER, Role.COMPLIANCE)

#: Roles that may approve one. ADMIN is absent on purpose.
APPROVER_ROLES: Final[tuple[Role, ...]] = (Role.APPROVER, Role.COMPLIANCE)

#: Outcomes that may only be approved by a compliance capability. Escalation is a report to an
#: authority or to a customer's filing process: a senior analyst can conclude it, and somebody
#: accountable for the filing has to agree.
COMPLIANCE_ONLY_OUTCOMES: Final[frozenset[Outcome]] = frozenset({Outcome.ESCALATED})

#: States a case may be in when an outcome is proposed.
PROPOSABLE_FROM: Final[frozenset[CaseState]] = frozenset(
    {CaseState.NEW, CaseState.IN_REVIEW, CaseState.AWAITING_INFO}
)

#: The shortest rationale that could be a rationale. Short enough not to be a style guide, long
#: enough that "ok" and "." do not pass as reasoning.
MIN_RATIONALE_CHARS: Final[int] = 12


class FourEyesError(WorkbenchError):
    """A two-step approval rule was broken."""

    code = "four_eyes_error"


class SelfApproval(FourEyesError):
    """The proposer tried to approve their own proposal."""

    code = "self_approval"


def check_rationale(text: str, *, what: str) -> str:
    """Return *text* stripped, having checked it is a reason.

    Raises:
        FourEyesError: if it is empty or too short to be reasoning.
    """
    cleaned = text.strip()
    if len(cleaned) < MIN_RATIONALE_CHARS:
        raise FourEyesError(
            f"{what} must give a reason a reviewer can review",
            characters=len(cleaned),
            minimum=MIN_RATIONALE_CHARS,
        )
    return cleaned


def check_may_propose(case: Case, actor: Actor, outcome: Outcome) -> None:
    """Check *actor* may propose *outcome* on *case*.

    Raises:
        PermissionDenied: if the actor holds no proposing capability.
        InvalidTransition: if the case is closed, or already has a proposal waiting.
    """
    actor.require(*PROPOSER_ROLES, action="proposing an outcome")
    if case.state is CaseState.CLOSED:
        raise InvalidTransition(
            "a closed case cannot be given a new outcome; reopen it first",
            case_id=case.case_id,
            state=case.state.value,
        )
    if case.state is CaseState.PENDING_APPROVAL:
        raise InvalidTransition(
            "this case already has an outcome waiting for a second pair of eyes",
            case_id=case.case_id,
            proposed_by=None if case.proposal is None else case.proposal.proposed_by,
        )
    if case.state not in PROPOSABLE_FROM:
        raise InvalidTransition(
            "an outcome cannot be proposed from this state",
            case_id=case.case_id,
            state=case.state.value,
        )
    if outcome is Outcome.ESCALATED and not actor.has(Role.APPROVER, Role.COMPLIANCE):
        raise PermissionDenied(
            "escalation to an authority needs a senior or compliance capability to propose",
            actor_id=actor.actor_id,
            outcome=outcome.value,
        )


def check_may_approve(case: Case, actor: Actor) -> Proposal:
    """Check *actor* may approve the proposal on *case*, and return that proposal.

    Raises:
        InvalidTransition: if there is nothing waiting for approval.
        PermissionDenied: if the actor holds no approval capability, or the outcome needs a
            compliance capability the actor does not have.
        SelfApproval: if the actor is the proposer.
    """
    if case.state is not CaseState.PENDING_APPROVAL or case.proposal is None:
        raise InvalidTransition(
            "there is no proposed outcome to approve",
            case_id=case.case_id,
            state=case.state.value,
        )
    actor.require(*APPROVER_ROLES, action="approving an outcome")
    if actor.actor_id == case.proposal.proposed_by:
        raise SelfApproval(
            "the actor who proposed an outcome cannot approve it",
            case_id=case.case_id,
            actor_id=actor.actor_id,
        )
    if case.proposal.outcome in COMPLIANCE_ONLY_OUTCOMES and not actor.has(Role.COMPLIANCE):
        raise PermissionDenied(
            "this outcome needs a compliance capability to approve",
            case_id=case.case_id,
            actor_id=actor.actor_id,
            outcome=case.proposal.outcome.value,
        )
    return case.proposal


def check_may_reject(case: Case, actor: Actor) -> Proposal:
    """Check *actor* may reject the proposal on *case*, and return that proposal.

    The same separation applies: a proposer withdrawing their own proposal is a different
    operation from a reviewer rejecting it, and conflating the two would let one actor produce an
    audit trail that looks like a review.

    Raises:
        InvalidTransition: if there is nothing waiting.
        PermissionDenied: if the actor holds no approval capability.
        SelfApproval: if the actor is the proposer.
    """
    if case.state is not CaseState.PENDING_APPROVAL or case.proposal is None:
        raise InvalidTransition(
            "there is no proposed outcome to reject",
            case_id=case.case_id,
            state=case.state.value,
        )
    actor.require(*APPROVER_ROLES, action="rejecting an outcome")
    if actor.actor_id == case.proposal.proposed_by:
        raise SelfApproval(
            "the actor who proposed an outcome cannot reject it either; withdraw it instead",
            case_id=case.case_id,
            actor_id=actor.actor_id,
        )
    return case.proposal


def check_may_reopen(case: Case, actor: Actor) -> None:
    """Check *actor* may reopen a closed case.

    Reopening needs an approval capability, because a closed case is a decision of record and
    reopening it reverses one. It does not need to be a different actor from the approver: new
    evidence arriving is not a conflict of interest, and requiring a third person would mean a
    small tenant could never correct a decision at all.

    Raises:
        InvalidTransition: if the case is not closed.
        PermissionDenied: if the actor holds no approval capability.
    """
    if case.state is not CaseState.CLOSED:
        raise InvalidTransition(
            "only a closed case can be reopened",
            case_id=case.case_id,
            state=case.state.value,
        )
    actor.require(*APPROVER_ROLES, action="reopening a closed case")


def check_may_withdraw(case: Case, actor: Actor) -> Proposal:
    """Check *actor* may withdraw the proposal on *case*, and return it.

    The mirror of rejection: only the proposer may withdraw, and the audit trail records it as a
    withdrawal rather than as a review, so nobody reading the trail later sees a second pair of
    eyes where there was none.

    Raises:
        InvalidTransition: if there is nothing waiting.
        PermissionDenied: if the actor is not the proposer.
    """
    if case.state is not CaseState.PENDING_APPROVAL or case.proposal is None:
        raise InvalidTransition(
            "there is no proposed outcome to withdraw",
            case_id=case.case_id,
            state=case.state.value,
        )
    if actor.actor_id != case.proposal.proposed_by:
        raise PermissionDenied(
            "only the actor who proposed an outcome may withdraw it; a reviewer rejects it",
            case_id=case.case_id,
            actor_id=actor.actor_id,
            proposed_by=case.proposal.proposed_by,
        )
    return case.proposal


@dataclass(frozen=True, slots=True)
class ApprovalCapacity:
    """Whether a set of actors can actually operate four-eyes."""

    actors: int
    proposers: int
    approvers: int

    @property
    def can_separate(self) -> bool:
        """True when some proposal could be approved by somebody who did not make it."""
        return self.approvers >= 1 and self.actors >= 2

    @property
    def is_single_approver(self) -> bool:
        """True when exactly one actor can approve anything."""
        return self.approvers == 1

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which the control tower shows as a tenant health signal."""
        return {
            "actors": self.actors,
            "proposers": self.proposers,
            "approvers": self.approvers,
            "can_separate": self.can_separate,
            "single_approver": self.is_single_approver,
        }


def approval_capacity(actors: Sequence[Actor]) -> ApprovalCapacity:
    """Return what a tenant's roster can support."""
    return ApprovalCapacity(
        actors=len({actor.actor_id for actor in actors}),
        proposers=len({actor.actor_id for actor in actors if actor.has(*PROPOSER_ROLES)}),
        approvers=len({actor.actor_id for actor in actors if actor.has(*APPROVER_ROLES)}),
    )


def single_approver_warning(actors: Sequence[Actor]) -> str | None:
    """Return a warning when a tenant's roster cannot separate the two steps, else None.

    Deliberately a warning surfaced to the tenant rather than a relaxation of the rule. A
    one-analyst deployment is a real customer, and the honest answer is "your cases will sit in
    PENDING_APPROVAL until a second person exists", not a quiet exception that produces an audit
    trail claiming a review that never happened.
    """
    capacity = approval_capacity(actors)
    if capacity.approvers == 0:
        return (
            "no actor in this tenant may approve an outcome, so no case can be closed; "
            "grant APPROVER or COMPLIANCE to a second person"
        )
    if not capacity.can_separate:
        return (
            "this tenant has one actor, so an outcome can be proposed but never approved by "
            "anybody else; four-eyes cannot be operated with one person"
        )
    return None
