"""The continuity proof, on both time axes (feature M4).

A bitemporal ledger that is merely append-only can still be wrong. The properties that make its
answers trustworthy are stronger, and this module checks all of them over the whole ledger:

1. **System time partitions.** For one list, subject and programme, the system-time intervals must
   tile the line from the first belief onwards with no gap and no overlap. A gap is a moment where
   the ledger would answer "we believed nothing", which is false - we believed the previous thing.
   An overlap is a moment with two simultaneous beliefs, where query (a) would return both.
2. **Exactly one open belief.** At most one row per identity may have an open system time. Two
   would make "what do we currently believe" ambiguous.
3. **Valid time never runs backwards**, and within one belief a designation's validity is a single
   interval - a list cannot assert that a subject was designated, then not, then designated again
   in one statement.
4. **Every restatement is anchored.** A row that restates another must name a row the ledger
   holds, and the old belief must close exactly when the new one opens: not a millisecond before,
   which would leave a gap, and not after, which would overlap.

Each violation is reported with the identity and the two rows involved, because "the ledger is
inconsistent" is not something anyone can act on.

The proof is deliberately independent of :mod:`tideline.ledger.bitemporal`: it reads rows, not the
class that wrote them, so a ledger restored from storage - or written by Spark on Databricks - is
checked by exactly the same code.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from typing import Any

from tideline.common.errors import ProofFailure
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.reference.sanctions.models import SanctionsAssertion

#: The grain continuity is proved at.
Identity = tuple[str, str, str]


class ViolationKind(StrEnum):
    """What kind of continuity failure was found."""

    SYSTEM_GAP = "SYSTEM_GAP"
    SYSTEM_OVERLAP = "SYSTEM_OVERLAP"
    MULTIPLE_OPEN = "MULTIPLE_OPEN"
    VALID_BACKWARDS = "VALID_BACKWARDS"
    VALID_OVERLAP = "VALID_OVERLAP"
    DANGLING_RESTATEMENT = "DANGLING_RESTATEMENT"
    RESTATEMENT_NOT_ADJACENT = "RESTATEMENT_NOT_ADJACENT"


@dataclass(frozen=True, slots=True)
class Violation:
    """One continuity failure, with enough detail to fix it."""

    kind: ViolationKind
    identity: Identity
    detail: str
    first_assertion_id: str | None = None
    second_assertion_id: str | None = None

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in proof receipts."""
        return {
            "kind": str(self.kind),
            "list_id": self.identity[0],
            "subject_key": self.identity[1],
            "programme": self.identity[2],
            "detail": self.detail,
            "first_assertion_id": self.first_assertion_id,
            "second_assertion_id": self.second_assertion_id,
        }


@dataclass(frozen=True, slots=True)
class ContinuityReport:
    """What the proof found."""

    rows_checked: int
    identities: int
    violations: tuple[Violation, ...] = ()

    @property
    def is_continuous(self) -> bool:
        """True when both axes are sound."""
        return not self.violations

    def of_kind(self, kind: ViolationKind) -> tuple[Violation, ...]:
        """Return the violations of one kind."""
        return tuple(item for item in self.violations if item.kind is kind)

    def assert_continuous(self) -> None:
        """Raise if the ledger is not continuous on both axes.

        Raises:
            ProofFailure: naming the first few violations. A ledger that fails this cannot answer
                "what did we know at time S" with one row, so every answer derived from it is
                suspect.
        """
        if self.violations:
            raise ProofFailure(
                "the sanctions ledger is not continuous",
                rows_checked=self.rows_checked,
                violations=len(self.violations),
                first=[item.to_row() for item in self.violations[:5]],
            )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "rows_checked": self.rows_checked,
            "identities": self.identities,
            "violations": len(self.violations),
            "continuous": self.is_continuous,
        }


def by_identity(
    rows: Sequence[SanctionsAssertion],
) -> dict[Identity, list[SanctionsAssertion]]:
    """Group rows by list, subject and programme, each group in system-time order."""
    groups: dict[Identity, list[SanctionsAssertion]] = {}
    for row in rows:
        groups.setdefault(row.identity, []).append(row)
    for group in groups.values():
        group.sort(key=lambda item: (item.system_from_ms, item.system_to_ms, item.assertion_id))
    return groups


def check_continuity(rows: Sequence[SanctionsAssertion]) -> ContinuityReport:
    """Check every continuity property over a whole ledger."""
    groups = by_identity(rows)
    known = {row.assertion_id for row in rows}
    violations: list[Violation] = []

    for identity, group in sorted(groups.items()):
        violations.extend(_check_system_axis(identity, group))
        violations.extend(_check_valid_axis(identity, group))
        violations.extend(_check_restatements(identity, group, known=known))

    return ContinuityReport(
        rows_checked=len(rows), identities=len(groups), violations=tuple(violations)
    )


