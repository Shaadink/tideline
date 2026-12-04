"""Module 14: one person proposes, a different person approves (feature M7).

The two-step control is the reason a disposition in this product is worth anything to a bank, and
it is worth exactly as much as the code that refuses to let one person do both steps. So these
tests are written as attempts to get round it rather than as a description of the happy path:
the same actor holding both capabilities, an administrator with every role, a proposer rejecting
their own proposal to clear it quietly, a rationale of "ok", an escalation approved by somebody
with no compliance capability.

The one-approver tenant is tested too, and the expected behaviour is that the product refuses and
says so rather than quietly allowing self-approval. A trail that records a review which never
happened is worse than a case that sits waiting.
"""

from __future__ import annotations

import pytest

from tideline.common.timeutil import FixedClock, from_epoch_ms
from tideline.detect.base import Severity
from tideline.workbench.cases import CaseService
from tideline.workbench.four_eyes import (
    APPROVER_ROLES,
    MIN_RATIONALE_CHARS,
    FourEyesError,
    SelfApproval,
    approval_capacity,
    check_rationale,
    single_approver_warning,
)
from tideline.workbench.models import (
    Actor,
    CaseAlert,
    CaseState,
    InvalidTransition,
    Outcome,
    PermissionDenied,
    Role,
)

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
HULL = "imo:9074729"
WHY = "AIS gap corroborated by a port call that never happened"


def analyst(name: str = "ana") -> Actor:
    """An actor who may propose but not approve."""
    return Actor(
        actor_id=name, display_name=name.title(), roles=frozenset({Role.ANALYST}), tenant_id=TENANT
    )


def approver(name: str = "sven") -> Actor:
    """An actor who may approve."""
    return Actor(
        actor_id=name,
        display_name=name.title(),
        roles=frozenset({Role.ANALYST, Role.APPROVER}),
        tenant_id=TENANT,
    )


def compliance(name: str = "mira") -> Actor:
    """An actor with the compliance capability."""
    return Actor(
        actor_id=name,
        display_name=name.title(),
        roles=frozenset({Role.ANALYST, Role.COMPLIANCE}),
        tenant_id=TENANT,
    )


def observer(name: str = "regulator") -> Actor:
    """An actor who may read and nothing else."""
    return Actor(
        actor_id=name,
        display_name=name.title(),
        roles=frozenset({Role.OBSERVER}),
        tenant_id=TENANT,
    )


def administrator(name: str = "root") -> Actor:
    """An actor who administers the tenant. Deliberately not a decision-maker."""
    return Actor(
        actor_id=name, display_name=name.title(), roles=frozenset({Role.ADMIN}), tenant_id=TENANT
    )


def alert(alert_id: str = "a1", severity: Severity = Severity.HIGH) -> CaseAlert:
    """One alert in the case's shape."""
    return CaseAlert(
        alert_id=alert_id,
        code="DARK_GAP",
        vessel_key=HULL,
        severity=severity,
        window_start_ms=NOW_MS - 7_200_000,
        window_end_ms=NOW_MS,
        summary="11 hours with no positions in a risk corridor",
    )


def service() -> CaseService:
    """A service on a fixed clock."""
    return CaseService(clock=FixedClock(from_epoch_ms(NOW_MS)))


