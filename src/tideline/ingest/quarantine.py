"""Split quarantine with a 30-day purge (feature M1, D-009).

A quarantined delivery is not a deleted delivery. It is written whole — payload, failures, cause
and provenance — to a partition named after its cause, so an operator can answer three questions
without a developer:

* *what is broken* — the cause partition tells them which kind of problem it is;
* *how much* — one file per cause per day makes volume obvious;
* *can it be replayed* — the original payload is kept verbatim, so a fixed adapter can re-offer it.

Layout::

    <root>/quarantine/cause=<cause>/dt=<YYYY-MM-DD>/part-<batch>.jsonl
    <root>/quarantine/_purge_receipts/purge-<timestamp>.json

Retention is 30 days (D-009). :func:`purge` deletes whole day partitions older than that and
writes a **purge receipt** recording what it removed, so deletion is itself auditable. Nothing is
ever deleted silently.

The writer is filesystem-based and therefore works identically against a local directory, a MinIO
mount or a mounted ADLS container; the object-store lifecycle rule in
``docker/minio/create-buckets.sh`` enforces the same 30 days independently, so a forgotten purge
job cannot keep data forever.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from tideline.common.hashing import payload_hash, stable_key
from tideline.common.timeutil import Clock, SystemClock, from_epoch_ms, iso, to_epoch_ms
from tideline.ingest.contracts import QuarantineCause
from tideline.ingest.dispositions import Disposition, DispositionRecord
from tideline.ingest.envelope import RawDelivery

#: Retention for quarantined deliveries (D-009).
RETENTION_DAYS: Final[int] = 30

QUARANTINE_ROOT_NAME: Final[str] = "quarantine"
PURGE_RECEIPTS_DIR: Final[str] = "_purge_receipts"


@dataclass(frozen=True, slots=True)
class QuarantineRecord:
    """One quarantined delivery, written verbatim so it can be explained and replayed."""

    quarantine_id: str
    delivery_id: str
    cause: QuarantineCause
    source: str
    received_ts_ms: int
    event_ts_ms: int | None
    payload: Mapping[str, Any]
    payload_hash: str
    failures: tuple[Mapping[str, Any], ...]
    receiver: str | None = None
    contract_id: str | None = None

    @classmethod
    def build(
        cls,
        *,
        delivery: RawDelivery,
        record: DispositionRecord,
        contract_id: str | None = None,
    ) -> QuarantineRecord:
        """Build a quarantine record from a delivery and its disposition.

        Raises:
            ValueError: if the disposition is not QUARANTINED. Only quarantined deliveries belong
                here; a policy rejection is a different partition in the audit log, not data to
                replay.
        """
        if record.disposition is not Disposition.QUARANTINED:
            raise ValueError(
                f"only QUARANTINED deliveries are quarantined, got {record.disposition}"
            )
        if record.cause is None:  # pragma: no cover - guarded by DispositionRecord
            raise ValueError("quarantined record without a cause")
        return cls(
            quarantine_id=stable_key(delivery.delivery_id, str(record.cause)),
            delivery_id=delivery.delivery_id,
            cause=record.cause,
            source=delivery.source,
            received_ts_ms=delivery.received_ts_ms,
            event_ts_ms=record.event_ts_ms,
            payload=dict(delivery.payload),
            payload_hash=delivery.payload_hash,
            failures=tuple(failure.to_dict() for failure in record.failures),
            receiver=delivery.receiver,
            contract_id=contract_id,
        )

    @property
    def partition_date(self) -> str:
        """The day partition this record belongs to.

        Uses **event time** when known, falling back to received time. Event time is the right
        axis: a replayed historical file should land in the day the data is about, so purging by
        age does not depend on when someone happened to re-run the job.
        """
        basis = self.event_ts_ms if self.event_ts_ms is not None else self.received_ts_ms
        return from_epoch_ms(basis).strftime("%Y-%m-%d")

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serialisable record written to the quarantine file."""
        return {
            "quarantine_id": self.quarantine_id,
            "delivery_id": self.delivery_id,
            "cause": str(self.cause),
            "source": self.source,
            "receiver": self.receiver,
            "received_ts_ms": self.received_ts_ms,
            "event_ts_ms": self.event_ts_ms,
            "contract_id": self.contract_id,
            "payload_hash": self.payload_hash,
            "failures": [dict(failure) for failure in self.failures],
            "payload": dict(self.payload),
        }


