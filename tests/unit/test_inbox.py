"""Module 14: the queue, and what it must never sort on (feature M7).

The inbox is the product for the person using it, and it answers one question: what should I open
next. The failure mode worth testing is a queue that answers it badly in a way nobody notices -
sorted by breach, so a team learns to work on whatever has been ignored longest rather than on
what is urgent; or summarised into one "open cases" number, so a pile of unassigned P1s and a
healthy queue look the same from a manager's desk.

The approval queue gets its own attention: it must not show an actor their own proposal. The
guard already refuses self-approval, and a product that invites somebody to press a button it is
about to refuse has made the control look like an obstacle rather than a reason.
"""

from __future__ import annotations

import pytest

from tideline.common.timeutil import ManualClock, from_epoch_ms
from tideline.detect.base import Severity
from tideline.workbench.cases import CaseService
from tideline.workbench.inbox import (
    OPEN_STATES,
    InboxFilter,
    awaiting_my_approval,
    breached_only,
    breaching_soon,
    build_inbox,
    my_queue,
    open_filter,
    status_counts,
    summarise,
)
from tideline.workbench.models import (
    Actor,
    Case,
    CaseAlert,
    CaseState,
    Outcome,
    Priority,
    Role,
    hours,
)
from tideline.workbench.sla import STATUS_AT_RISK, STATUS_BREACHED

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"


def actor(name: str = "ana") -> Actor:
    """An actor who can work and approve, for brevity."""
    return Actor(
        actor_id=name,
        display_name=name.title(),
        roles=frozenset({Role.ANALYST, Role.APPROVER, Role.COMPLIANCE}),
        tenant_id=TENANT,
    )


def alert(alert_id: str, code: str = "DARK_GAP", severity: Severity = Severity.HIGH) -> CaseAlert:
    """One alert."""
    return CaseAlert(
        alert_id=alert_id,
        code=code,
        vessel_key="imo:9074729",
        severity=severity,
        window_start_ms=NOW_MS - 7_200_000,
    )


def case(
    case_id: str,
    *,
    priority: Priority = Priority.P2,
    state: CaseState = CaseState.NEW,
    opened_ago_ms: int = 0,
    assignee_id: str | None = None,
    band: str | None = None,
    codes: tuple[str, ...] = ("DARK_GAP",),
    vessel_key: str = "imo:9074729",
) -> Case:
    """A case built by hand, so a queue can be laid out exactly."""
    return Case(
        case_id=case_id,
        tenant_id=TENANT,
        vessel_key=vessel_key,
        opened_at_ms=NOW_MS - opened_ago_ms,
        opened_by="ana",
        state=state,
        priority=priority,
        alerts=tuple(alert(f"{case_id}-{index}", code) for index, code in enumerate(codes)),
        assignee_id=assignee_id,
        risk_band=band,
    )


class TestOrder:
    """What should I open next."""

    def test_priority_leads_the_order(self) -> None:
        page = build_inbox(
            [
                case("c-p4", priority=Priority.P4, opened_ago_ms=hours(400)),
                case("c-p1", priority=Priority.P1),
                case("c-p2", priority=Priority.P2, opened_ago_ms=hours(60)),
            ],
            at_ms=NOW_MS,
        )
        assert [row.case.case_id for row in page.rows] == ["c-p1", "c-p2", "c-p4"]

    def test_a_breached_p4_does_not_outrank_a_fresh_p1(self) -> None:
        # The failure this whole ordering exists to prevent.
        page = build_inbox(
            [
                case("stale-p4", priority=Priority.P4, opened_ago_ms=hours(1000)),
                case("fresh-p1", priority=Priority.P1),
            ],
            at_ms=NOW_MS,
        )
        assert page.rows[0].case.case_id == "fresh-p1"
        assert page.rows[1].sla.breached is True

    def test_within_a_priority_the_closest_to_breaching_comes_first(self) -> None:
        page = build_inbox(
            [
                case("young", priority=Priority.P1),
                case("old", priority=Priority.P1, opened_ago_ms=hours(20)),
            ],
            at_ms=NOW_MS,
        )
        assert [row.case.case_id for row in page.rows] == ["old", "young"]

    def test_the_order_is_deterministic_for_identical_cases(self) -> None:
        # A screenshot of a queue has to be reproducible.
        cases = [case("b"), case("a"), case("c")]
        first = [row.case.case_id for row in build_inbox(cases, at_ms=NOW_MS).rows]
        again = [row.case.case_id for row in build_inbox(list(reversed(cases)), at_ms=NOW_MS).rows]
        assert first == again == ["a", "b", "c"]