def _check_system_axis(identity: Identity, group: Sequence[SanctionsAssertion]) -> list[Violation]:
    """Check the beliefs about one identity tile system time exactly once."""
    violations: list[Violation] = []
    open_rows = [row for row in group if row.system_to_ms == SENTINEL_END_MS]
    if len(open_rows) > 1:
        violations.append(
            Violation(
                kind=ViolationKind.MULTIPLE_OPEN,
                identity=identity,
                detail=f"{len(open_rows)} beliefs are open at once",
                first_assertion_id=open_rows[0].assertion_id,
                second_assertion_id=open_rows[1].assertion_id,
            )
        )
    for previous, following in pairwise(group):
        if following.system_from_ms < previous.system_to_ms:
            violations.append(
                Violation(
                    kind=ViolationKind.SYSTEM_OVERLAP,
                    identity=identity,
                    detail=(
                        f"belief from {following.system_from_ms} starts before the previous one "
                        f"ends at {previous.system_to_ms}"
                    ),
                    first_assertion_id=previous.assertion_id,
                    second_assertion_id=following.assertion_id,
                )
            )
        elif following.system_from_ms > previous.system_to_ms:
            violations.append(
                Violation(
                    kind=ViolationKind.SYSTEM_GAP,
                    identity=identity,
                    detail=(
                        f"nothing is believed between {previous.system_to_ms} and "
                        f"{following.system_from_ms}"
                    ),
                    first_assertion_id=previous.assertion_id,
                    second_assertion_id=following.assertion_id,
                )
            )
    return violations


def _check_valid_axis(identity: Identity, group: Sequence[SanctionsAssertion]) -> list[Violation]:
    """Check each belief states one forward-running validity interval."""
    violations: list[Violation] = []
    for row in group:
        if row.valid_to_ms <= row.valid_from_ms:
            violations.append(
                Violation(
                    kind=ViolationKind.VALID_BACKWARDS,
                    identity=identity,
                    detail=f"valid time runs {row.valid_from_ms} to {row.valid_to_ms}",
                    first_assertion_id=row.assertion_id,
                )
            )
    # Two rows believed at the same instant must not both claim the same validity moment.
    for first, second in _simultaneous_pairs(group):
        if first.valid_from_ms < second.valid_to_ms and second.valid_from_ms < first.valid_to_ms:
            violations.append(
                Violation(
                    kind=ViolationKind.VALID_OVERLAP,
                    identity=identity,
                    detail="two simultaneous beliefs cover the same valid time",
                    first_assertion_id=first.assertion_id,
                    second_assertion_id=second.assertion_id,
                )
            )
    return violations


def _simultaneous_pairs(
    group: Sequence[SanctionsAssertion],
) -> list[tuple[SanctionsAssertion, SanctionsAssertion]]:
    """Return pairs of rows whose system-time intervals overlap."""
    pairs: list[tuple[SanctionsAssertion, SanctionsAssertion]] = []
    for index, first in enumerate(group):
        for second in group[index + 1 :]:
            if (
                first.system_from_ms < second.system_to_ms
                and second.system_from_ms < first.system_to_ms
            ):
                pairs.append((first, second))
    return pairs


def _check_restatements(
    identity: Identity,
    group: Sequence[SanctionsAssertion],
    *,
    known: set[str],
) -> list[Violation]:
    """Check every restatement names a row that exists and closes exactly when it opens.

    A row's place in the ledger is ``(assertion_id, system_from_ms)``: the assertion id names the
    *published fact*, and the system time names which belief about it. Two beliefs therefore share
    an id whenever the fact did not change but our statement of it did - a delisting is exactly
    that - so adjacency is checked between beliefs, not by id alone.
    """
    violations: list[Violation] = []
    for row in group:
        target_id = row.restates_assertion_id
        if target_id is None:
            continue
        if target_id not in known:
            violations.append(
                Violation(
                    kind=ViolationKind.DANGLING_RESTATEMENT,
                    identity=identity,
                    detail=f"restates {target_id}, which the ledger does not hold",
                    first_assertion_id=row.assertion_id,
                    second_assertion_id=target_id,
                )
            )
            continue
        candidates = [item for item in group if item.assertion_id == target_id and item is not row]
        if not candidates:
            # The restated belief belongs to another identity: a subject that moved programme is
            # a new identity, and adjacency within this group says nothing about it.
            continue
        if not any(item.system_to_ms == row.system_from_ms for item in candidates):
            closed_at = sorted(item.system_to_ms for item in candidates)
            violations.append(
                Violation(
                    kind=ViolationKind.RESTATEMENT_NOT_ADJACENT,
                    identity=identity,
                    detail=(
                        f"the restated belief closes at {closed_at} but the new one opens at "
                        f"{row.system_from_ms}"
                    ),
                    first_assertion_id=target_id,
                    second_assertion_id=row.assertion_id,
                )
            )
    return violations