@dataclass(frozen=True, slots=True)
class PurgeReceipt:
    """Proof of what a purge removed. Deletion is auditable, not silent."""

    purge_id: str
    purged_at_ms: int
    cutoff_date: str
    retention_days: int
    removed_partitions: tuple[str, ...]
    removed_records: int
    removed_bytes: int

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serialisable receipt."""
        return {
            "purge_id": self.purge_id,
            "purged_at": iso(self.purged_at_ms),
            "purged_at_ms": self.purged_at_ms,
            "cutoff_date": self.cutoff_date,
            "retention_days": self.retention_days,
            "removed_partitions": list(self.removed_partitions),
            "removed_records": self.removed_records,
            "removed_bytes": self.removed_bytes,
        }

    @property
    def digest(self) -> str:
        """Canonical digest of the receipt, for the proof bundle."""
        return payload_hash(self.to_dict())


class QuarantineWriter:
    """Writes quarantine records into cause/date partitions, and purges them on schedule."""

    __slots__ = ("_clock", "_root")

    def __init__(self, root: Path, *, clock: Clock | None = None) -> None:
        """Create a writer rooted at *root* (a local path or a mounted object store)."""
        self._root = Path(root) / QUARANTINE_ROOT_NAME
        self._clock = clock or SystemClock()

    @property
    def root(self) -> Path:
        """The quarantine root directory."""
        return self._root

    def partition_path(self, cause: QuarantineCause, date: str) -> Path:
        """Return the directory for one cause and day."""
        return self._root / f"cause={cause}" / f"dt={date}"

    def write(self, records: Iterable[QuarantineRecord], *, batch_id: str | None = None) -> int:
        """Append records to their partitions and return how many were written.

        Records are grouped so one call writes one file per (cause, day), which keeps small-file
        pressure down during a schema-drift storm (chaos scenario 1).
        """
        grouped: dict[tuple[QuarantineCause, str], list[QuarantineRecord]] = {}
        for record in records:
            grouped.setdefault((record.cause, record.partition_date), []).append(record)

        written = 0
        for (cause, date), group in sorted(
            grouped.items(), key=lambda item: (str(item[0][0]), item[0][1])
        ):
            directory = self.partition_path(cause, date)
            directory.mkdir(parents=True, exist_ok=True)
            suffix = batch_id or stable_key(cause, date, len(group), group[0].quarantine_id)[:12]
            target = directory / f"part-{suffix}.jsonl"
            with target.open("a", encoding="utf-8") as handle:
                for record in group:
                    handle.write(json.dumps(record.to_dict(), sort_keys=True, default=str))
                    handle.write("\n")
                    written += 1
        return written

    def write_one(self, record: QuarantineRecord) -> None:
        """Append a single record."""
        self.write([record])

    def counts_by_cause(self) -> dict[str, int]:
        """Return the number of quarantined records per cause, for dashboards and receipts."""
        counts: dict[str, int] = {}
        if not self._root.exists():
            return counts
        for cause_dir in sorted(self._root.glob("cause=*")):
            total = 0
            for part in cause_dir.rglob("part-*.jsonl"):
                with part.open("r", encoding="utf-8") as handle:
                    total += sum(1 for line in handle if line.strip())
            counts[cause_dir.name.removeprefix("cause=")] = total
        return counts

    def read_partition(self, cause: QuarantineCause, date: str) -> list[dict[str, Any]]:
        """Read every record in one partition, sorted by quarantine id for determinism."""
        directory = self.partition_path(cause, date)
        if not directory.exists():
            return []
        rows: list[dict[str, Any]] = []
        for part in sorted(directory.glob("part-*.jsonl")):
            with part.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        rows.append(json.loads(line))
        return sorted(rows, key=lambda row: str(row.get("quarantine_id")))

    def replayable_deliveries(self, cause: QuarantineCause, date: str) -> list[RawDelivery]:
        """Rebuild the original deliveries from a partition, so a fixed adapter can re-offer them.

        This is what makes quarantine a holding area rather than a graveyard: scenario 1 (schema
        drift and poison) fixes the adapter and replays, and the conservation proof must still
        balance afterwards.
        """
        return [
            RawDelivery(
                source=str(row["source"]),
                payload=dict(row["payload"]),
                received_ts_ms=int(row["received_ts_ms"]),
                receiver=row.get("receiver"),
                context={"replayed_from_quarantine": True, "quarantine_id": row["quarantine_id"]},
            )
            for row in self.read_partition(cause, date)
        ]

    def purge(self, *, retention_days: int = RETENTION_DAYS, dry_run: bool = False) -> PurgeReceipt:
        """Delete day partitions older than the retention window and return a receipt.

        Args:
            retention_days: how many days of quarantine to keep (30 by default, D-009).
            dry_run: report what would be removed without removing it.
        """
        now = self._clock.now()
        cutoff = (now - timedelta(days=retention_days)).strftime("%Y-%m-%d")

        removed_partitions: list[str] = []
        removed_records = 0
        removed_bytes = 0

        if self._root.exists():
            for cause_dir in sorted(self._root.glob("cause=*")):
                for date_dir in sorted(cause_dir.glob("dt=*")):
                    date = date_dir.name.removeprefix("dt=")
                    if date >= cutoff:
                        continue
                    records = 0
                    size = 0
                    for part in date_dir.rglob("*"):
                        if part.is_file():
                            size += part.stat().st_size
                            if part.suffix == ".jsonl":
                                with part.open("r", encoding="utf-8") as handle:
                                    records += sum(1 for line in handle if line.strip())
                    removed_partitions.append(f"{cause_dir.name}/{date_dir.name}")
                    removed_records += records
                    removed_bytes += size
                    if not dry_run:
                        shutil.rmtree(date_dir)

        receipt = PurgeReceipt(
            purge_id=stable_key(
                "quarantine-purge", to_epoch_ms(now), cutoff, len(removed_partitions)
            ),
            purged_at_ms=to_epoch_ms(now),
            cutoff_date=cutoff,
            retention_days=retention_days,
            removed_partitions=tuple(removed_partitions),
            removed_records=removed_records,
            removed_bytes=removed_bytes,
        )
        if not dry_run:
            self._write_receipt(receipt)
        return receipt

    def _write_receipt(self, receipt: PurgeReceipt) -> None:
        """Persist a purge receipt next to the data it describes."""
        directory = self._root / PURGE_RECEIPTS_DIR
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"purge-{receipt.purged_at_ms}-{receipt.purge_id[:8]}.json"
        payload = receipt.to_dict()
        payload["digest"] = receipt.digest
        target.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def purge_receipts(self) -> list[dict[str, Any]]:
        """Return every purge receipt, oldest first."""
        directory = self._root / PURGE_RECEIPTS_DIR
        if not directory.exists():
            return []
        receipts = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(directory.glob("purge-*.json"))
        ]
        return sorted(receipts, key=lambda row: int(row.get("purged_at_ms", 0)))

    def total_bytes(self) -> int:
        """Return the bytes currently held in quarantine, for the FinOps panel."""
        if not self._root.exists():
            return 0
        return sum(
            path.stat().st_size
            for path in self._root.rglob("*")
            if path.is_file() and path.parent.name != PURGE_RECEIPTS_DIR
        )
