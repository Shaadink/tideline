"""The audit trail: append-only, hash-chained, and able to prove it was not edited (feature M7).

An audit log that can be edited by whoever can edit the database is a log that proves nothing in
the one situation it exists for. So each entry here carries the hash of the entry before it, and
the hash covers the entry's own content: changing a past entry, deleting one, or inserting one
breaks the chain from that point on, and :func:`verify_chain` says exactly where.

This is tamper *evidence*, not tamper *proofing*. Anyone who can rewrite the table can rewrite the
chain as well, and the honest claim is narrower and still worth having: a single altered row, a
deleted row, or a row quietly back-dated cannot pass unnoticed, and the whole trail can be
re-hashed and compared against a digest that was exported at the time. The seal that an outside
party checks belongs to the evidence pack (M9), which signs a digest of this chain.

Nothing here interprets a case. It records what an actor did, in the words of the operation, with
the fields that operation changed - which is why an entry is written by the service in
``cases.py`` and never by a caller.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import iso
from tideline.workbench.models import Actor, WorkbenchError

#: The hash that precedes the first entry of a chain. A fixed, obviously-not-a-hash value, so a
#: chain's first entry is recognisable as a first entry rather than as one whose parent is lost.
GENESIS: Final[str] = "0" * 64


class AuditAction(StrEnum):
    """What was done. One value per operation the workbench offers, and no free text."""

    CASE_OPENED = "CASE_OPENED"
    CASE_ASSIGNED = "CASE_ASSIGNED"
    CASE_VIEWED = "CASE_VIEWED"
    ALERT_ADDED = "ALERT_ADDED"
    NOTE_ADDED = "NOTE_ADDED"
    ATTACHMENT_ADDED = "ATTACHMENT_ADDED"
    SCORE_ATTACHED = "SCORE_ATTACHED"
    PRIORITY_CHANGED = "PRIORITY_CHANGED"
    INFO_REQUESTED = "INFO_REQUESTED"
    INFO_RECEIVED = "INFO_RECEIVED"
    OUTCOME_PROPOSED = "OUTCOME_PROPOSED"
    OUTCOME_APPROVED = "OUTCOME_APPROVED"
    OUTCOME_REJECTED = "OUTCOME_REJECTED"
    CASE_REOPENED = "CASE_REOPENED"
    CASE_SHARED = "CASE_SHARED"
    SHARE_REVOKED = "SHARE_REVOKED"
    EVIDENCE_EXPORTED = "EVIDENCE_EXPORTED"


class AuditError(WorkbenchError):
    """The audit trail was asked to do something that would make it stop being one."""

    code = "audit_error"


def _canonical(payload: Mapping[str, Any]) -> str:
    """Return the canonical JSON of *payload*: sorted keys, no incidental whitespace."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """One thing that happened to one case.

    The hash covers everything except itself, including the previous hash, which is what links
    the entries into a chain rather than a pile.
    """

    seq: int
    case_id: str
    tenant_id: str
    at_ms: int
    actor_id: str
    actor_roles: tuple[str, ...]
    action: AuditAction
    detail: Mapping[str, Any] = field(default_factory=dict)
    prev_hash: str = GENESIS
    entry_hash: str = ""

    def __post_init__(self) -> None:
        """Compute the hash if it was not supplied, and check it if it was.

        Raises:
            AuditError: if a supplied hash does not match the content, which means the entry was
                altered after it was written.
        """
        computed = self.compute_hash()
        if not self.entry_hash:
            object.__setattr__(self, "entry_hash", computed)
        elif self.entry_hash != computed:
            raise AuditError(
                "audit entry does not match its own hash",
                case_id=self.case_id,
                seq=self.seq,
                stored=self.entry_hash,
                computed=computed,
            )

    def content(self) -> dict[str, Any]:
        """Return everything the hash covers."""
        return {
            "seq": self.seq,
            "case_id": self.case_id,
            "tenant_id": self.tenant_id,
            "at_ms": self.at_ms,
            "actor_id": self.actor_id,
            "actor_roles": list(self.actor_roles),
            "action": self.action.value,
            "detail": dict(self.detail),
            "prev_hash": self.prev_hash,
        }

    def compute_hash(self) -> str:
        """Return the hash this entry's content implies."""
        return sha256_hex(_canonical(self.content()).encode())

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which is what is stored and what is exported."""
        row = self.content()
        row["at"] = iso(self.at_ms)
        row["entry_hash"] = self.entry_hash
        return row


@dataclass(frozen=True, slots=True)
class ChainBreak:
    """Where a chain stopped being a chain, and how."""

    seq: int
    reason: str
    expected: str = ""
    found: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "seq": self.seq,
            "reason": self.reason,
            "expected": self.expected,
            "found": self.found,
        }


@dataclass(frozen=True, slots=True)
class ChainVerdict:
    """What verification found. Falsy when the chain is broken, so callers can assert on it."""

    entries: int
    head: str
    breaks: tuple[ChainBreak, ...] = ()

    @property
    def intact(self) -> bool:
        """True when the chain holds from the genesis hash to the head."""
        return not self.breaks

    def __bool__(self) -> bool:
        """True when intact, so ``assert verify_chain(...)`` reads as intended."""
        return self.intact

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which goes in a proof receipt."""
        return {
            "entries": self.entries,
            "head": self.head,
            "intact": self.intact,
            "breaks": [item.to_row() for item in self.breaks],
        }