class TestFilters:
    """Every dimension explicit; nothing matches by accident."""

    def test_the_default_view_is_everything_still_needing_a_person(self) -> None:
        page = build_inbox([case("open"), case("closed", state=CaseState.CLOSED)], at_ms=NOW_MS)
        assert [row.case.case_id for row in page.rows] == ["open"]
        assert open_filter().states == OPEN_STATES

    def test_a_closed_case_can_be_asked_for_explicitly(self) -> None:
        page = build_inbox(
            [case("open"), case("closed", state=CaseState.CLOSED)],
            at_ms=NOW_MS,
            where=InboxFilter(states=frozenset({CaseState.CLOSED})),
        )
        assert [row.case.case_id for row in page.rows] == ["closed"]

    def test_filtering_by_code_matches_any_alert_in_the_case(self) -> None:
        page = build_inbox(
            [
                case("dark", codes=("DARK_GAP",)),
                case("mixed", codes=("STS_MEETING", "DARK_GAP")),
                case("sts", codes=("STS_MEETING",)),
            ],
            at_ms=NOW_MS,
            where=InboxFilter(states=OPEN_STATES, codes=frozenset({"STS_MEETING"})),
        )
        assert {row.case.case_id for row in page.rows} == {"mixed", "sts"}

    def test_unassigned_only_finds_the_ones_nobody_has(self) -> None:
        page = build_inbox(
            [case("mine", assignee_id="ana"), case("nobody")],
            at_ms=NOW_MS,
            where=InboxFilter(states=OPEN_STATES, unassigned_only=True),
        )
        assert [row.case.case_id for row in page.rows] == ["nobody"]

    def test_breached_only_excludes_cases_inside_their_promise(self) -> None:
        rows = breached_only(
            [case("late", priority=Priority.P1, opened_ago_ms=hours(30)), case("fine")],
            at_ms=NOW_MS,
        )
        assert [row.case.case_id for row in rows] == ["late"]

    def test_at_risk_includes_the_already_breached(self) -> None:
        # Somebody watching "at risk" must not stop seeing a case the moment it breaches.
        page = breaching_soon(
            [
                case("at-risk", priority=Priority.P1, opened_ago_ms=hours(20)),
                case("breached", priority=Priority.P1, opened_ago_ms=hours(30)),
                case("fine", priority=Priority.P1),
            ],
            at_ms=NOW_MS,
        )
        assert {row.case.case_id for row in page.rows} == {"at-risk", "breached"}

    def test_filtering_by_band_and_vessel(self) -> None:
        page = build_inbox(
            [
                case("severe", band="severe"),
                case("low", band="low"),
                case("other-hull", band="severe", vessel_key="imo:9999999"),
            ],
            at_ms=NOW_MS,
            where=InboxFilter(
                states=OPEN_STATES,
                bands=frozenset({"severe"}),
                vessel_key="imo:9074729",
            ),
        )
        assert [row.case.case_id for row in page.rows] == ["severe"]

    def test_the_filter_is_echoed_back_with_the_page(self) -> None:
        where = InboxFilter(states=OPEN_STATES, breached_only=True)
        page = build_inbox([case("a")], at_ms=NOW_MS, where=where)
        assert page.to_row()["filter"]["breached_only"] is True

    def test_filtering_by_outcome_reads_the_decision(self) -> None:
        clock = ManualClock(from_epoch_ms(NOW_MS))
        service = CaseService(clock=clock)
        ana, sven = actor("ana"), actor("sven")
        opened = service.open_case(
            ana, vessel_key="imo:9074729", alerts=[alert("a1")], tenant_id=TENANT
        )
        service.propose(
            ana, opened.case_id, outcome=Outcome.FALSE_POSITIVE, rationale="receiver clock error"
        )
        closed = service.approve(sven, opened.case_id)
        page = build_inbox(
            [closed],
            at_ms=clock.now_ms(),
            where=InboxFilter(
                states=frozenset({CaseState.CLOSED}),
                outcomes=frozenset({Outcome.FALSE_POSITIVE}),
            ),
        )
        assert len(page.rows) == 1


