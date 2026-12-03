"""The bitemporal sanctions ledger (feature M4, architecture rule 2).

Two independent time axes, and the discipline that nothing is ever updated in place:

* **Valid time** - ``valid_from_ms`` to ``valid_to_ms`` - is when the designation was true *in the
  world*, according to the publisher. A delisting ends valid time.
* **System time** - ``system_from_ms`` to ``system_to_ms`` - is when TIDELINE *believed* it. A
  correction ends system time on the old row and opens a new one. The old row stays, for ever,
  because the whole point is to be able to reproduce the answer we gave before we knew better.

Both intervals are half-open ``[from, to)`` and both end at the sentinel ``9999-12-31`` while
open. Half-open is what makes adjacency unambiguous: a row ending at T and the next starting at T
cover T exactly once, so the continuity proof can be an equality rather than a tolerance.

The operation that matters is :meth:`BitemporalLedger.ingest`, which takes everything one
publication said about a list and works out, per subject and programme, what changed:

* a designation we had not seen becomes a new current row;
* a designation whose substance is unchanged is left alone - no new version, no churn;
* a designation whose substance changed closes the old belief and opens a new one, carrying
  ``restates_assertion_id`` so the trail is explicit;
* a designation that was in the last publication and is **absent** from this one is treated as a
  delisting: system time closes and valid time is ended at the publication date. Absence is
  meaningful here precisely because a sanctions list is published whole - unlike a detection
  window, where absence means the evidence moved (D-054).

Nothing here reaches a database. The ledger is a pure in-memory structure over immutable rows;
DuckDB and Delta are storage for it, and the query layer in ``ledger/queries.py`` runs the same
questions against either.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tideline.common.errors import ProofFailure, TidelineError
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.restatement import ChangeKind, Identity, RestatementPlan, plan_changes
from tideline.reference.sanctions.models import (
    ListId,
    RestatementReason,
    SanctionsAssertion,
    sort_assertions,
)


class LedgerConflict(TidelineError):
    """An ingest would have made the ledger contradict itself."""

    code = "ledger_conflict"


@dataclass(frozen=True, slots=True)
class IngestReceipt:
    """What one publication did to the ledger. Every assertion falls into exactly one count."""

    list_id: ListId
    snapshot_hash: str
    system_ts_ms: int
    offered: int = 0
    inserted: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()
    restated: tuple[str, ...] = ()
    delisted: tuple[str, ...] = ()

    @property
    def accounted(self) -> int:
        """How many offered assertions reached an outcome."""
        return len(self.inserted) + len(self.unchanged) + len(self.restated)

    @property
    def unaccounted(self) -> int:
        """Offered assertions with no outcome. Must always be zero."""
        return self.offered - self.accounted

    @property
    def changed(self) -> int:
        """How many beliefs this publication actually changed."""
        return len(self.inserted) + len(self.restated) + len(self.delisted)

    def assert_conserved(self) -> None:
        """Check every offered assertion reached exactly one outcome.

        Raises:
            ProofFailure: if an assertion was neither inserted, left unchanged nor restated.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "the ledger did not account for every assertion",
                list_id=str(self.list_id),
                offered=self.offered,
                accounted=self.accounted,
                unaccounted=self.unaccounted,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "list_id": str(self.list_id),
            "snapshot_hash": self.snapshot_hash,
            "system_ts_ms": self.system_ts_ms,
            "offered": self.offered,
            "inserted": len(self.inserted),
            "unchanged": len(self.unchanged),
            "restated": len(self.restated),
            "delisted": len(self.delisted),
            "changed": self.changed,
            "unaccounted": self.unaccounted,
        }


@dataclass(frozen=True, slots=True)
class Designation:
    """One subject's designation under one programme, as the ledger holds it now."""

    assertion: SanctionsAssertion

    @property
    def identity(self) -> tuple[str, str, str]:
        """The grain: list, subject, programme."""
        return self.assertion.identity

    @property
    def is_in_force(self) -> bool:
        """True while the designation has no end in valid time."""
        return self.assertion.is_in_force


