"""Versioned, idempotent sinks for business effects (architecture rule 5, pillar 2).

An *effect* is something the system did that the outside world can see: an alert raised, a silence
finding published, a correction applied. Pillar 2 of the proof is "zero duplicate business
effects", and that is a property of how effects are stored, not of how carefully the code avoids
calling a sink twice. A sink that de-duplicates is the only kind that makes the claim provable,
because at-least-once delivery means the sink *will* be called twice.

The merge key is ``(effect_id, code, version)``, exactly as the architecture rule states. From that
one choice the rest follows:

* **Re-merging an identical effect is a no-op.** Same key, same content: counted as a duplicate and
  ignored. Replay, a retried micro-batch and a restarted job all become harmless.
* **Re-merging the same key with *different* content is a failure, not a no-op.** It means two
  different effects have claimed one identity, which breaks the idempotency contract everything
  else is built on. The sink raises :class:`~tideline.common.errors.ProofFailure` rather than
  picking a winner — silently keeping either one would make the stored history a fiction.
* **A higher version supersedes.** The previous version is kept and marked superseded, never
  deleted, so "what did we publish, and when did we change it" has an answer.
* **A lower version is stale and is ignored.** Out-of-order delivery of corrections must not
  resurrect a withdrawn finding.

Nothing here reads a clock. ``system_ts_ms`` is supplied by the caller, from an injected clock, so
a replay can reproduce system times exactly rather than stamping today's date onto last week's
decisions.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, Protocol

import orjson

from tideline.common.errors import ProofFailure, TidelineError
from tideline.common.hashing import digest_of_mapping, multiset_digest, stable_key

#: Version of the effect row layout.
EFFECT_SCHEMA_VERSION: Final[int] = 1

#: The first version an effect is published at.
FIRST_VERSION: Final[int] = 1

#: Payload keys that record how much evidence has accrued, not what the effect asserts, and so are
#: left out of the substance digest.
#:
#: ``evidence_event_ids`` is the one that matters. An open finding - a vessel still in a zone, still
#: alongside - gains one event id per ping, while its conclusion ("in FIHEL since 06:12") does not
#: change at all. Versioning on that list would publish a new version of every open alert on every
#: position report: on a live Baltic feed that is thousands of versions an hour that assert nothing
#: new, it would make the correction trail useless for seeing what actually changed, and pillar 2
#: would be counting them as real business effects. The ids stay in the payload, because the
#: evidence pack needs them; they simply do not decide whether something was restated (D-097).
NON_SUBSTANTIVE_KEYS: Final[frozenset[str]] = frozenset({"evidence_event_ids", "evidence_factors"})


class SinkError(TidelineError):
    """An effect could not be merged."""

    code = "sink_error"


@dataclass(frozen=True, slots=True)
class Effect:
    """One versioned business effect.

    ``effect_id`` is the business identity — for an alert it is
    ``sha256(vessel|event_window|rule_version)`` (architecture rule 5) — and is expected to be
    deterministic. ``version`` distinguishes successive statements about the same identity.
    """

    effect_id: str
    code: str
    subject_key: str
    event_ts_ms: int
    system_ts_ms: int
    version: int = FIRST_VERSION
    payload: Mapping[str, Any] = field(default_factory=dict)
    retracted: bool = False
    superseded: bool = False

    def __post_init__(self) -> None:
        if not self.effect_id:
            raise ValueError("an effect needs an effect_id")
        if not self.code:
            raise ValueError("an effect needs a code")
        if self.version < FIRST_VERSION:
            raise ValueError(f"version must be at least {FIRST_VERSION}: {self.version}")

    @property
    def key(self) -> tuple[str, str, int]:
        """The merge key: ``(effect_id, code, version)``."""
        return (self.effect_id, self.code, self.version)

    @property
    def identity(self) -> tuple[str, str]:
        """The business identity, without the version."""
        return (self.effect_id, self.code)

    @property
    def substance_digest(self) -> str:
        """Digest of what this effect *says*, with no bookkeeping in it.

        Excludes the version, the system time and the superseded flag. Those record when and in
        what order a statement was made, not what it asserts, so two versions that say exactly the
        same thing share a substance digest — which is what lets a correction report honestly that
        a re-derivation changed nothing. :data:`NON_SUBSTANTIVE_KEYS` is excluded for the same
        reason one level down: it accrues as evidence arrives without changing the claim.
        """
        return digest_of_mapping(
            {
                "effect_id": self.effect_id,
                "code": self.code,
                "subject_key": self.subject_key,
                "event_ts_ms": self.event_ts_ms,
                "retracted": self.retracted,
                "payload": {
                    key: value
                    for key, value in self.payload.items()
                    if key not in NON_SUBSTANTIVE_KEYS
                },
            }
        )

    @property
    def content_digest(self) -> str:
        """Digest of this stored row: its substance plus the version it was stored at.

        Used by the sink to detect two different effects claiming one merge key, and by the proof
        receipts, where version 1 and version 2 of an alert are deliberately different facts.
        Still excludes ``superseded``, which is bookkeeping the sink owns, and ``system_ts_ms``,
        which would make a replay of the same decision look like a different effect.
        """
        return digest_of_mapping({"substance": self.substance_digest, "version": self.version})

    def to_row(self) -> dict[str, Any]:
        """Return the Delta/Postgres row form."""
        return {
            "effect_id": self.effect_id,
            "code": self.code,
            "subject_key": self.subject_key,
            "event_ts_ms": self.event_ts_ms,
            "system_ts_ms": self.system_ts_ms,
            "version": self.version,
            "payload": dict(self.payload),
            "retracted": self.retracted,
            "superseded": self.superseded,
            "content_digest": self.content_digest,
            "effect_schema_version": EFFECT_SCHEMA_VERSION,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Effect:
        """Rebuild an effect from its row form."""
        payload = row.get("payload")
        return cls(
            effect_id=str(row["effect_id"]),
            code=str(row["code"]),
            subject_key=str(row["subject_key"]),
            event_ts_ms=int(row["event_ts_ms"]),
            system_ts_ms=int(row["system_ts_ms"]),
            version=int(row.get("version", FIRST_VERSION)),
            payload=dict(payload) if isinstance(payload, Mapping) else {},
            retracted=bool(row.get("retracted", False)),
            superseded=bool(row.get("superseded", False)),
        )


@dataclass(frozen=True, slots=True)
class MergeReceipt:
    """What one merge did. Every offered effect falls into exactly one count."""

    offered: int
    inserted: tuple[tuple[str, str, int], ...] = ()
    duplicates: tuple[tuple[str, str, int], ...] = ()
    stale: tuple[tuple[str, str, int], ...] = ()
    superseded: tuple[tuple[str, str, int], ...] = ()

    @property
    def accounted(self) -> int:
        """How many offered effects were classified."""
        return len(self.inserted) + len(self.duplicates) + len(self.stale)

    @property
    def unaccounted(self) -> int:
        """Offered effects that reached no outcome. Must always be zero."""
        return self.offered - self.accounted

    def assert_conserved(self) -> None:
        """Check every offered effect was classified.

        Raises:
            ProofFailure: if any effect went missing.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "merge did not account for every effect",
                offered=self.offered,
                accounted=self.accounted,
            )

    def __add__(self, other: MergeReceipt) -> MergeReceipt:
        """Combine two receipts."""
        return MergeReceipt(
            offered=self.offered + other.offered,
            inserted=self.inserted + other.inserted,
            duplicates=self.duplicates + other.duplicates,
            stale=self.stale + other.stale,
            superseded=self.superseded + other.superseded,
        )


