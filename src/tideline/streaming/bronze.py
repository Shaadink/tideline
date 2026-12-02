"""The Bronze landing zone: append-only, idempotent, verifiable (architecture rule 2).

Bronze is the record of what arrived. Three properties make it worth trusting, and all three are
enforced here rather than left to convention:

**Append-only.** Nothing in this module can overwrite a Bronze file. A write that would land on an
existing part file raises instead, because a pipeline that can rewrite its own landing zone cannot
answer "what did we know at system time S" — the answer would change every time the job re-ran.
Corrections are new rows with new versions, never edits.

**Idempotent at batch grain.** A batch's identity is the order-independent, multiplicity-sensitive
digest of its ``event_id`` values. That digest is written to a manifest when the batch lands, and a
second attempt to write the same batch is a no-op that returns the original receipt. This is what
makes replay safe: re-running yesterday's ingest cannot double-count, which is pillar 2 (zero
duplicate business effects) at the storage layer. The digest is multiplicity-sensitive on purpose —
a batch holding the same event twice is a *different* batch from one holding it once, and treating
them as the same would hide a duplication bug rather than prevent one.

**Verifiable after the fact.** Every receipt carries the row count and a digest of the rows
written. :meth:`LocalBronzeWriter.verify` reads the files back and recomputes both, so a corrupted
or truncated partition is a loud failure and not a quiet shortfall in a count somewhere downstream.

Format: newline-delimited canonical JSON, one file per batch per partition. JSON because Bronze
holds the raw payload of six different sources, whose shapes do not share a column schema, and
because an investigator must be able to read a Bronze file without a cluster. The Spark writer in
``streaming/jobs`` writes the same rows into Delta with the same partitioning and the same
receipts; receipts are computed from row content, not from file bytes, so the two can be compared
directly by the oracle.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

import orjson

from tideline.common.config import Settings, get_settings
from tideline.common.errors import ProofFailure, TidelineError
from tideline.common.hashing import digest_of_mapping, multiset_digest, sha256_text
from tideline.common.timeutil import Clock, SystemClock
from tideline.ingest.envelope import AisPosition
from tideline.streaming.lanes import LaneAssignment

#: Version of the Bronze row layout. Bumped only when a column is added; Bronze is never rewritten,
#: so readers must tolerate older versions rather than expect a migration.
BRONZE_SCHEMA_VERSION: Final[int] = 1

#: The dataset name under the Bronze root.
BRONZE_DATASET: Final[str] = "ais_position"

#: Subdirectory holding one receipt per landed batch. The leading underscore keeps it out of
#: partition discovery, matching the convention Delta and Hive readers already follow.
MANIFEST_DIR: Final[str] = "_manifest"


class BronzeError(TidelineError):
    """A Bronze write could not be completed."""

    code = "bronze_error"


def bronze_row(
    envelope: AisPosition,
    *,
    assignment: LaneAssignment | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Return the Bronze row for one envelope.

    The row is the full envelope plus the partition keys and the routing decision that brought it
    here. The lane and arrival are recorded because they are facts about this delivery that cannot
    be recovered later: the watermark has moved on, and a row's arrival classification is only
    meaningful against the watermark as it stood when the row was processed.
    """
    row = envelope.to_bronze_row()
    row["bronze_schema_version"] = BRONZE_SCHEMA_VERSION
    row["batch_id"] = batch_id
    if assignment is not None:
        row["lane"] = str(assignment.lane)
        row["arrival"] = str(assignment.arrival)
        row["delay_ms"] = assignment.delay_ms
        row["watermark_ms"] = assignment.watermark_ms
    else:
        row["lane"] = None
        row["arrival"] = None
        row["delay_ms"] = envelope.delay_ms
        row["watermark_ms"] = None
    return row


def batch_identity(rows: Sequence[Mapping[str, Any]]) -> str:
    """Return the idempotency key for a batch of Bronze rows.

    Order-independent so two workers that read the same partition in a different order produce the
    same key, and multiplicity-sensitive so a batch containing a row twice is not mistaken for one
    containing it once.

    Raises:
        BronzeError: if any row has no ``event_id``, since a row with no identity cannot be
            de-duplicated and must not be allowed to land silently.
    """
    identities: list[str] = []
    for index, row in enumerate(rows):
        event_id = row.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise BronzeError("Bronze row has no event_id", row_index=index)
        identities.append(event_id)
    return multiset_digest(identities)


