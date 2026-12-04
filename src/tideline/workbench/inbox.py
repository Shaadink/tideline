"""The alert inbox: what an investigator sees when they open the product (feature M7).

The inbox is the whole product for the person using it, and the only question it has to answer
well is *what should I open next*. Two decisions follow from that.

**Priority leads, the clock breaks ties.** A breached P4 must never outrank a P1 that is still
inside its promise: the point of a priority is which hull matters, and a queue sorted by breach
alone teaches a team to work on whatever has been ignored longest rather than on what is urgent.
Within a priority the case that has used most of its target comes first.

**Counts are reported honestly, including the uncomfortable ones.** ``breached``, ``unassigned``
and ``awaiting_info`` are each surfaced separately, because a single "open cases" number lets a
queue rot in a way nobody has to look at. The summary is the same shape the control tower reads,
so a manager's dashboard and an analyst's queue cannot disagree.

Filtering is a value, not a string: an :class:`InboxFilter` is explicit about every dimension,
which keeps the API and the UI honest about what can be filtered and keeps free text out of a
query path.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from tideline.common.timeutil import iso
from tideline.workbench.models import Actor, Case, CaseState, Outcome, Priority
from tideline.workbench.sla import (
    STATUS_AT_RISK,
    STATUS_BREACHED,
    SlaPolicy,
    SlaReading,
    default_policy,
    read_sla,
)


@dataclass(frozen=True, slots=True)
class InboxFilter:
    """What to show. Every dimension explicit; nothing matches by accident."""

    states: frozenset[CaseState] = field(default_factory=frozenset)
    priorities: frozenset[Priority] = field(default_factory=frozenset)
    codes: frozenset[str] = field(default_factory=frozenset)
    bands: frozenset[str] = field(default_factory=frozenset)
    assignee_id: str | None = None
    unassigned_only: bool = False
    breached_only: bool = False
    at_risk_only: bool = False
    vessel_key: str | None = None
    outcomes: frozenset[Outcome] = field(default_factory=frozenset)
    opened_from_ms: int | None = None
    opened_to_ms: int | None = None

    @property
    def open_only(self) -> bool:
        """True when the filter asks for open cases only."""
        return bool(self.states) and CaseState.CLOSED not in self.states

    def matches(self, case: Case, reading: SlaReading) -> bool:
        """True when *case* belongs in this view."""
        if self.states and case.state not in self.states:
            return False
        if self.priorities and case.priority not in self.priorities:
            return False
        if self.codes and not self.codes.intersection(case.codes):
            return False
        if self.bands and (case.risk_band or "") not in self.bands:
            return False
        if self.assignee_id is not None and case.assignee_id != self.assignee_id:
            return False
        if self.unassigned_only and case.assignee_id is not None:
            return False
        if self.breached_only and not reading.breached:
            return False
        if self.at_risk_only and reading.status not in (STATUS_AT_RISK, STATUS_BREACHED):
            return False
        if self.vessel_key is not None and case.vessel_key != self.vessel_key:
            return False
        if self.outcomes:
            outcome = None if case.decision is None else case.decision.outcome
            if outcome not in self.outcomes:
                return False
        if self.opened_from_ms is not None and case.opened_at_ms < self.opened_from_ms:
            return False
        return not (self.opened_to_ms is not None and case.opened_at_ms > self.opened_to_ms)

    def to_row(self) -> dict[str, Any]:
        """Return the row form, echoed back with a result so a view is reproducible."""
        return {
            "states": sorted(state.value for state in self.states),
            "priorities": sorted(item.label for item in self.priorities),
            "codes": sorted(self.codes),
            "bands": sorted(self.bands),
            "assignee_id": self.assignee_id,
            "unassigned_only": self.unassigned_only,
            "breached_only": self.breached_only,
            "at_risk_only": self.at_risk_only,
            "vessel_key": self.vessel_key,
            "outcomes": sorted(item.value for item in self.outcomes),
            "opened_from_ms": self.opened_from_ms,
            "opened_to_ms": self.opened_to_ms,
        }


#: The default view: everything still needing a person.
OPEN_STATES: frozenset[CaseState] = frozenset(
    {CaseState.NEW, CaseState.IN_REVIEW, CaseState.AWAITING_INFO, CaseState.PENDING_APPROVAL}
)


def open_filter() -> InboxFilter:
    """Return the filter the workbench opens with."""
    return InboxFilter(states=OPEN_STATES)


@dataclass(frozen=True, slots=True)
class InboxRow:
    """One line in the queue: the case, and where its clocks stand."""

    case: Case
    sla: SlaReading

    @property
    def sort_key(self) -> tuple[int, float, float, str]:
        """Worst first, within priority. The case id breaks the final tie, for determinism."""
        return (*self.sla.sort_key, self.case.case_id)

    @property
    def needs_approval(self) -> bool:
        """True when this case is waiting for a second pair of eyes."""
        return self.case.state is CaseState.PENDING_APPROVAL

    def to_row(self) -> dict[str, Any]:
        """Return the row form the UI renders."""
        return {
            "case_id": self.case.case_id,
            "vessel_key": self.case.vessel_key,
            "state": self.case.state.value,
            "priority": self.case.priority.label,
            "risk_score": self.case.risk_score,
            "risk_band": self.case.risk_band,
            "codes": list(self.case.codes),
            "alerts": len(self.case.alerts),
            "assignee_id": self.case.assignee_id,
            "opened_at_ms": self.case.opened_at_ms,
            "opened_at": iso(self.case.opened_at_ms),
            "needs_approval": self.needs_approval,
            "proposed_by": None if self.case.proposal is None else self.case.proposal.proposed_by,
            "sla_status": self.sla.status,
            "sla_breached": self.sla.breached,
            "resolve_remaining_ms": self.sla.resolve.remaining_ms,
            "first_touch_status": self.sla.first_touch.status,
        }


@dataclass(frozen=True, slots=True)
class InboxSummary:
    """The counts a queue is judged by, including the ones nobody enjoys reading."""

    total: int
    open_cases: int
    unassigned: int
    awaiting_info: int
    pending_approval: int
    breached: int
    at_risk: int
    by_state: dict[str, int] = field(default_factory=dict)
    by_priority: dict[str, int] = field(default_factory=dict)

    @property
    def breach_rate(self) -> float:
        """Share of open cases that have broken a promise."""
        return self.breached / self.open_cases if self.open_cases else 0.0

    def to_row(self) -> dict[str, Any]:
        """Return the row form the control tower reads."""
        return {
            "total": self.total,
            "open_cases": self.open_cases,
            "unassigned": self.unassigned,
            "awaiting_info": self.awaiting_info,
            "pending_approval": self.pending_approval,
            "breached": self.breached,
            "at_risk": self.at_risk,
            "breach_rate": round(self.breach_rate, 4),
            "by_state": dict(self.by_state),
            "by_priority": dict(self.by_priority),
        }


@dataclass(frozen=True, slots=True)
class InboxPage:
    """A page of the queue, with the filter that produced it and the counts behind it."""

    rows: tuple[InboxRow, ...]
    summary: InboxSummary
    applied: InboxFilter
    at_ms: int
    offset: int = 0
    limit: int | None = None
    matched: int = 0

    @property
    def has_more(self) -> bool:
        """True when more rows matched than this page carries."""
        return self.offset + len(self.rows) < self.matched

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns."""
        return {
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "matched": self.matched,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
            "filter": self.applied.to_row(),
            "summary": self.summary.to_row(),
            "rows": [row.to_row() for row in self.rows],
        }


