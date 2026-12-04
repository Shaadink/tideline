"""Module 14: the SLA clocks, and the pause that could hide a breach (feature M7).

Two clocks, two different questions. First touch asks whether anyone looked, and nothing can stop
it: no external party can prevent a team opening a case. Resolution asks whether it was decided,
and it pauses while the team is genuinely blocked on somebody outside - which is correct, and is
also the obvious way to make a breach disappear.

So the pause is what these tests are mostly about: it must apply only in ``AWAITING_INFO``, it
must be visible in the reading as ``paused_ms`` beside the elapsed time, it must stop
accumulating when the case closes, and it must not be usable to rewind a breach that has already
happened. The clock is injected, so every one of these is a fact about a case at a stated moment
rather than about how long the test took to run.
"""

from __future__ import annotations

import pytest

from tideline.common.timeutil import MS_PER_HOUR, ManualClock, from_epoch_ms
from tideline.detect.base import Severity
from tideline.workbench.cases import CaseService
from tideline.workbench.models import (
    Actor,
    Case,
    CaseAlert,
    CaseState,
    Outcome,
    Priority,
    Role,
    hours,
    priority_for,
)
from tideline.workbench.sla import (
    STATUS_AT_RISK,
    STATUS_BREACHED,
    STATUS_MET,
    STATUS_ON_TRACK,
    SlaError,
    SlaPolicy,
    SlaTarget,
    default_policy,
    due_at_ms,
    paused_total_ms,
    read_sla,
)

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
HULL = "imo:9074729"
WHY = "waiting on the port authority for the berth record"


def actor(name: str = "ana", *roles: Role) -> Actor:
    """An actor with the roles given, analyst by default."""
    return Actor(
        actor_id=name,
        display_name=name.title(),
        roles=frozenset(roles or (Role.ANALYST, Role.APPROVER)),
        tenant_id=TENANT,
    )


def alert(severity: Severity = Severity.HIGH, alert_id: str = "a1") -> CaseAlert:
    """One alert."""
    return CaseAlert(
        alert_id=alert_id,
        code="DARK_GAP",
        vessel_key=HULL,
        severity=severity,
        window_start_ms=NOW_MS - 7_200_000,
    )


def case(**overrides: object) -> Case:
    """A case built by hand, so a reading can be tested without a service."""
    base: dict[str, object] = {
        "case_id": "case_test",
        "tenant_id": TENANT,
        "vessel_key": HULL,
        "opened_at_ms": NOW_MS,
        "opened_by": "ana",
        "priority": Priority.P1,
        "alerts": (alert(),),
    }
    base.update(overrides)
    return Case(**base)  # type: ignore[arg-type]


def running() -> tuple[CaseService, ManualClock]:
    """A service on a clock a test can advance."""
    clock = ManualClock(from_epoch_ms(NOW_MS))
    return CaseService(clock=clock), clock


class TestThePolicy:
    """A promise is a tenant's commercial choice, and it has to be complete."""

    def test_every_priority_has_a_target(self) -> None:
        policy = default_policy()
        for priority in Priority:
            assert policy.target_for(priority).resolve_ms > 0

    def test_a_policy_missing_a_priority_is_refused(self) -> None:
        # A priority with no target is a case on no clock at all, which is how a queue rots.
        with pytest.raises(SlaError, match="every priority"):
            SlaPolicy(targets={Priority.P1: SlaTarget(first_touch_ms=1000, resolve_ms=2000)})

    def test_a_promise_to_decide_before_looking_is_refused(self) -> None:
        with pytest.raises(SlaError, match="sooner than a first look"):
            SlaTarget(first_touch_ms=hours(4), resolve_ms=hours(1))

    def test_p1_is_the_tightest_promise(self) -> None:
        policy = default_policy()
        targets = [policy.target_for(item).resolve_ms for item in sorted(Priority)]
        assert targets == sorted(targets)

    def test_the_policy_is_publishable(self) -> None:
        row = default_policy().to_row()
        assert row["targets"]["P1"]["resolve_ms"] == hours(24)
        assert row["pausing_states"] == ["AWAITING_INFO"]


