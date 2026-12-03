"""Working out what one publication changed (feature M4).

Between a parsed publication and the ledger sits one question: for each subject and programme,
is this new, unchanged, amended, or gone? Answering it is separate from applying it, for two
reasons that both turned out to matter.

* A compliance desk wants to **see the plan before it is applied**. "Tonight's OFAC file adds
  four hulls, amends one and delists two" is a reviewable statement; a ledger that has already
  changed is not.
* The same comparison is what the proof uses. The plan is pure - current beliefs in, changes out,
  no clock, no storage - so the oracle can recompute it independently and compare.

The subtle rule is the last one. A subject that was in yesterday's publication and is absent from
today's is **delisted**, because these lists are published whole: absence is a statement. That is
the opposite of the detection engine's rule, where a finding that stops being re-derived is not
withdrawn (D-054), and the difference is exactly that a detector sees a moving window while a
sanctions list arrives complete every time.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from tideline.reference.sanctions.models import (
    ListId,
    RestatementReason,
    SanctionsAssertion,
)

#: The grain the ledger compares on: list, subject, programme.
Identity = tuple[str, str, str]


class ChangeKind(StrEnum):
    """What a publication did to one designation."""

    NEW = "NEW"
    UNCHANGED = "UNCHANGED"
    AMENDED = "AMENDED"
    DELISTED = "DELISTED"

    @property
    def changes_belief(self) -> bool:
        """True for the kinds that write a new row."""
        return self is not ChangeKind.UNCHANGED


@dataclass(frozen=True, slots=True)
class PlannedChange:
    """One designation's fate under a publication."""

    kind: ChangeKind
    identity: Identity
    incoming: SanctionsAssertion | None = None
    live: SanctionsAssertion | None = None
    reason: RestatementReason | None = None

    @property
    def subject_key(self) -> str:
        """The subject this change is about."""
        return self.identity[1]

    @property
    def programme(self) -> str:
        """The programme this change is about."""
        return self.identity[2]

    def describe(self) -> str:
        """One line a human can read in a review."""
        name = self.incoming or self.live
        label = "unknown" if name is None else name.subject_name
        return f"{self.kind} {label} ({self.subject_key}) under {self.programme}"

    def to_row(self) -> dict[str, Any]:
        """Return the row form shown in the control tower and the evidence pack."""
        source = self.incoming or self.live
        return {
            "kind": str(self.kind),
            "list_id": self.identity[0],
            "subject_key": self.subject_key,
            "programme": self.programme,
            "subject_name": None if source is None else source.subject_name,
            "imo": None if source is None else source.imo,
            "reason": None if self.reason is None else str(self.reason),
        }


@dataclass(frozen=True, slots=True)
class RestatementPlan:
    """Everything one publication would change, before anything is applied."""

    list_id: ListId
    changes: tuple[PlannedChange, ...] = ()

    def of_kind(self, kind: ChangeKind) -> tuple[PlannedChange, ...]:
        """Return the changes of one kind."""
        return tuple(change for change in self.changes if change.kind is kind)

    def counts(self) -> dict[str, int]:
        """How many designations fall into each kind."""
        counts = {str(kind): 0 for kind in ChangeKind}
        for change in self.changes:
            counts[str(change.kind)] += 1
        return counts

    @property
    def changed(self) -> int:
        """How many designations this publication would actually change."""
        return sum(1 for change in self.changes if change.kind.changes_belief)

    @property
    def is_quiet(self) -> bool:
        """True when the publication says exactly what the ledger already believed.

        Worth naming: a list that has not changed for days is normal, and a pipeline that cannot
        tell "nothing changed" from "we failed to fetch it" has no way to raise the second.
        """
        return self.changed == 0

    def to_rows(self) -> list[dict[str, Any]]:
        """Return the plan in row form, in a deterministic order."""
        return [change.to_row() for change in sorted(self.changes, key=_order)]

    def describe(self) -> str:
        """A short human-readable summary for a review screen."""
        counts = self.counts()
        parts = [f"{counts[str(kind)]} {str(kind).lower()}" for kind in ChangeKind]
        return f"{self.list_id}: " + ", ".join(parts)


def _order(change: PlannedChange) -> tuple[str, str, str, str]:
    """Sort changes by kind, then by identity, so a plan reads the same every time."""
    return (str(change.kind), *change.identity)


def plan_changes(
    current: Mapping[Identity, SanctionsAssertion],
    assertions: Sequence[SanctionsAssertion],
    *,
    list_id: ListId,
    close_absent: bool = True,
) -> RestatementPlan:
    """Compare a publication with what is currently believed.

    Args:
        current: the ledger's current beliefs, keyed on identity. Only this list's beliefs are
            considered; anything else is ignored rather than delisted.
        assertions: everything the publication said.
        list_id: the list being published.
        close_absent: whether a subject missing from the publication counts as delisted. True for
            a whole-list publication, False for a partial feed.

    Returns:
        A plan with exactly one change per offered assertion, plus one per absent designation.
    """
    changes: list[PlannedChange] = []
    seen: set[Identity] = set()

    for assertion in assertions:
        identity = assertion.identity
        seen.add(identity)
        live = current.get(identity)
        if live is None:
            changes.append(
                PlannedChange(kind=ChangeKind.NEW, identity=identity, incoming=assertion)
            )
        elif live.substance() == assertion.substance():
            changes.append(
                PlannedChange(
                    kind=ChangeKind.UNCHANGED,
                    identity=identity,
                    incoming=assertion,
                    live=live,
                )
            )
        else:
            changes.append(
                PlannedChange(
                    kind=ChangeKind.AMENDED,
                    identity=identity,
                    incoming=assertion,
                    live=live,
                    reason=RestatementReason.AMENDMENT,
                )
            )

    if close_absent:
        for identity, live in current.items():
            if identity[0] != str(list_id) or identity in seen or not live.is_in_force:
                continue
            changes.append(
                PlannedChange(
                    kind=ChangeKind.DELISTED,
                    identity=identity,
                    live=live,
                    reason=RestatementReason.DELISTING,
                )
            )

    return RestatementPlan(list_id=list_id, changes=tuple(changes))
