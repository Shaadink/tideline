"""Monitoring: telling a customer what changed, and only what changed (feature M8).

Screening on demand is a lookup. Monitoring is the product, and the whole of it is one question:
what is different since the last time we answered for this hull?

The comparison is on **substance, not on the answer's identity**. A result id changes whenever
the question's timestamp changes, so comparing ids would fire an event on every run and a
customer would filter the feed out within a week. What is compared instead is the decision and a
digest of the hits that produced it, so:

* a hull that was CLEAR and is now a MATCH fires;
* a hull designated under a second programme, still MATCH, fires - the substance changed;
* a hull rescreened an hour later with the same hits is silent.

A first screening is a first answer, not a change, and is reported as such: ``NEW``. A customer's
first upload must not produce four thousand "changed" events.

Nothing here delivers anything. It produces events; the dispatcher delivers them, and keeping
those apart is what lets a rescreen be re-run after a webhook outage without screening anything
twice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from tideline.api.webhooks_dispatcher import Event, EventType, event_for
from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import iso
from tideline.screening.models import BatchResult, Decision, ScreeningResult
from tideline.screening.portfolio import Portfolio
from tideline.screening.screen import Screener
from tideline.screening.store import ScreeningStore


class Change(StrEnum):
    """What happened to one hull between two runs."""

    #: Screened for the first time. Not a change.
    NEW = "NEW"
    #: Same decision, same hits. Nothing to say.
    UNCHANGED = "UNCHANGED"
    #: The decision itself moved - CLEAR to MATCH, or back.
    DECISION_CHANGED = "DECISION_CHANGED"
    #: The decision stands but the reasons behind it moved: another programme, another list.
    EVIDENCE_CHANGED = "EVIDENCE_CHANGED"

    @property
    def is_worth_sending(self) -> bool:
        """True when a customer should hear about it."""
        return self in (Change.NEW, Change.DECISION_CHANGED, Change.EVIDENCE_CHANGED)


def hit_digest(result: ScreeningResult) -> str:
    """Return a digest of the substance behind an answer.

    Covers the basis, the subject and the programme of every hit, and deliberately not the
    confidence: a fuzzy score that moves in the fourth decimal because a list was reformatted is
    not news.
    """
    material = "|".join(
        sorted(
            f"{hit.basis.value}:{hit.subject_key}:{hit.programme}:{hit.list_id or ''}"
            for hit in result.hits
        )
    )
    return sha256_hex(f"{result.decision.value}||{material}".encode())


def classify(result: ScreeningResult, previous: Mapping[str, Any] | None) -> Change:
    """Return what changed for one hull."""
    if previous is None:
        return Change.NEW
    if previous.get("decision") != result.decision.value:
        return Change.DECISION_CHANGED
    if previous.get("hit_digest") != hit_digest(result):
        return Change.EVIDENCE_CHANGED
    return Change.UNCHANGED


#: Which event a change is published as.
EVENT_FOR_CHANGE: Mapping[Change, EventType] = {
    Change.DECISION_CHANGED: EventType.SCREENING_MATCH,
    Change.EVIDENCE_CHANGED: EventType.SCREENING_POSSIBLE_MATCH,
    Change.NEW: EventType.PORTFOLIO_RESCREENED,
}


def event_type_for(result: ScreeningResult, change: Change) -> EventType:
    """Return the event type for one change.

    A decision change is published as the event that matches the *new* decision, so a customer
    subscribing only to ``screening.match`` hears about a hull that became a match and is not
    woken by one that became clear - they subscribe to ``screening.cleared`` for that.
    """
    if change is Change.NEW:
        return EventType.PORTFOLIO_RESCREENED
    if result.decision is Decision.MATCH:
        return EventType.SCREENING_MATCH
    if result.decision is Decision.POSSIBLE_MATCH:
        return EventType.SCREENING_POSSIBLE_MATCH
    return EventType.SCREENING_CLEARED


@dataclass(frozen=True, slots=True)
class HullChange:
    """One hull's outcome in a monitoring run."""

    result: ScreeningResult
    change: Change
    previous_decision: str | None = None

    @property
    def vessel_key(self) -> str:
        """Which hull."""
        return self.result.subject.vessel_key

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "vessel_key": self.vessel_key,
            "change": self.change.value,
            "previous_decision": self.previous_decision,
            "decision": self.result.decision.value,
            "result_id": self.result.result_id,
            "notify": self.change.is_worth_sending,
        }