class TestTheSummary:
    """The counts a queue is judged by, including the uncomfortable ones."""

    def test_the_awkward_numbers_are_separate(self) -> None:
        summary = summarise(
            build_inbox(
                [
                    case("unassigned"),
                    case("working", state=CaseState.IN_REVIEW, assignee_id="ana"),
                    case("waiting", state=CaseState.AWAITING_INFO, assignee_id="ana"),
                    case("pending", state=CaseState.PENDING_APPROVAL, assignee_id="ana"),
                    case("late", priority=Priority.P1, opened_ago_ms=hours(40)),
                ],
                at_ms=NOW_MS,
            ).rows
        )
        assert summary.open_cases == 5
        assert summary.unassigned == 2
        assert summary.awaiting_info == 1
        assert summary.pending_approval == 1
        assert summary.breached >= 1
        assert 0.0 < summary.breach_rate <= 1.0

    def test_a_closed_case_is_counted_but_is_not_an_open_case(self) -> None:
        page = build_inbox(
            [case("a"), case("closed", state=CaseState.CLOSED)],
            at_ms=NOW_MS,
            where=InboxFilter(states=frozenset(CaseState)),
        )
        assert page.summary.total == 2
        assert page.summary.open_cases == 1

    def test_a_closed_case_cannot_be_breached_in_the_summary(self) -> None:
        # A decided case is history. Counting it as a live breach would make a dashboard that
        # never improves.
        page = build_inbox(
            [
                Case(
                    case_id="late-but-done",
                    tenant_id=TENANT,
                    vessel_key="imo:9074729",
                    opened_at_ms=NOW_MS - hours(400),
                    opened_by="ana",
                    state=CaseState.CLOSED,
                    priority=Priority.P1,
                    alerts=(alert("x"),),
                    closed_at_ms=NOW_MS - hours(1),
                )
            ],
            at_ms=NOW_MS,
            where=InboxFilter(states=frozenset(CaseState)),
        )
        assert page.summary.breached == 0

    def test_the_counts_break_down_by_state_and_priority(self) -> None:
        page = build_inbox(
            [case("a", priority=Priority.P1), case("b", priority=Priority.P1), case("c")],
            at_ms=NOW_MS,
        )
        assert page.summary.by_priority["P1"] == 2
        assert page.summary.by_state["NEW"] == 3

    def test_status_counts_always_mention_the_bad_statuses(self) -> None:
        counts = status_counts(build_inbox([case("a")], at_ms=NOW_MS).rows)
        assert counts[STATUS_BREACHED] == 0
        assert counts[STATUS_AT_RISK] == 0


class TestPaging:
    """A long queue, and knowing there is more."""

    def test_a_page_says_how_many_matched_and_whether_there_is_more(self) -> None:
        cases = [case(f"c{index:02d}") for index in range(10)]
        page = build_inbox(cases, at_ms=NOW_MS, limit=3)
        assert len(page.rows) == 3
        assert page.matched == 10
        assert page.has_more is True

    def test_the_last_page_says_there_is_no_more(self) -> None:
        cases = [case(f"c{index:02d}") for index in range(5)]
        page = build_inbox(cases, at_ms=NOW_MS, offset=3, limit=3)
        assert len(page.rows) == 2
        assert page.has_more is False

    def test_the_summary_counts_everything_that_matched_not_the_page(self) -> None:
        # Otherwise a manager's breach count would depend on a page size.
        cases = [
            case(f"c{index:02d}", priority=Priority.P1, opened_ago_ms=hours(40))
            for index in range(8)
        ]
        page = build_inbox(cases, at_ms=NOW_MS, limit=2)
        assert len(page.rows) == 2
        assert page.summary.breached == 8


class TestTheApprovalQueue:
    """It must not show an actor their own proposal."""

    def test_my_own_proposal_is_not_in_my_approval_queue(self) -> None:
        clock = ManualClock(from_epoch_ms(NOW_MS))
        service = CaseService(clock=clock)
        ana, sven = actor("ana"), actor("sven")
        mine = service.open_case(
            ana, vessel_key="imo:9074729", alerts=[alert("a1")], tenant_id=TENANT
        )
        service.propose(
            ana,
            mine.case_id,
            outcome=Outcome.TRUE_POSITIVE,
            rationale="the gap is real and unexplained",
        )
        clock.advance_ms(1000)
        theirs = service.open_case(
            sven, vessel_key="imo:9074729", alerts=[alert("a2")], tenant_id=TENANT
        )
        service.propose(
            sven, theirs.case_id, outcome=Outcome.FALSE_POSITIVE, rationale="receiver clock error"
        )
        cases = service.cases(ana)
        for_ana = awaiting_my_approval(cases, ana, at_ms=clock.now_ms())
        for_sven = awaiting_my_approval(cases, sven, at_ms=clock.now_ms())
        assert [row.case.case_id for row in for_ana.rows] == [theirs.case_id]
        assert [row.case.case_id for row in for_sven.rows] == [mine.case_id]

    def test_my_queue_shows_what_is_assigned_to_me(self) -> None:
        page = my_queue(
            [case("mine", assignee_id="ana"), case("theirs", assignee_id="bo"), case("nobody")],
            actor("ana"),
            at_ms=NOW_MS,
        )
        assert [row.case.case_id for row in page.rows] == ["mine"]

    def test_a_row_says_it_needs_approval_and_who_proposed(self) -> None:
        clock = ManualClock(from_epoch_ms(NOW_MS))
        service = CaseService(clock=clock)
        ana = actor("ana")
        opened = service.open_case(
            ana, vessel_key="imo:9074729", alerts=[alert("a1")], tenant_id=TENANT
        )
        service.propose(
            ana,
            opened.case_id,
            outcome=Outcome.TRUE_POSITIVE,
            rationale="the gap is real and unexplained",
        )
        row = build_inbox(service.cases(ana), at_ms=clock.now_ms()).rows[0].to_row()
        assert row["needs_approval"] is True
        assert row["proposed_by"] == "ana"