def opened(active: CaseService, actor: Actor | None = None) -> str:
    """Open a case and return its id."""
    case = active.open_case(actor or analyst(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
    return case.case_id


class TestTheSamePersonCannotDoBoth:
    """The control itself, attacked the ways it would be attacked."""

    def test_the_proposer_cannot_approve_their_own_proposal(self) -> None:
        active = service()
        case_id = opened(active)
        actor = approver("sven")
        active.propose(actor, case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        with pytest.raises(SelfApproval, match="cannot approve it"):
            active.approve(actor, case_id)

    def test_holding_both_capabilities_does_not_make_two_people(self) -> None:
        # The plausible way round: one account with ANALYST and APPROVER. It is still one person.
        active = service()
        case_id = opened(active)
        both = Actor(
            actor_id="solo",
            display_name="Solo",
            roles=frozenset({Role.ANALYST, Role.APPROVER, Role.COMPLIANCE}),
            tenant_id=TENANT,
        )
        active.propose(both, case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)
        with pytest.raises(SelfApproval):
            active.approve(both, case_id)

    def test_the_proposer_cannot_reject_their_own_proposal_either(self) -> None:
        # Rejecting one's own proposal would clear PENDING_APPROVAL without a second pair of eyes
        # and leave a trail that reads like a review.
        active = service()
        case_id = opened(active)
        actor = approver()
        active.propose(actor, case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        with pytest.raises(SelfApproval, match="withdraw it instead"):
            active.reject(actor, case_id, reason="changed my mind about this one")

    def test_the_proposer_may_withdraw_and_it_is_recorded_as_a_withdrawal(self) -> None:
        active = service()
        case_id = opened(active)
        actor = analyst()
        active.propose(actor, case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        case = active.withdraw(actor, case_id, reason="found the port call after all")
        assert case.state is CaseState.IN_REVIEW
        assert case.proposal is None
        trail = active.audit(case_id, actor)
        detail = trail.entries[-1].detail
        assert detail["withdrawn"] is True
        assert detail["withdrawn_by"] == actor.actor_id
        assert "rejected_by" not in detail

    def test_a_different_person_can_approve(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst(), case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)
        case = active.approve(approver(), case_id, note="agreed, the gap is unexplained")
        assert case.state is CaseState.CLOSED
        assert case.decision is not None
        assert case.decision.proposed_by == "ana"
        assert case.decision.approved_by == "sven"
        assert case.decision.proposed_by != case.decision.approved_by


class TestCapabilities:
    """Who may do what, and which role deliberately may not."""

    def test_an_observer_can_read_but_not_propose(self) -> None:
        active = service()
        case_id = opened(active)
        with pytest.raises(PermissionDenied, match="proposing an outcome"):
            active.propose(observer(), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        assert active.audit(case_id, observer()).entries  # reading is allowed

    def test_an_administrator_cannot_decide_a_case(self) -> None:
        # Administering a tenant is not deciding whether a ship evaded sanctions. Conflating the
        # two is how a deployment ends up with one account that can do everything.
        active = service()
        case_id = opened(active)
        with pytest.raises(PermissionDenied):
            active.propose(administrator(), case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)
        active.propose(analyst(), case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)
        with pytest.raises(PermissionDenied, match="approving an outcome"):
            active.approve(administrator(), case_id)

    def test_an_analyst_cannot_approve(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst("ana"), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        with pytest.raises(PermissionDenied, match="approving an outcome"):
            active.approve(analyst("bo"), case_id)

    def test_approval_roles_do_not_include_admin(self) -> None:
        assert Role.ADMIN not in APPROVER_ROLES
        assert set(APPROVER_ROLES) == {Role.APPROVER, Role.COMPLIANCE}

    def test_escalation_needs_compliance_to_approve(self) -> None:
        # Escalation is a report to an authority. A senior analyst may conclude it; somebody
        # accountable for the filing has to agree.
        active = service()
        case_id = opened(active)
        active.propose(approver("sven"), case_id, outcome=Outcome.ESCALATED, rationale=WHY)
        with pytest.raises(PermissionDenied, match="compliance capability"):
            active.approve(approver("lars"), case_id)
        case = active.approve(compliance(), case_id)
        assert case.decision is not None
        assert case.decision.outcome is Outcome.ESCALATED

    def test_escalation_cannot_even_be_proposed_by_a_junior_analyst(self) -> None:
        active = service()
        case_id = opened(active)
        with pytest.raises(PermissionDenied, match="escalation"):
            active.propose(analyst(), case_id, outcome=Outcome.ESCALATED, rationale=WHY)


class TestAReasonIsRequired:
    """An outcome with no reason is the one thing a reviewer cannot review."""

    def test_an_empty_rationale_is_refused(self) -> None:
        active = service()
        case_id = opened(active)
        with pytest.raises(FourEyesError, match="reason"):
            active.propose(analyst(), case_id, outcome=Outcome.FALSE_POSITIVE, rationale="   ")

    def test_a_token_rationale_is_refused(self) -> None:
        with pytest.raises(FourEyesError):
            check_rationale("ok", what="a proposed outcome")
        with pytest.raises(FourEyesError):
            check_rationale(".", what="a proposed outcome")

    def test_the_minimum_is_a_sentence_not_a_style_guide(self) -> None:
        assert MIN_RATIONALE_CHARS == 12
        assert check_rationale("  gap verified  ", what="x") == "gap verified"

    def test_a_rejection_also_needs_a_reason(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst(), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        with pytest.raises(FourEyesError):
            active.reject(approver(), case_id, reason="no")

    def test_the_rationale_travels_into_the_decision(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst(), case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)
        case = active.approve(approver(), case_id, note="concur")
        assert case.decision is not None
        assert case.decision.rationale == WHY
        assert case.decision.approval_note == "concur"


class TestStateGuards:
    """A proposal is only possible where it means something."""

    def test_a_second_proposal_cannot_overtake_the_first(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst("ana"), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        with pytest.raises(InvalidTransition, match="already has an outcome"):
            active.propose(analyst("bo"), case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)

    def test_a_closed_case_cannot_be_given_a_new_outcome(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst(), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        active.approve(approver(), case_id)
        with pytest.raises(InvalidTransition, match="reopen it first"):
            active.propose(analyst(), case_id, outcome=Outcome.TRUE_POSITIVE, rationale=WHY)

    def test_approving_nothing_is_refused(self) -> None:
        active = service()
        case_id = opened(active)
        with pytest.raises(InvalidTransition, match="no proposed outcome"):
            active.approve(approver(), case_id)

    def test_a_rejection_returns_the_case_to_review_without_a_decision(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst(), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        case = active.reject(approver(), case_id, reason="the port call evidence is not attached")
        assert case.state is CaseState.IN_REVIEW
        assert case.decision is None
        assert case.proposal is None

    def test_reopening_needs_an_approval_capability(self) -> None:
        active = service()
        case_id = opened(active)
        active.propose(analyst(), case_id, outcome=Outcome.FALSE_POSITIVE, rationale=WHY)
        active.approve(approver(), case_id)
        with pytest.raises(PermissionDenied, match="reopening"):
            active.reopen(analyst(), case_id, reason="new SAR detection in the same window")
        case = active.reopen(approver(), case_id, reason="new SAR detection in the same window")
        assert case.state is CaseState.IN_REVIEW
        assert case.reopened_count == 1
        assert case.decision is not None  # the first decision is kept, not erased

    def test_only_a_closed_case_can_be_reopened(self) -> None:
        active = service()
        case_id = opened(active)
        with pytest.raises(InvalidTransition, match="only a closed case"):
            active.reopen(approver(), case_id, reason="there is nothing to reopen here")


class TestATenantWithOneApprover:
    """The honest edge case: the product refuses rather than pretending."""

    def test_a_single_actor_cannot_operate_four_eyes_and_is_told_so(self) -> None:
        warning = single_approver_warning([approver("solo")])
        assert warning is not None
        assert "one person" in warning

    def test_a_tenant_with_no_approver_is_told_cases_cannot_close(self) -> None:
        warning = single_approver_warning([analyst("a"), analyst("b")])
        assert warning is not None
        assert "no case can be closed" in warning

    def test_two_people_one_of_whom_approves_is_enough(self) -> None:
        assert single_approver_warning([analyst("ana"), approver("sven")]) is None

    def test_capacity_counts_distinct_actors_not_role_grants(self) -> None:
        capacity = approval_capacity([approver("sven"), approver("sven"), analyst("ana")])
        assert capacity.actors == 2
        assert capacity.approvers == 1
        assert capacity.can_separate is True
        assert capacity.is_single_approver is True
        assert capacity.to_row()["single_approver"] is True