def content_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """Return a digest over the content of a batch of rows.

    Built from each row's ``payload_hash`` where one is present and from the whole row otherwise,
    so the digest is independent of the storage format: the local JSON writer and the Spark Delta
    writer produce the same value for the same rows, which is what lets the oracle compare them.
    """
    parts: list[str] = []
    for row in rows:
        payload = row.get("payload_hash")
        if isinstance(payload, str) and payload:
            parts.append(payload)
        else:
            parts.append(digest_of_mapping(row))
    return multiset_digest(parts)


@dataclass(frozen=True, slots=True)
class BronzeReceipt:
    """What happened when a batch was offered to Bronze."""

    batch_id: str
    row_count: int
    content_digest: str
    partitions: tuple[str, ...]
    files: tuple[str, ...]
    written_at_ms: int
    already_present: bool = False

    @property
    def was_written(self) -> bool:
        """True when this call put the rows on disk."""
        return not self.already_present

    def to_row(self) -> dict[str, Any]:
        """Return the JSON form stored in the manifest."""
        return {
            "batch_id": self.batch_id,
            "row_count": self.row_count,
            "content_digest": self.content_digest,
            "partitions": list(self.partitions),
            "files": list(self.files),
            "written_at_ms": self.written_at_ms,
            "bronze_schema_version": BRONZE_SCHEMA_VERSION,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any], *, already_present: bool) -> BronzeReceipt:
        """Rebuild a receipt from its manifest form."""
        return cls(
            batch_id=str(row["batch_id"]),
            row_count=int(row["row_count"]),
            content_digest=str(row["content_digest"]),
            partitions=tuple(str(part) for part in row.get("partitions", ())),
            files=tuple(str(name) for name in row.get("files", ())),
            written_at_ms=int(row["written_at_ms"]),
            already_present=already_present,
        )


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """The result of reading Bronze back and recomputing its receipts."""

    batches_checked: int
    rows_read: int
    mismatches: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """True when every manifest matched what is on disk."""
        return not self.mismatches

    def raise_for_mismatch(self) -> None:
        """Fail loudly when Bronze does not match its manifests.

        Raises:
            ProofFailure: if any batch disagreed with its receipt.
        """
        if self.mismatches:
            raise ProofFailure(
                "Bronze does not match its manifests",
                batches_checked=self.batches_checked,
                mismatches=list(self.mismatches[:10]),
            )


class BronzeSink(Protocol):
    """What a Bronze writer must do. Implemented locally here and by Spark in ``streaming/jobs``."""

    def write(self, rows: Sequence[Mapping[str, Any]]) -> BronzeReceipt:
        """Land a batch of rows and return its receipt."""
        ...

    def has_batch(self, batch_id: str) -> bool:
        """True when a batch with this identity has already landed."""
        ...


