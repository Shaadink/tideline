"""Applying late and revised data to published effects, as versions rather than edits.

Late data is not an error; it is the normal condition of a maritime feed. A position can arrive
hours after the moment it describes, by which time the window it belongs to has been emitted and a
finding may already be on an analyst's screen. Architecture rule 2 forbids overwriting it, so a
correction is a **new version of the same identity**, applied through the versioned MERGE in
``streaming/sinks.py``.

Three things follow, and each is a method here:

* **Revision** (:meth:`LateCorrector.revise`) — the finding still stands but its content has
  changed: a dark gap turns out to have been shorter than published because a position arrived
  inside it. The new version supersedes the old; both remain readable.
* **Retraction** (:meth:`LateCorrector.retract`) — the finding should not have been published at
  all. A retraction is itself a version, carrying ``retracted = True``, never a deletion. An
  analyst who acted on the original must be able to see that it was withdrawn and when.
* **Restatement** (:meth:`LateCorrector.restate`) — the finding is replaced wholesale because its
  inputs were restated, typically after a sanctions list publishes a correction to its own past.

Every correction is written to an append-only, hash-chained log. The chain is the point: a
correction trail that can be edited is not a correction trail, and the bitemporal question "what
did we know at system time S" has no honest answer if the record of what changed can itself be
changed. :meth:`CorrectionLog.verify` recomputes the chain and names the first row that does not
match.

Nothing here reads a clock. System times are supplied by an injected :class:`~tideline.common
.timeutil.Clock`, so a replay reproduces the same system times rather than stamping today's date
onto last week's decisions.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import orjson

from tideline.common.errors import LedgerError, ProofFailure
from tideline.common.hashing import digest_of_mapping, hash_chain, verify_hash_chain
from tideline.common.timeutil import Clock, SystemClock
from tideline.streaming.sinks import Effect, InMemoryVersionedSink, MergeReceipt

#: Version of the correction row layout.
CORRECTION_SCHEMA_VERSION: Final[int] = 1

#: Hash used as the predecessor of the first row in a chain.
GENESIS_HASH: Final[str] = "0" * 64


class CorrectionReason(StrEnum):
    """Why an effect was corrected.

    The reason is part of the audit record, not a log message: a regulator asking why a published
    finding changed is entitled to a machine-readable answer.
    """

    LATE_ARRIVAL = "LATE_ARRIVAL"
    RESTATEMENT = "RESTATEMENT"
    RETRACTION = "RETRACTION"
    DEDUP_RESOLUTION = "DEDUP_RESOLUTION"
    RULE_CHANGE = "RULE_CHANGE"

    @property
    def withdraws(self) -> bool:
        """True for the reason that removes a finding rather than altering it."""
        return self is CorrectionReason.RETRACTION


@dataclass(frozen=True, slots=True)
class Correction:
    """One recorded change to a published effect."""

    effect_id: str
    code: str
    subject_key: str
    from_version: int | None
    to_version: int
    reason: CorrectionReason
    event_ts_ms: int
    system_ts_ms: int
    from_digest: str | None
    to_digest: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_first_statement(self) -> bool:
        """True when nothing had been published for this identity before."""
        return self.from_version is None

    @property
    def changed_content(self) -> bool:
        """True when the new version says something different from the old one.

        Compares substance, not stored rows: a re-derivation that produced the same finding at a
        new version number has changed nothing, and reporting it as a content change would make
        every routine re-run look like a revision.
        """
        return self.from_digest != self.to_digest

    def to_row(self) -> dict[str, Any]:
        """Return the canonical, chainable content of this correction."""
        return {
            "effect_id": self.effect_id,
            "code": self.code,
            "subject_key": self.subject_key,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "reason": str(self.reason),
            "event_ts_ms": self.event_ts_ms,
            "system_ts_ms": self.system_ts_ms,
            "from_digest": self.from_digest,
            "to_digest": self.to_digest,
            "detail": dict(self.detail),
            "correction_schema_version": CORRECTION_SCHEMA_VERSION,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Correction:
        """Rebuild a correction from its row form."""
        from_version = row.get("from_version")
        detail = row.get("detail")
        return cls(
            effect_id=str(row["effect_id"]),
            code=str(row["code"]),
            subject_key=str(row["subject_key"]),
            from_version=None if from_version is None else int(from_version),
            to_version=int(row["to_version"]),
            reason=CorrectionReason(str(row["reason"])),
            event_ts_ms=int(row["event_ts_ms"]),
            system_ts_ms=int(row["system_ts_ms"]),
            from_digest=None if row.get("from_digest") is None else str(row["from_digest"]),
            to_digest=str(row["to_digest"]),
            detail=dict(detail) if isinstance(detail, Mapping) else {},
        )


class CorrectionLog:
    """An append-only, hash-chained record of every correction.

    Each entry stores the previous entry's hash, so removing or altering an entry anywhere in the
    chain is detectable by recomputation. Optionally persisted to a file; in memory otherwise,
    which is what the chaos scenarios use.
    """

    __slots__ = ("_entries", "_path")

    def __init__(self, path: Path | None = None) -> None:
        """Create a log, loading an existing file if one is given and present.

        Raises:
            LedgerError: if a stored line cannot be parsed. A skipped line would silently shorten
                the chain, and a chain that can be shortened proves nothing.
        """
        self._path = path
        self._entries: list[dict[str, Any]] = []
        if path is not None and path.is_file():
            with path.open("rb") as handle:
                for number, line in enumerate(handle, start=1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        self._entries.append(json.loads(stripped))
                    except ValueError as exc:
                        raise LedgerError(
                            "could not parse a correction log line",
                            path=str(path),
                            line=number,
                        ) from exc

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def path(self) -> Path | None:
        """Where the log is persisted, if anywhere."""
        return self._path

    @property
    def head(self) -> str | None:
        """The hash of the most recent entry, or None for an empty log."""
        if not self._entries:
            return None
        return str(self._entries[-1]["row_hash"])

    def append(self, correction: Correction) -> str:
        """Append a correction and return the new head hash."""
        payload = correction.to_row()
        previous = self.head
        row_hash = hash_chain(previous, payload)
        entry = {"prev_hash": previous, "row_hash": row_hash, "payload": payload}
        self._entries.append(entry)
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("ab") as handle:
                handle.write(orjson.dumps(entry, option=orjson.OPT_SORT_KEYS) + b"\n")
        return row_hash

    def entries(self) -> tuple[dict[str, Any], ...]:
        """Return the raw chain entries, oldest first."""
        return tuple(self._entries)

    def corrections(self) -> tuple[Correction, ...]:
        """Return the recorded corrections, oldest first."""
        return tuple(Correction.from_row(entry["payload"]) for entry in self._entries)

    def for_identity(self, effect_id: str, code: str) -> tuple[Correction, ...]:
        """Return the corrections recorded for one effect identity."""
        return tuple(
            correction
            for correction in self.corrections()
            if correction.effect_id == effect_id and correction.code == code
        )

    def verify(self) -> int:
        """Recompute the chain and return the number of entries checked.

        Raises:
            ProofFailure: naming the first entry that does not match its content or its
                predecessor.
        """
        try:
            return verify_hash_chain(self._entries)
        except ValueError as exc:
            raise ProofFailure(
                "the correction log has been altered", detail=str(exc), entries=len(self._entries)
            ) from exc

    def digest(self) -> str:
        """Return the head hash, or the genesis hash for an empty log."""
        return self.head or GENESIS_HASH


@dataclass(frozen=True, slots=True)
class CorrectionReceipt:
    """What one correction call did."""

    corrections: tuple[Correction, ...]
    merge: MergeReceipt
    log_head: str

    @property
    def applied(self) -> int:
        """How many corrections were recorded."""
        return len(self.corrections)

    @property
    def unchanged(self) -> tuple[Correction, ...]:
        """Corrections whose new version says exactly what the old one said."""
        return tuple(
            correction for correction in self.corrections if not correction.changed_content
        )


class LateCorrector:
    """Applies late and revised data to published effects, as new versions.

    Owns no state beyond the sink and the log it was given, so two correctors over the same sink
    behave as one — which matters because the late lane and the restatement path are different
    callers correcting the same effects.
    """

    __slots__ = ("_clock", "_log", "_sink")

    def __init__(
        self,
        sink: InMemoryVersionedSink,
        *,
        log: CorrectionLog | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Create a corrector over a sink.

        Args:
            sink: the versioned sink holding the published effects.
            log: the correction log; an in-memory one is created when omitted.
            clock: source of system time. Injected so a replay reproduces system times exactly.
        """
        self._sink = sink
        self._log = CorrectionLog() if log is None else log
        self._clock = SystemClock() if clock is None else clock

    @property
    def sink(self) -> InMemoryVersionedSink:
        """The sink being corrected."""
        return self._sink

    @property
    def log(self) -> CorrectionLog:
        """The correction log."""
        return self._log

    def publish(
        self,
        effects: Sequence[Effect],
        *,
        reason: CorrectionReason = CorrectionReason.LATE_ARRIVAL,
        detail: Mapping[str, Any] | None = None,
    ) -> CorrectionReceipt:
        """Publish or revise effects, assigning each the next version for its identity.

        The caller supplies effects at any version; this method restates them at the version the
        sink says comes next, so two callers correcting the same identity cannot collide on a
        version number. An effect whose content is identical to the live version is still recorded
        as a correction — with ``changed_content`` false — because "we re-derived this and it came
        out the same" is itself a useful statement, and suppressing it would leave a gap in the
        trail at exactly the moment someone asks whether a re-run changed anything.
        """
        return self._apply(effects, reason=reason, detail=detail, retracted=None)

    def revise(
        self,
        effects: Sequence[Effect],
        *,
        reason: CorrectionReason = CorrectionReason.LATE_ARRIVAL,
        detail: Mapping[str, Any] | None = None,
    ) -> CorrectionReceipt:
        """Revise effects that have already been published.

        Raises:
            LedgerError: if an identity has never been published. Revising nothing is a caller
                error, and quietly turning it into a first publication would hide it.
        """
        missing = [
            (effect.effect_id, effect.code)
            for effect in effects
            if self._sink.current_version(effect.effect_id, effect.code) is None
        ]
        if missing:
            raise LedgerError(
                "cannot revise an effect that was never published",
                identities=[list(identity) for identity in missing[:10]],
            )
        return self._apply(effects, reason=reason, detail=detail, retracted=None)

    def retract(
        self,
        effect_id: str,
        code: str,
        *,
        event_ts_ms: int | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> CorrectionReceipt:
        """Withdraw a published effect by publishing a retracted version of it.

        Raises:
            LedgerError: if the identity has never been published.
        """
        live = self._sink.current(effect_id, code)
        if live is None:
            raise LedgerError(
                "cannot retract an effect that was never published",
                effect_id=effect_id,
                effect_code=code,
            )
        tombstone = replace(
            live,
            event_ts_ms=live.event_ts_ms if event_ts_ms is None else event_ts_ms,
            retracted=True,
            superseded=False,
        )
        return self._apply(
            [tombstone], reason=CorrectionReason.RETRACTION, detail=detail, retracted=True
        )

    def restate(
        self,
        effects: Sequence[Effect],
        *,
        detail: Mapping[str, Any] | None = None,
    ) -> CorrectionReceipt:
        """Replace effects wholesale because their inputs were restated."""
        return self._apply(
            effects, reason=CorrectionReason.RESTATEMENT, detail=detail, retracted=None
        )

    def apply_late_rows(
        self,
        effects: Sequence[Effect],
        *,
        lateness_by_identity: Mapping[tuple[str, str], int] | None = None,
    ) -> CorrectionReceipt:
        """Apply effects derived from late rows, recording how late each one was.

        The lateness is carried into the correction detail so the control tower can show how far
        behind the watermark a correction originated, which is the difference between a feed that
        is merely slow and one that is broken.
        """
        detail: dict[str, Any] = {"source": "late_lane"}
        receipts: list[CorrectionReceipt] = []
        for effect in effects:
            per_effect = dict(detail)
            if lateness_by_identity is not None:
                lateness = lateness_by_identity.get(effect.identity)
                if lateness is not None:
                    per_effect["lateness_beyond_watermark_ms"] = lateness
            receipts.append(
                self._apply(
                    [effect],
                    reason=CorrectionReason.LATE_ARRIVAL,
                    detail=per_effect,
                    retracted=None,
                )
            )
        if not receipts:
            return CorrectionReceipt(
                corrections=(), merge=MergeReceipt(offered=0), log_head=self._log.digest()
            )
        return CorrectionReceipt(
            corrections=tuple(
                correction for receipt in receipts for correction in receipt.corrections
            ),
            merge=sum((receipt.merge for receipt in receipts[1:]), receipts[0].merge),
            log_head=self._log.digest(),
        )

    def verify(self) -> int:
        """Verify the correction log and the sink's duplicate-effect property together.

        Raises:
            ProofFailure: if the log has been altered or an identity has more than one live
                version.
        """
        checked = self._log.verify()
        self._sink.assert_no_duplicate_effects()
        return checked

    # --- internals ------------------------------------------------------------------------

    def _apply(
        self,
        effects: Sequence[Effect],
        *,
        reason: CorrectionReason,
        detail: Mapping[str, Any] | None,
        retracted: bool | None,
    ) -> CorrectionReceipt:
        """Version, merge and record a batch of effects."""
        system_ts_ms = self._clock.now_ms()
        prepared: list[Effect] = []
        corrections: list[Correction] = []

        for effect in effects:
            live = self._sink.current(effect.effect_id, effect.code)
            next_version = self._sink.next_version(effect.effect_id, effect.code)
            candidate = replace(
                effect,
                version=next_version,
                system_ts_ms=system_ts_ms,
                superseded=False,
                retracted=effect.retracted if retracted is None else retracted,
            )
            prepared.append(candidate)
            corrections.append(
                Correction(
                    effect_id=candidate.effect_id,
                    code=candidate.code,
                    subject_key=candidate.subject_key,
                    from_version=None if live is None else live.version,
                    to_version=candidate.version,
                    reason=reason,
                    event_ts_ms=candidate.event_ts_ms,
                    system_ts_ms=system_ts_ms,
                    from_digest=None if live is None else live.substance_digest,
                    to_digest=candidate.substance_digest,
                    detail=dict(detail or {}),
                )
            )

        merge = self._sink.merge(prepared)
        for correction in corrections:
            self._log.append(correction)
        return CorrectionReceipt(
            corrections=tuple(corrections), merge=merge, log_head=self._log.digest()
        )


def corrections_digest(corrections: Sequence[Correction]) -> str:
    """Return a deterministic digest over a set of corrections, for the proof receipts."""
    return digest_of_mapping(
        {"count": len(corrections), "rows": [correction.to_row() for correction in corrections]}
    )