def summarise(rows: Sequence[InboxRow]) -> InboxSummary:
    """Return the counts for *rows*."""
    by_state: dict[str, int] = {}
    by_priority: dict[str, int] = {}
    for row in rows:
        by_state[row.case.state.value] = by_state.get(row.case.state.value, 0) + 1
        by_priority[row.case.priority.label] = by_priority.get(row.case.priority.label, 0) + 1
    open_rows = [row for row in rows if row.case.is_open]
    return InboxSummary(
        total=len(rows),
        open_cases=len(open_rows),
        unassigned=sum(1 for row in open_rows if row.case.assignee_id is None),
        awaiting_info=sum(1 for row in rows if row.case.state is CaseState.AWAITING_INFO),
        pending_approval=sum(1 for row in rows if row.needs_approval),
        breached=sum(1 for row in open_rows if row.sla.breached),
        at_risk=sum(1 for row in open_rows if row.sla.status == STATUS_AT_RISK),
        by_state=by_state,
        by_priority=by_priority,
    )


def build_inbox(
    cases: Sequence[Case],
    *,
    at_ms: int,
    where: InboxFilter | None = None,
    policy: SlaPolicy | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> InboxPage:
    """Return the queue for *cases* as at *at_ms*, worst first.

    Pure: the same cases at the same moment produce the same page, in the same order, which is
    what makes a screenshot of a queue something that can be reproduced in a demo or an
    investigation.
    """
    active = default_policy() if policy is None else policy
    applied = open_filter() if where is None else where
    matched: list[InboxRow] = []
    for case in cases:
        reading = read_sla(case, at_ms=at_ms, policy=active)
        if applied.matches(case, reading):
            matched.append(InboxRow(case=case, sla=reading))
    matched.sort(key=lambda row: row.sort_key)
    window = matched[offset:] if limit is None else matched[offset : offset + limit]
    return InboxPage(
        rows=tuple(window),
        summary=summarise(matched),
        applied=applied,
        at_ms=at_ms,
        offset=offset,
        limit=limit,
        matched=len(matched),
    )


def my_queue(
    cases: Sequence[Case], actor: Actor, *, at_ms: int, policy: SlaPolicy | None = None
) -> InboxPage:
    """Return the cases assigned to *actor*, worst first."""
    return build_inbox(
        cases,
        at_ms=at_ms,
        where=InboxFilter(states=OPEN_STATES, assignee_id=actor.actor_id),
        policy=policy,
    )


def awaiting_my_approval(
    cases: Sequence[Case], actor: Actor, *, at_ms: int, policy: SlaPolicy | None = None
) -> InboxPage:
    """Return cases this actor could approve, excluding their own proposals.

    The exclusion is in the query as well as in the guard. An approval queue that shows an actor
    their own proposal is an invitation to try, and a product should not invite somebody to do
    the thing it is about to refuse.
    """
    page = build_inbox(
        cases,
        at_ms=at_ms,
        where=InboxFilter(states=frozenset({CaseState.PENDING_APPROVAL})),
        policy=policy,
    )
    mine = tuple(
        row
        for row in page.rows
        if row.case.proposal is not None and row.case.proposal.proposed_by != actor.actor_id
    )
    return InboxPage(
        rows=mine,
        summary=summarise(mine),
        applied=page.applied,
        at_ms=at_ms,
        matched=len(mine),
    )


def breaching_soon(
    cases: Sequence[Case], *, at_ms: int, policy: SlaPolicy | None = None
) -> InboxPage:
    """Return open cases at risk or already breached, worst first.

    What an alerting rule reads. Separate from the main queue because the people who act on it -
    a team lead, an on-call rota - are not the people working the queue.
    """
    page = build_inbox(
        cases,
        at_ms=at_ms,
        where=InboxFilter(states=OPEN_STATES, at_risk_only=True),
        policy=policy,
    )
    return page


def breached_only(
    cases: Sequence[Case], *, at_ms: int, policy: SlaPolicy | None = None
) -> tuple[InboxRow, ...]:
    """Return only the open cases that have broken a promise."""
    page = build_inbox(
        cases, at_ms=at_ms, where=InboxFilter(states=OPEN_STATES, breached_only=True), policy=policy
    )
    return page.rows


def status_counts(rows: Sequence[InboxRow]) -> dict[str, int]:
    """Return how many rows sit in each SLA status."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.sla.status] = counts.get(row.sla.status, 0) + 1
    counts.setdefault(STATUS_BREACHED, 0)
    counts.setdefault(STATUS_AT_RISK, 0)
    return counts