class LocalBronzeWriter:
    """Append-only Bronze writer over the local filesystem.

    This is not a test double. It is the writer the pure-Python driver genuinely uses (ADR 0003),
    which is why the whole correctness suite — chaos scenarios included — runs without a JVM.
    """

    __slots__ = ("_clock", "_dataset", "_root")

    def __init__(
        self,
        root: Path | None = None,
        *,
        settings: Settings | None = None,
        dataset: str = BRONZE_DATASET,
        clock: Clock | None = None,
    ) -> None:
        """Create a writer.

        Args:
            root: the Bronze root; taken from settings when omitted.
            settings: settings to resolve the root from.
            dataset: dataset name under the root.
            clock: clock used only to stamp receipts. Business logic reads no clock; the stamp is
                metadata, and tests inject a fixed clock so receipts are reproducible.
        """
        resolved = get_settings() if settings is None else settings
        self._root = (resolved.data_dir / "bronze" if root is None else root) / dataset
        self._dataset = dataset
        self._clock = SystemClock() if clock is None else clock

    @property
    def root(self) -> Path:
        """The dataset root directory."""
        return self._root

    @property
    def dataset(self) -> str:
        """The dataset name."""
        return self._dataset

    @property
    def manifest_dir(self) -> Path:
        """Where batch receipts live."""
        return self._root / MANIFEST_DIR

    def partition_path(self, dt: str, hour: int) -> Path:
        """Return the directory for an event-date and event-hour partition."""
        return self._root / f"dt={dt}" / f"hour={hour:02d}"

    def manifest_path(self, batch_id: str) -> Path:
        """Return the receipt path for a batch."""
        return self.manifest_dir / f"{batch_id}.json"

    def has_batch(self, batch_id: str) -> bool:
        """True when this batch has already landed."""
        return self.manifest_path(batch_id).is_file()

    def receipt_for(self, batch_id: str) -> BronzeReceipt | None:
        """Return a landed batch's receipt, or None."""
        path = self.manifest_path(batch_id)
        if not path.is_file():
            return None
        return BronzeReceipt.from_row(json.loads(path.read_text("utf-8")), already_present=True)

    def batch_ids(self) -> tuple[str, ...]:
        """Return every landed batch id, sorted."""
        if not self.manifest_dir.is_dir():
            return ()
        return tuple(sorted(path.stem for path in self.manifest_dir.glob("*.json")))

    def write(self, rows: Sequence[Mapping[str, Any]]) -> BronzeReceipt:
        """Land a batch of Bronze rows.

        Rows are grouped by their ``dt``/``hour`` partition and written as one file per partition,
        named for the batch. A batch that has already landed is not written again: its original
        receipt is returned with ``already_present`` set.

        Raises:
            BronzeError: if a row has no identity or no partition keys, or if a part file already
                exists without a manifest — which means a previous run died mid-write and the
                partition needs looking at rather than silently appending to.
        """
        if not rows:
            return BronzeReceipt(
                batch_id=multiset_digest(()),
                row_count=0,
                content_digest=multiset_digest(()),
                partitions=(),
                files=(),
                written_at_ms=self._clock.now_ms(),
            )

        batch_id = batch_identity(rows)
        existing = self.receipt_for(batch_id)
        if existing is not None:
            return existing

        grouped: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
        for index, row in enumerate(rows):
            dt = row.get("dt")
            hour = row.get("hour")
            if not isinstance(dt, str) or not isinstance(hour, int) or isinstance(hour, bool):
                raise BronzeError(
                    "Bronze row is missing its event-time partition keys",
                    row_index=index,
                    event_id=row.get("event_id"),
                )
            grouped.setdefault((dt, hour), []).append(row)

        written: list[str] = []
        for (dt, hour), partition_rows in sorted(grouped.items()):
            directory = self.partition_path(dt, hour)
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"part-{batch_id}.jsonl"
            if target.exists():
                raise BronzeError(
                    "a Bronze part file exists without a manifest; refusing to overwrite",
                    path=str(target),
                    batch_id=batch_id,
                )
            payload = b"".join(
                orjson.dumps(dict(row), option=orjson.OPT_SORT_KEYS) + b"\n"
                for row in partition_rows
            )
            target.write_bytes(payload)
            written.append(str(target.relative_to(self._root)).replace("\\", "/"))

        receipt = BronzeReceipt(
            batch_id=batch_id,
            row_count=len(rows),
            content_digest=content_digest(rows),
            partitions=tuple(f"dt={dt}/hour={hour:02d}" for dt, hour in sorted(grouped)),
            files=tuple(written),
            written_at_ms=self._clock.now_ms(),
        )
        self._write_manifest(receipt)
        return receipt

    def write_envelopes(
        self,
        pairs: Sequence[tuple[AisPosition, LaneAssignment]],
    ) -> BronzeReceipt:
        """Land envelopes together with the lane decisions that routed them."""
        rows = [bronze_row(envelope, assignment=assignment) for envelope, assignment in pairs]
        receipt = self.write(rows)
        return receipt

    def _write_manifest(self, receipt: BronzeReceipt) -> None:
        """Write a batch receipt.

        The manifest is written last and atomically: a crash before this point leaves part files
        with no manifest, which the next write refuses rather than compounding.
        """
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        target = self.manifest_path(receipt.batch_id)
        temporary = target.with_suffix(".json.tmp")
        temporary.write_bytes(orjson.dumps(receipt.to_row(), option=orjson.OPT_SORT_KEYS))
        temporary.replace(target)

    def partitions(self) -> tuple[tuple[str, int], ...]:
        """Return every ``(dt, hour)`` partition present, sorted."""
        found: set[tuple[str, int]] = set()
        if not self._root.is_dir():
            return ()
        for directory in self._root.glob("dt=*/hour=*"):
            if not directory.is_dir():
                continue
            dt = directory.parent.name.removeprefix("dt=")
            try:
                hour = int(directory.name.removeprefix("hour="))
            except ValueError:  # pragma: no cover - a hand-made directory
                continue
            found.add((dt, hour))
        return tuple(sorted(found))

    def read_partition(self, dt: str, hour: int) -> list[dict[str, Any]]:
        """Return every row in one partition, in file-name then file order."""
        directory = self.partition_path(dt, hour)
        if not directory.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for path in sorted(directory.glob("part-*.jsonl")):
            rows.extend(_read_jsonl(path))
        return rows

    def read_batch(self, batch_id: str) -> list[dict[str, Any]]:
        """Return every row written by one batch, across partitions."""
        receipt = self.receipt_for(batch_id)
        if receipt is None:
            return []
        rows: list[dict[str, Any]] = []
        for name in receipt.files:
            rows.extend(_read_jsonl(self._root / name))
        return rows

    def iter_rows(self) -> Iterator[dict[str, Any]]:
        """Iterate every Bronze row, partition by partition in event-time order."""
        for dt, hour in self.partitions():
            yield from self.read_partition(dt, hour)

    def row_count(self) -> int:
        """Count every row on disk."""
        return sum(1 for _ in self.iter_rows())

    def verify(self) -> VerificationReport:
        """Read Bronze back and check it against its manifests.

        Checks each receipt's row count and content digest, and that every part file on disk
        belongs to a manifest. An unreferenced file is reported too: it means a write died before
        its manifest, and leaving it unmentioned would make a later count silently wrong.
        """
        mismatches: list[str] = []
        rows_read = 0
        referenced: set[str] = set()

        batch_ids = self.batch_ids()
        for batch_id in batch_ids:
            receipt = self.receipt_for(batch_id)
            if receipt is None:  # pragma: no cover - listed from the same directory
                mismatches.append(f"{batch_id}: manifest disappeared")
                continue
            referenced.update(receipt.files)
            rows = self.read_batch(batch_id)
            rows_read += len(rows)
            if len(rows) != receipt.row_count:
                mismatches.append(
                    f"{batch_id}: {len(rows)} rows on disk, {receipt.row_count} in the manifest"
                )
                continue
            recomputed = content_digest(rows)
            if recomputed != receipt.content_digest:
                mismatches.append(f"{batch_id}: content digest {recomputed} != receipt")
            recomputed_identity = batch_identity(rows)
            if recomputed_identity != batch_id:
                mismatches.append(f"{batch_id}: rows hash to {recomputed_identity}")

        for path in self._root.glob("dt=*/hour=*/part-*.jsonl"):
            name = str(path.relative_to(self._root)).replace("\\", "/")
            if name not in referenced:
                mismatches.append(f"{name}: part file belongs to no manifest")

        return VerificationReport(
            batches_checked=len(batch_ids), rows_read=rows_read, mismatches=tuple(mismatches)
        )

    def fingerprint(self) -> str:
        """Return one digest over the whole dataset, for the proof receipts."""
        return sha256_text(
            "|".join(
                f"{batch_id}:{receipt.content_digest}:{receipt.row_count}"
                for batch_id in self.batch_ids()
                if (receipt := self.receipt_for(batch_id)) is not None
            )
        )


def _read_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    """Yield the rows of a newline-delimited JSON file."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("rb") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                rows.append(orjson.loads(stripped))
    return rows