@dataclass(frozen=True, slots=True)
class MonitorRun:
    """What one rescreen of one portfolio produced."""

    portfolio_id: str
    tenant_id: str
    at_ms: int
    as_of_ms: int
    known_at_ms: int
    changes: tuple[HullChange, ...] = ()
    events: tuple[Event, ...] = ()
    batch: BatchResult | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def notifiable(self) -> tuple[HullChange, ...]:
        """The changes a customer should hear about."""
        return tuple(item for item in self.changes if item.change.is_worth_sending)

    @property
    def counts(self) -> dict[str, int]:
        """How many hulls fell into each change class."""
        out = {item.value: 0 for item in Change}
        for change in self.changes:
            out[change.change.value] += 1
        return out

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns for a rescreen."""
        return {
            "portfolio_id": self.portfolio_id,
            "tenant_id": self.tenant_id,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "as_of_ms": self.as_of_ms,
            "known_at_ms": self.known_at_ms,
            "counts": self.counts,
            "notifiable": len(self.notifiable),
            "changes": [item.to_row() for item in self.changes],
            "events": [event.to_row() for event in self.events],
            "receipt": None if self.batch is None else self.batch.receipt.to_row(),
            "notes": list(self.notes),
        }


class Monitor:
    """Rescreens portfolios and says what changed."""

    __slots__ = ("_screener", "_store")

    def __init__(self, screener: Screener, store: ScreeningStore) -> None:
        """Build a monitor over a screener and the store that remembers past answers."""
        self._screener = screener
        self._store = store

    def rescreen(
        self,
        portfolio: Portfolio,
        *,
        at_ms: int,
        as_of_ms: int | None = None,
        known_at_ms: int | None = None,
        remember: bool = True,
    ) -> MonitorRun:
        """Rescreen a portfolio and return what changed.

        Args:
            portfolio: the fleet to rescreen.
            at_ms: when the run happened, which is what the events are stamped with.
            as_of_ms: the valid time to screen at. Defaults to *at_ms*.
            known_at_ms: the system time to screen as believed at. Defaults to *as_of_ms*.
            remember: store the new answers. False lets an operator see what a run *would* say
                without consuming the change - a dry run, which is the only safe way to try a
                policy change against a real portfolio.
        """
        valid_at = at_ms if as_of_ms is None else as_of_ms
        known = valid_at if known_at_ms is None else known_at_ms
        batch = self._screener.screen_many(portfolio.subjects, as_of_ms=valid_at, known_at_ms=known)
        changes: list[HullChange] = []
        events: list[Event] = []
        for result in batch.results:
            key = result.subject.vessel_key
            previous = self._store.last_answer(tenant_id=portfolio.tenant_id, vessel_key=key)
            change = classify(result, previous)
            changes.append(
                HullChange(
                    result=result,
                    change=change,
                    previous_decision=None if previous is None else str(previous.get("decision")),
                )
            )
            if change.is_worth_sending:
                events.append(
                    event_for(
                        event_type=event_type_for(result, change),
                        tenant_id=portfolio.tenant_id,
                        occurred_at_ms=at_ms,
                        subject=key,
                        payload={
                            "portfolio_id": portfolio.portfolio_id,
                            "change": change.value,
                            "previous_decision": (
                                None if previous is None else previous.get("decision")
                            ),
                            "result": result.to_row(),
                        },
                    )
                )
            if remember:
                self._store.remember(
                    tenant_id=portfolio.tenant_id,
                    vessel_key=key,
                    decision=result.decision,
                    result_id=result.result_id,
                    as_of_ms=valid_at,
                    known_at_ms=known,
                    hit_digest=hit_digest(result),
                )
        notes: list[str] = []
        if not remember:
            notes.append(
                "dry run: the answers were not stored, so the next run will see them again"
            )
        if batch.rejected:
            notes.append(
                f"{len(batch.rejected)} subject(s) in this portfolio could not be screened; "
                "they are listed in the batch receipt and were not reported as clear"
            )
        return MonitorRun(
            portfolio_id=portfolio.portfolio_id,
            tenant_id=portfolio.tenant_id,
            at_ms=at_ms,
            as_of_ms=valid_at,
            known_at_ms=known,
            changes=tuple(changes),
            events=tuple(events),
            batch=batch,
            notes=tuple(notes),
        )

    def changed_only(self, runs: Sequence[MonitorRun]) -> tuple[HullChange, ...]:
        """Return every notifiable change across several runs, newest run last."""
        return tuple(change for run in runs for change in run.notifiable)