class TestFirstTouch:
    """Did anyone look. Nothing outside the team can stop this clock."""

    def test_an_untouched_case_accumulates(self) -> None:
        reading = read_sla(case(), at_ms=NOW_MS + hours(2))
        assert reading.first_touch.elapsed_ms == hours(2)
        assert reading.first_touch.stopped is False

    def test_a_touched_case_stops_at_the_moment_it_was_touched(self) -> None:
        reading = read_sla(case(first_touch_ms=NOW_MS + hours(1)), at_ms=NOW_MS + hours(9))
        assert reading.first_touch.elapsed_ms == hours(1)
        assert reading.first_touch.stopped is True
        assert reading.first_touch.status == STATUS_MET

    def test_p1_breaches_after_an_hour_untouched(self) -> None:
        reading = read_sla(case(), at_ms=NOW_MS + hours(1) + 1)
        assert reading.first_touch.breached is True
        assert reading.first_touch.status == STATUS_BREACHED

    def test_assignment_stops_it_and_reassignment_does_not_restart_it(self) -> None:
        service, clock = running()
        opened = service.open_case(actor(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        clock.advance_ms(hours(0.5))
        service.assign(actor(), opened.case_id, assignee_id="ana")
        clock.advance_ms(hours(3))
        after = service.assign(actor(), opened.case_id, assignee_id="bo")
        assert after.first_touch_ms == NOW_MS + hours(0.5)
        reading = service.sla(opened.case_id, actor())
        assert reading.first_touch.elapsed_ms == hours(0.5)
        assert reading.first_touch.status == STATUS_MET

    def test_a_pause_does_not_stop_the_first_touch_clock(self) -> None:
        # Nothing outside the team can prevent somebody opening a case.
        service, clock = running()
        opened = service.open_case(actor(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        service.request_info(actor(), opened.case_id, reason=WHY)
        clock.advance_ms(hours(5))
        reading = service.sla(opened.case_id, actor())
        assert reading.first_touch.stopped is True  # requesting info is itself a touch
        assert reading.resolve.paused_ms == hours(5)


class TestResolution:
    """Was it decided, and how much of the wait was somebody else's."""

    def test_it_runs_until_the_case_closes(self) -> None:
        reading = read_sla(case(), at_ms=NOW_MS + hours(10))
        assert reading.resolve.elapsed_ms == hours(10)
        assert reading.resolve.stopped is False

    def test_a_closed_case_stops_at_the_moment_it_closed(self) -> None:
        reading = read_sla(
            case(state=CaseState.CLOSED, closed_at_ms=NOW_MS + hours(6)),
            at_ms=NOW_MS + hours(600),
        )
        assert reading.resolve.elapsed_ms == hours(6)
        assert reading.resolve.stopped is True
        assert reading.resolve.status == STATUS_MET

    def test_at_risk_is_raised_while_there_is_still_time_to_act(self) -> None:
        reading = read_sla(case(), at_ms=NOW_MS + hours(19))
        assert reading.resolve.status == STATUS_AT_RISK
        assert reading.resolve.breached is False
        assert reading.resolve.remaining_ms == hours(5)

    def test_on_track_early_on(self) -> None:
        assert read_sla(case(), at_ms=NOW_MS + hours(2)).resolve.status == STATUS_ON_TRACK

    def test_a_closed_case_that_was_late_still_says_so(self) -> None:
        # A decided case is never "at risk", but a breach that already happened is not erased by
        # closing the case.
        reading = read_sla(
            case(state=CaseState.CLOSED, closed_at_ms=NOW_MS + hours(40)),
            at_ms=NOW_MS + hours(41),
        )
        assert reading.resolve.status == STATUS_BREACHED
        assert reading.breached is True


class TestThePause:
    """The feature that could hide a breach, and the things that stop it doing so."""

    def test_waiting_on_a_port_does_not_count_against_the_team(self) -> None:
        service, clock = running()
        opened = service.open_case(actor(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        clock.advance_ms(hours(2))
        service.request_info(actor(), opened.case_id, reason=WHY)
        clock.advance_ms(hours(30))
        service.receive_info(actor(), opened.case_id, note="berth record received")
        clock.advance_ms(hours(1))
        reading = service.sla(opened.case_id, actor())
        assert reading.resolve.paused_ms == hours(30)
        assert reading.resolve.elapsed_ms == hours(3)
        assert reading.resolve.breached is False

    def test_the_excluded_time_is_always_visible_beside_the_elapsed_time(self) -> None:
        # A pausable clock is only honest if the pause is on the face of it.
        service, clock = running()
        opened = service.open_case(actor(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        service.request_info(actor(), opened.case_id, reason=WHY)
        clock.advance_ms(hours(12))
        row = service.sla(opened.case_id, actor()).to_row()
        assert row["resolve"]["paused_ms"] == hours(12)
        assert row["resolve"]["elapsed_ms"] == 0

    def test_a_pause_still_running_is_counted_up_to_now(self) -> None:
        subject = case(state=CaseState.AWAITING_INFO, paused_since_ms=NOW_MS + hours(1))
        assert paused_total_ms(subject, at_ms=NOW_MS + hours(4)) == hours(3)

    def test_a_pause_stops_accumulating_when_the_case_closes(self) -> None:
        subject = case(
            state=CaseState.CLOSED,
            paused_since_ms=NOW_MS + hours(1),
            closed_at_ms=NOW_MS + hours(2),
        )
        assert paused_total_ms(subject, at_ms=NOW_MS + hours(500)) == hours(1)

    def test_pausing_after_a_breach_does_not_rewind_it(self) -> None:
        # The one thing a pause must never do.
        service, clock = running()
        opened = service.open_case(actor(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        clock.advance_ms(hours(30))
        assert service.sla(opened.case_id, actor()).resolve.breached is True
        service.request_info(actor(), opened.case_id, reason=WHY)
        clock.advance_ms(hours(100))
        reading = service.sla(opened.case_id, actor())
        assert reading.resolve.elapsed_ms == hours(30)
        assert reading.resolve.breached is True

    def test_only_awaiting_info_pauses(self) -> None:
        assert default_policy().pausing_states == frozenset({CaseState.AWAITING_INFO})
        service, clock = running()
        opened = service.open_case(actor(), vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        service.assign(actor(), opened.case_id, assignee_id="ana")
        service.propose(
            actor(),
            opened.case_id,
            outcome=Outcome.FALSE_POSITIVE,
            rationale="no evidence of a transfer at all",
        )
        clock.advance_ms(hours(40))
        # Waiting for an approver is the team's own queue, not somebody else's.
        assert service.sla(opened.case_id, actor()).resolve.elapsed_ms == hours(40)

    def test_a_reading_before_the_case_existed_is_refused(self) -> None:
        with pytest.raises(SlaError, match="before the case existed"):
            read_sla(case(), at_ms=NOW_MS - 1)

    def test_the_due_moment_moves_out_by_the_time_excluded(self) -> None:
        assert due_at_ms(case()) == NOW_MS + hours(24)
        assert due_at_ms(case(paused_ms=hours(6))) == NOW_MS + hours(30)


class TestQueueOrder:
    """What a queue sorts on, and the thing it must not sort on."""

    def test_priority_leads_so_a_breached_p4_never_outranks_a_fresh_p1(self) -> None:
        p1 = read_sla(case(case_id="p1", priority=Priority.P1), at_ms=NOW_MS + hours(1))
        p4 = read_sla(
            case(case_id="p4", priority=Priority.P4, opened_at_ms=NOW_MS - hours(1000)),
            at_ms=NOW_MS + hours(1),
        )
        assert p4.resolve.breached is True
        assert sorted([p4, p1], key=lambda item: item.sort_key)[0].case_id == "p1"

    def test_within_a_priority_the_closest_to_breaching_comes_first(self) -> None:
        early = read_sla(case(case_id="early"), at_ms=NOW_MS + hours(1))
        late = read_sla(
            case(case_id="late", opened_at_ms=NOW_MS - hours(20)), at_ms=NOW_MS + hours(1)
        )
        assert [item.case_id for item in sorted([early, late], key=lambda i: i.sort_key)] == [
            "late",
            "early",
        ]

    def test_the_worse_of_the_two_clocks_is_the_status_shown(self) -> None:
        reading = read_sla(case(), at_ms=NOW_MS + hours(2))
        assert reading.first_touch.status == STATUS_BREACHED
        assert reading.resolve.status == STATUS_ON_TRACK
        assert reading.status == STATUS_BREACHED


class TestPriorityDerivation:
    """Where a priority comes from, since it decides the promise."""

    def test_a_severe_band_is_p1(self) -> None:
        assert priority_for(band="severe", worst_severity=Severity.LOW) is Priority.P1

    def test_an_unscored_case_falls_back_on_severity(self) -> None:
        # A case opened the minute an alert landed must not wait in P4 for a scoring run.
        assert priority_for(band=None, worst_severity=Severity.HIGH) is Priority.P1
        assert priority_for(band=None, worst_severity=Severity.MEDIUM) is Priority.P2
        assert priority_for(band=None, worst_severity=Severity.LOW) is Priority.P3

    def test_nothing_known_is_p3_not_p4(self) -> None:
        # P4 is a deliberate choice about a low-signal case, not the default for ignorance.
        assert priority_for(band=None, worst_severity=None) is Priority.P3

    def test_an_unrecognised_band_falls_back_rather_than_crashing(self) -> None:
        assert priority_for(band="not-a-band", worst_severity=Severity.HIGH) is Priority.P1

    def test_the_target_for_an_hour_is_an_hour(self) -> None:
        assert hours(1) == MS_PER_HOUR