def verify_chain(entries: Sequence[AuditEntry]) -> ChainVerdict:
    """Check a case's audit trail end to end.

    Four ways a trail can lie are checked: an entry whose hash does not match its content, an
    entry whose ``prev_hash`` is not the previous entry's hash, a sequence number that is not the
    next one, and a timestamp that moves backwards. The last of those is not cryptographic and is
    checked anyway, because a back-dated entry with a correct hash is still a false account of
    when somebody decided something.
    """
    breaks: list[ChainBreak] = []
    previous = GENESIS
    expected_seq = 1
    last_at = -1
    for entry in entries:
        computed = entry.compute_hash()
        if entry.entry_hash != computed:
            breaks.append(
                ChainBreak(
                    seq=entry.seq,
                    reason="content does not match its hash",
                    expected=computed,
                    found=entry.entry_hash,
                )
            )
        if entry.prev_hash != previous:
            breaks.append(
                ChainBreak(
                    seq=entry.seq,
                    reason="previous hash does not match the entry before it",
                    expected=previous,
                    found=entry.prev_hash,
                )
            )
        if entry.seq != expected_seq:
            breaks.append(
                ChainBreak(
                    seq=entry.seq,
                    reason="sequence number is not the next one",
                    expected=str(expected_seq),
                    found=str(entry.seq),
                )
            )
        if entry.at_ms < last_at:
            breaks.append(
                ChainBreak(
                    seq=entry.seq,
                    reason="entry is dated before the entry above it",
                    expected=f">= {last_at}",
                    found=str(entry.at_ms),
                )
            )
        previous = entry.entry_hash
        expected_seq = entry.seq + 1
        last_at = max(last_at, entry.at_ms)
    return ChainVerdict(entries=len(entries), head=previous, breaks=tuple(breaks))


class AuditTrail:
    """A case's trail, in memory, append-only.

    The only mutation is :meth:`append`. There is no update and no delete, not because the
    storage cannot do it but because this class is the one place that would have to offer it.
    """

    __slots__ = ("_entries",)

    def __init__(self, entries: Iterable[AuditEntry] = ()) -> None:
        """Start a trail, optionally from entries already stored."""
        self._entries: list[AuditEntry] = list(entries)
        verdict = verify_chain(self._entries)
        if not verdict.intact:
            raise AuditError(
                "refusing to load a broken audit trail",
                breaks=[item.to_row() for item in verdict.breaks],
            )

    @property
    def entries(self) -> tuple[AuditEntry, ...]:
        """Every entry, oldest first."""
        return tuple(self._entries)

    @property
    def head(self) -> str:
        """The hash of the newest entry, or the genesis hash when there is none."""
        return self._entries[-1].entry_hash if self._entries else GENESIS

    def __len__(self) -> int:
        """How many entries."""
        return len(self._entries)

    def append(
        self,
        *,
        case_id: str,
        tenant_id: str,
        at_ms: int,
        actor: Actor,
        action: AuditAction,
        detail: Mapping[str, Any] | None = None,
    ) -> AuditEntry:
        """Add an entry and return it.

        Raises:
            AuditError: if the entry would be dated before the newest one. Clock skew between
                two writers is a real thing and a trail that reorders itself is not a trail;
                the caller passes one clock's time, and this is where that is enforced.
        """
        if self._entries and at_ms < self._entries[-1].at_ms:
            raise AuditError(
                "an audit entry cannot be dated before the entry above it",
                case_id=case_id,
                at_ms=at_ms,
                newest_at_ms=self._entries[-1].at_ms,
            )
        entry = AuditEntry(
            seq=len(self._entries) + 1,
            case_id=case_id,
            tenant_id=tenant_id,
            at_ms=at_ms,
            actor_id=actor.actor_id,
            actor_roles=tuple(sorted(role.value for role in actor.roles)),
            action=action,
            detail=dict(detail or {}),
            prev_hash=self.head,
        )
        self._entries.append(entry)
        return entry

    def verify(self) -> ChainVerdict:
        """Check the trail end to end."""
        return verify_chain(self._entries)

    def digest(self) -> str:
        """Return one hash that stands for the whole trail.

        What an evidence pack signs, and what a customer can keep to show later that the trail
        they were given is the trail that existed then.
        """
        return sha256_hex(_canonical({"entries": len(self._entries), "head": self.head}).encode())

    def for_action(self, action: AuditAction) -> tuple[AuditEntry, ...]:
        """Every entry for one action, oldest first."""
        return tuple(entry for entry in self._entries if entry.action is action)

    def to_rows(self) -> list[dict[str, Any]]:
        """Return the row form of the whole trail."""
        return [entry.to_row() for entry in self._entries]