class BitemporalLedger:
    """Every assertion ever believed, and the rules for changing a belief.

    Append-only: :meth:`rows` returns the whole history, and no method ever mutates a stored row.
    A correction is a new row plus a closed copy of the old one, which is the only way to answer
    "what did we know at system time S" after the answer has changed.
    """

    __slots__ = ("_rows",)

    def __init__(self, rows: Iterable[SanctionsAssertion] = ()) -> None:
        """Create a ledger, optionally restoring stored rows."""
        self._rows: list[SanctionsAssertion] = list(rows)

    def __len__(self) -> int:
        """How many rows the ledger holds, open and closed."""
        return len(self._rows)

    def rows(self) -> tuple[SanctionsAssertion, ...]:
        """Every row ever written, in a deterministic order."""
        return sort_assertions(self._rows)

    def current(self) -> tuple[SanctionsAssertion, ...]:
        """The rows TIDELINE currently believes, whatever their valid time."""
        return sort_assertions([row for row in self._rows if row.is_current_belief])

    def current_for(self, identity: tuple[str, str, str]) -> SanctionsAssertion | None:
        """Return the current belief about one list, subject and programme, if any."""
        for row in self._rows:
            if row.is_current_belief and row.identity == identity:
                return row
        return None

    def in_force(self, *, at_ms: int) -> tuple[SanctionsAssertion, ...]:
        """The designations currently believed to have been in force at a valid time."""
        return sort_assertions(
            [
                row
                for row in self._rows
                if row.is_current_belief and row.valid_from_ms <= at_ms < row.valid_to_ms
            ]
        )

    # --- ingest ---------------------------------------------------------------------------

    def ingest(
        self,
        assertions: Sequence[SanctionsAssertion],
        *,
        system_ts_ms: int,
        close_absent: bool = True,
        list_id: ListId | None = None,
        snapshot_hash: str = "",
    ) -> IngestReceipt:
        """Apply one publication to the ledger.

        Args:
            assertions: everything the publication said, already parsed.
            system_ts_ms: when TIDELINE learned it. Must not precede a belief already held, or
                the ledger would record that it knew something before it did.
            close_absent: treat a subject that has dropped out of the publication as delisted.
                True for a whole-list publication, which is how all five lists are published;
                False for a partial feed, where absence says nothing.
            list_id: the list being published; inferred from the assertions when they are not
                empty, and required when they are, because an empty publication still delists.
            snapshot_hash: the publication's digest, recorded on the receipt.

        Returns:
            A receipt accounting for every assertion offered.

        Raises:
            LedgerConflict: if the publication mixes lists, or moves system time backwards.
        """
        lists = {row.list_id for row in assertions}
        if len(lists) > 1:
            raise LedgerConflict(
                "one publication cannot carry two lists", lists=sorted(str(item) for item in lists)
            )
        resolved_list = next(iter(lists), list_id)
        if resolved_list is None:
            raise LedgerConflict("an empty publication must name its list")
        if list_id is not None and resolved_list is not list_id:
            raise LedgerConflict(
                "assertions do not belong to the list named",
                expected=str(list_id),
                got=str(resolved_list),
            )
        self._check_forward(resolved_list, system_ts_ms)

        plan = plan_changes(
            self.beliefs(),
            assertions,
            list_id=resolved_list,
            close_absent=close_absent,
        )

        inserted: list[str] = []
        unchanged: list[str] = []
        restated: list[str] = []
        delisted: list[str] = []

        for change in plan.changes:
            match change.kind:
                case ChangeKind.NEW if change.incoming is not None:
                    self._rows.append(_at(change.incoming, system_from_ms=system_ts_ms))
                    inserted.append(change.incoming.assertion_id)
                case ChangeKind.UNCHANGED if change.live is not None:
                    # The publisher said the same thing again. Versioning that would fill the
                    # ledger with rows that assert nothing new and make "what changed"
                    # unanswerable.
                    unchanged.append(change.live.assertion_id)
                case ChangeKind.AMENDED if change.incoming is not None and change.live is not None:
                    self._close(change.live, system_to_ms=system_ts_ms)
                    self._rows.append(
                        _at(
                            change.incoming,
                            system_from_ms=system_ts_ms,
                            restates=change.live.assertion_id,
                            reason=change.reason or RestatementReason.AMENDMENT,
                        )
                    )
                    restated.append(change.incoming.assertion_id)
                case ChangeKind.DELISTED if change.live is not None:
                    self.delist(change.identity, system_ts_ms=system_ts_ms)
                    delisted.append(change.live.assertion_id)
                case _:  # pragma: no cover - a change kind with no subject cannot be built
                    raise LedgerConflict(
                        "a planned change carried no assertion", kind=str(change.kind)
                    )

        receipt = IngestReceipt(
            list_id=resolved_list,
            snapshot_hash=snapshot_hash,
            system_ts_ms=system_ts_ms,
            offered=len(assertions),
            inserted=tuple(inserted),
            unchanged=tuple(unchanged),
            restated=tuple(restated),
            delisted=tuple(delisted),
        )
        receipt.assert_conserved()
        return receipt

    def plan(
        self,
        assertions: Sequence[SanctionsAssertion],
        *,
        list_id: ListId,
        close_absent: bool = True,
    ) -> RestatementPlan:
        """Return what a publication would change, without changing anything.

        The reviewable form of :meth:`ingest`: a desk can read the plan, and the oracle can
        recompute it, before the ledger moves.
        """
        return plan_changes(self.beliefs(), assertions, list_id=list_id, close_absent=close_absent)

    def beliefs(self) -> dict[Identity, SanctionsAssertion]:
        """The current belief for every identity the ledger holds."""
        return {row.identity: row for row in self._rows if row.is_current_belief}

    def restate(
        self,
        assertion: SanctionsAssertion,
        *,
        system_ts_ms: int,
        reason: RestatementReason,
    ) -> SanctionsAssertion:
        """Correct one belief explicitly, outside an ingest.

        Used when the correction comes from somewhere other than a publication: an analyst, a
        publisher's erratum, an ingest bug found after the fact.

        Raises:
            LedgerConflict: if there is nothing to correct, or system time would move backwards.
        """
        live = self.current_for(assertion.identity)
        if live is None:
            raise LedgerConflict("nothing to restate", identity=list(assertion.identity))
        self._check_forward(assertion.list_id, system_ts_ms)
        self._close(live, system_to_ms=system_ts_ms)
        corrected = _at(
            assertion,
            system_from_ms=system_ts_ms,
            restates=live.assertion_id,
            reason=reason,
        )
        self._rows.append(corrected)
        return corrected

    def delist(
        self,
        identity: tuple[str, str, str],
        *,
        system_ts_ms: int,
        valid_to_ms: int | None = None,
        reason: RestatementReason = RestatementReason.DELISTING,
    ) -> SanctionsAssertion:
        """End a designation in valid time, keeping every belief that preceded it.

        The delisted row is a *new* row: valid time now has an end, system time starts now, and
        the old belief is closed. Asking the ledger what it believed yesterday still returns the
        designation in force, which is the whole point.

        Raises:
            LedgerConflict: if the designation is not currently believed to be in force.
        """
        live = self.current_for(identity)
        if live is None:
            raise LedgerConflict("nothing to delist", identity=list(identity))
        ended_at = system_ts_ms if valid_to_ms is None else valid_to_ms
        if ended_at <= live.valid_from_ms:
            raise LedgerConflict(
                "a delisting cannot precede the listing it ends",
                identity=list(identity),
                valid_from_ms=live.valid_from_ms,
                valid_to_ms=ended_at,
            )
        self._check_forward(live.list_id, system_ts_ms)
        self._close(live, system_to_ms=system_ts_ms)
        closed = live.model_copy(
            update={
                "valid_to_ms": ended_at,
                "system_from_ms": system_ts_ms,
                "system_to_ms": SENTINEL_END_MS,
                "restates_assertion_id": live.assertion_id,
                "restatement_reason": reason,
            }
        )
        self._rows.append(closed)
        return closed

    # --- internals ------------------------------------------------------------------------

    def _close(self, row: SanctionsAssertion, *, system_to_ms: int) -> None:
        """Replace a live row with a copy whose system time has ended."""
        for index, stored in enumerate(self._rows):
            if stored is row or (
                stored.assertion_id == row.assertion_id
                and stored.system_from_ms == row.system_from_ms
                and stored.is_current_belief
            ):
                self._rows[index] = row.model_copy(update={"system_to_ms": system_to_ms})
                return
        raise LedgerConflict("tried to close a row the ledger does not hold")

    def _check_forward(self, list_id: ListId, system_ts_ms: int) -> None:
        """Refuse a belief dated before one already recorded for this list."""
        latest = max(
            (row.system_from_ms for row in self._rows if row.list_id is list_id),
            default=None,
        )
        if latest is not None and system_ts_ms < latest:
            raise LedgerConflict(
                "system time cannot move backwards",
                list_id=str(list_id),
                latest_known_ms=latest,
                offered_ms=system_ts_ms,
            )


def _at(
    assertion: SanctionsAssertion,
    *,
    system_from_ms: int,
    restates: str | None = None,
    reason: RestatementReason | None = None,
) -> SanctionsAssertion:
    """Return the assertion as the ledger will store it, stamped with its system time."""
    update: dict[str, Any] = {
        "system_from_ms": system_from_ms,
        "system_to_ms": SENTINEL_END_MS,
    }
    if restates is not None:
        update["restates_assertion_id"] = restates
        update["restatement_reason"] = reason
    return assertion.model_copy(update=update)


@dataclass(frozen=True, slots=True)
class LedgerSnapshotRow:
    """One row of a materialised ledger snapshot, for storage or for the oracle."""

    assertion: SanctionsAssertion
    extra: Mapping[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        """Return the storage row form."""
        return {**self.assertion.to_row(), **dict(self.extra)}


def ledger_rows(ledger: BitemporalLedger) -> list[dict[str, Any]]:
    """Return every row of a ledger in storage form, ready for DuckDB or Delta."""
    return [row.to_row() for row in ledger.rows()]