class VersionedSink(Protocol):
    """What an effect sink must do. Implemented in memory, on disk, and by Delta under Spark."""

    def merge(self, effects: Sequence[Effect]) -> MergeReceipt:
        """Merge effects on ``(effect_id, code, version)`` and return what happened."""
        ...

    def current_version(self, effect_id: str, code: str) -> int | None:
        """Return the live version for an identity, or None if it has never been published."""
        ...

    def current(self, effect_id: str, code: str) -> Effect | None:
        """Return the live effect for an identity, or None."""
        ...


class InMemoryVersionedSink:
    """The versioned sink the pure-Python driver uses.

    Not a test double: this is the sink the correctness suite and the chaos runner genuinely write
    to, which is why pillar 2 can be demonstrated without a lake.
    """

    __slots__ = ("_live", "_rows")

    def __init__(self, effects: Iterable[Effect] = ()) -> None:
        """Create a sink, optionally pre-loaded with effects."""
        self._rows: dict[tuple[str, str, int], Effect] = {}
        self._live: dict[tuple[str, str], int] = {}
        if effects:
            self.merge(list(effects))

    def __len__(self) -> int:
        return len(self._rows)

    def merge(self, effects: Sequence[Effect]) -> MergeReceipt:
        """Merge a batch of effects.

        Raises:
            ProofFailure: if an existing key is offered with different content, which means two
                different effects have claimed one identity.
        """
        inserted: list[tuple[str, str, int]] = []
        duplicates: list[tuple[str, str, int]] = []
        stale: list[tuple[str, str, int]] = []
        superseded: list[tuple[str, str, int]] = []

        for effect in effects:
            existing = self._rows.get(effect.key)
            if existing is not None:
                if existing.content_digest != effect.content_digest:
                    raise ProofFailure(
                        "two different effects claim the same merge key",
                        effect_id=effect.effect_id,
                        effect_code=effect.code,
                        version=effect.version,
                        stored_digest=existing.content_digest,
                        offered_digest=effect.content_digest,
                    )
                duplicates.append(effect.key)
                continue

            live_version = self._live.get(effect.identity)
            if live_version is not None and effect.version < live_version:
                # An out-of-order correction. Stored for history, but it does not become live:
                # resurrecting a withdrawn finding would be worse than losing the row.
                self._rows[effect.key] = replace(effect, superseded=True)
                stale.append(effect.key)
                continue

            self._rows[effect.key] = effect
            if live_version is not None:
                previous_key = (effect.effect_id, effect.code, live_version)
                self._rows[previous_key] = replace(self._rows[previous_key], superseded=True)
                superseded.append(previous_key)
            self._live[effect.identity] = effect.version
            inserted.append(effect.key)

        receipt = MergeReceipt(
            offered=len(effects),
            inserted=tuple(inserted),
            duplicates=tuple(duplicates),
            stale=tuple(stale),
            superseded=tuple(superseded),
        )
        receipt.assert_conserved()
        return receipt

    def merge_one(self, effect: Effect) -> MergeReceipt:
        """Merge a single effect."""
        return self.merge([effect])

    def current_version(self, effect_id: str, code: str) -> int | None:
        """Return the live version for an identity, or None."""
        return self._live.get((effect_id, code))

    def next_version(self, effect_id: str, code: str) -> int:
        """Return the version a new statement about this identity should carry."""
        live = self._live.get((effect_id, code))
        return FIRST_VERSION if live is None else live + 1

    def current(self, effect_id: str, code: str) -> Effect | None:
        """Return the live effect for an identity, or None."""
        version = self._live.get((effect_id, code))
        if version is None:
            return None
        return self._rows[(effect_id, code, version)]

    def history(self, effect_id: str, code: str) -> tuple[Effect, ...]:
        """Return every stored version of one identity, oldest first."""
        return tuple(
            self._rows[key]
            for key in sorted(
                (item for item in self._rows if item[0] == effect_id and item[1] == code),
                key=lambda item: item[2],
            )
        )

    def live_effects(self) -> tuple[Effect, ...]:
        """Return the live version of every identity, in a deterministic order."""
        return tuple(
            self._rows[(effect_id, code, version)]
            for (effect_id, code), version in sorted(self._live.items())
        )

    def active_effects(self) -> tuple[Effect, ...]:
        """Return the live effects that have not been retracted: what an analyst should see."""
        return tuple(effect for effect in self.live_effects() if not effect.retracted)

    def all_rows(self) -> tuple[Effect, ...]:
        """Return every stored row, in merge-key order."""
        return tuple(self._rows[key] for key in sorted(self._rows))

    def by_code(self, code: str) -> tuple[Effect, ...]:
        """Return the live effects with one code."""
        return tuple(effect for effect in self.live_effects() if effect.code == code)

    def duplicate_identities(self) -> tuple[tuple[str, str], ...]:
        """Return identities with more than one live version. Must always be empty (pillar 2)."""
        counts: dict[tuple[str, str], int] = {}
        for effect in self._rows.values():
            if not effect.superseded:
                counts[effect.identity] = counts.get(effect.identity, 0) + 1
        return tuple(sorted(identity for identity, count in counts.items() if count > 1))

    def assert_no_duplicate_effects(self) -> None:
        """Check pillar 2 directly.

        Raises:
            ProofFailure: if any identity has more than one live version.
        """
        offenders = self.duplicate_identities()
        if offenders:
            raise ProofFailure(
                "an effect identity has more than one live version",
                offenders=[list(identity) for identity in offenders[:10]],
            )

    def effects_digest(self) -> str:
        """Return an order-independent digest over the live effects, for the proof receipts."""
        return multiset_digest(effect.content_digest for effect in self.live_effects())

    def fingerprint(self) -> str:
        """Return one digest over the whole sink, history included."""
        return stable_key(
            multiset_digest(effect.content_digest for effect in self.all_rows()),
            len(self._rows),
        )


class JsonlVersionedSink(InMemoryVersionedSink):
    """A versioned sink that also appends every merged row to a file, so a restart can reload it.

    The file is append-only and holds history as well as live rows, which is what lets
    :meth:`load` rebuild the sink by replaying the merge: the reload is the same code path as the
    original write, so a sink restored from disk cannot disagree with one built in memory.
    """

    __slots__ = ("_path",)

    def __init__(self, path: Path, *, effects: Iterable[Effect] = ()) -> None:
        """Create a sink backed by *path*."""
        self._path = path
        super().__init__(effects)

    @property
    def path(self) -> Path:
        """Where rows are appended."""
        return self._path

    def merge(self, effects: Sequence[Effect]) -> MergeReceipt:
        """Merge and append the rows that changed the sink's state."""
        receipt = super().merge(effects)
        changed = {*receipt.inserted, *receipt.stale}
        if not changed:
            return receipt
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = b"".join(
            orjson.dumps(effect.to_row(), option=orjson.OPT_SORT_KEYS) + b"\n"
            for effect in effects
            if effect.key in changed
        )
        with self._path.open("ab") as handle:
            handle.write(payload)
        return receipt

    @classmethod
    def load(cls, path: Path) -> JsonlVersionedSink:
        """Rebuild a sink by replaying the rows in a file.

        Raises:
            SinkError: if a line cannot be parsed, because a half-written row must not be skipped
                silently — the count it contributes to is part of the proof.
        """
        sink = cls(path)
        if not path.is_file():
            return sink
        rows: list[Effect] = []
        with path.open("rb") as handle:
            for number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rows.append(Effect.from_row(json.loads(stripped)))
                except (ValueError, KeyError, TypeError) as exc:
                    raise SinkError(
                        "could not parse a stored effect row", path=str(path), line=number
                    ) from exc
        # Replay in version order so a superseding row never arrives before the row it supersedes.
        rows.sort(key=lambda effect: (effect.effect_id, effect.code, effect.version))
        # Deliberately the in-memory merge, not this class's: the rows are already on disk, and
        # appending them again would double the file on every restart.
        InMemoryVersionedSink.merge(sink, [replace(effect, superseded=False) for effect in rows])
        return sink
