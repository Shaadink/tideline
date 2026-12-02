"""Module 2: split quarantine, replay, and the auditable 30-day purge (D-009)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from tests.conftest import T0
from tests.factories import T0_MS, ais_payload, delivery, extractors
from tideline.common.timeutil import MS_PER_DAY, ManualClock, from_epoch_ms
from tideline.ingest.contracts import QuarantineCause
from tideline.ingest.dispositions import Disposition
from tideline.ingest.quarantine import (
    RETENTION_DAYS,
    QuarantineRecord,
    QuarantineWriter,
)
from tideline.ingest.validate import IngestBoundary

pytestmark = pytest.mark.unit


def writer_at(root: Path, moment: object = T0) -> QuarantineWriter:
    """Return a writer whose clock is frozen at *moment*."""
    return QuarantineWriter(root, clock=ManualClock(moment))  # type: ignore[arg-type]


def quarantined(payload: dict[str, object] | None = None) -> tuple[object, object]:
    """Offer a bad delivery and return (delivery, disposition record)."""
    boundary = IngestBoundary(extractors=extractors())
    bad = delivery(payload=payload or ais_payload(mmsi=0))
    outcome = boundary.offer(bad)
    assert outcome.disposition is Disposition.QUARANTINED
    return bad, outcome.record


class TestRecord:
    def test_a_record_keeps_the_payload_verbatim_for_replay(self) -> None:
        bad, record = quarantined()
        quarantine_record = QuarantineRecord.build(delivery=bad, record=record)  # type: ignore[arg-type]
        assert quarantine_record.payload == dict(bad.payload)  # type: ignore[attr-defined]
        assert quarantine_record.cause is QuarantineCause.RANGE
        assert quarantine_record.failures

    def test_only_quarantined_deliveries_may_be_quarantined(self) -> None:
        boundary = IngestBoundary(extractors=extractors())
        good = delivery()
        outcome = boundary.offer(good)
        with pytest.raises(ValueError, match="only QUARANTINED"):
            QuarantineRecord.build(delivery=good, record=outcome.record)

    def test_the_partition_uses_event_time_when_known(self) -> None:
        """Replaying a historical file must land in the day the data is about."""
        bad, record = quarantined(payload=ais_payload(lat=99.0))
        quarantine_record = QuarantineRecord.build(delivery=bad, record=record)  # type: ignore[arg-type]
        assert quarantine_record.event_ts_ms == T0_MS
        assert quarantine_record.partition_date == "2026-12-02"

    def test_the_partition_falls_back_to_received_time(self) -> None:
        """A parse failure has no event time, so the received day is the only axis available."""
        bad, record = quarantined(payload={"garbage": True})
        quarantine_record = QuarantineRecord.build(delivery=bad, record=record)  # type: ignore[arg-type]
        assert quarantine_record.event_ts_ms is None
        assert quarantine_record.partition_date == from_epoch_ms(
            bad.received_ts_ms  # type: ignore[attr-defined]
        ).strftime("%Y-%m-%d")

    def test_the_quarantine_id_is_deterministic(self) -> None:
        bad, record = quarantined()
        first = QuarantineRecord.build(delivery=bad, record=record)  # type: ignore[arg-type]
        second = QuarantineRecord.build(delivery=bad, record=record)  # type: ignore[arg-type]
        assert first.quarantine_id == second.quarantine_id


class TestWriter:
    def test_records_are_split_by_cause_and_day(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        records = []
        for payload in (ais_payload(mmsi=0), ais_payload(mmsi="x"), {"garbage": True}):
            bad, record = quarantined(payload=payload)  # type: ignore[arg-type]
            records.append(QuarantineRecord.build(delivery=bad, record=record))  # type: ignore[arg-type]
        assert writer.write(records) == 3

        causes = sorted(path.name for path in writer.root.glob("cause=*"))
        assert causes == ["cause=parse", "cause=range", "cause=schema"]

    def test_counts_by_cause_answers_how_much_is_broken(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        for _ in range(3):
            bad, record = quarantined()
            writer.write_one(QuarantineRecord.build(delivery=bad, record=record))  # type: ignore[arg-type]
        bad, record = quarantined(payload=ais_payload(mmsi="x"))
        writer.write_one(QuarantineRecord.build(delivery=bad, record=record))  # type: ignore[arg-type]
        counts = writer.counts_by_cause()
        assert counts["range"] == 3
        assert counts["schema"] == 1

    def test_appending_the_same_record_twice_keeps_both_lines(self, tmp_path: Path) -> None:
        """Quarantine is an append-only log: it records attempts, it does not deduplicate them."""
        writer = writer_at(tmp_path)
        bad, record = quarantined()
        entry = QuarantineRecord.build(delivery=bad, record=record)  # type: ignore[arg-type]
        writer.write_one(entry)
        writer.write_one(entry)
        assert writer.counts_by_cause()["range"] == 2

    def test_a_partition_reads_back_sorted_for_determinism(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        entries = []
        for mmsi in (0, 0, 0):
            bad, record = quarantined(payload=ais_payload(mmsi=mmsi, lat=float(mmsi) - 91.0))
            entries.append(QuarantineRecord.build(delivery=bad, record=record))  # type: ignore[arg-type]
        writer.write(entries)
        rows = writer.read_partition(QuarantineCause.RANGE, "2026-12-02")
        ids = [row["quarantine_id"] for row in rows]
        assert ids == sorted(ids)

    def test_quarantined_deliveries_can_be_replayed_after_a_fix(self, tmp_path: Path) -> None:
        """Scenario 1 depends on this: fix the adapter, replay, and still conserve."""
        writer = writer_at(tmp_path)
        bad, record = quarantined()
        writer.write_one(QuarantineRecord.build(delivery=bad, record=record))  # type: ignore[arg-type]
        replayed = writer.replayable_deliveries(QuarantineCause.RANGE, "2026-12-02")
        assert len(replayed) == 1
        assert replayed[0].payload == dict(bad.payload)  # type: ignore[attr-defined]
        assert replayed[0].source == "dma"
        assert replayed[0].context["replayed_from_quarantine"] is True

    def test_reading_an_absent_partition_is_empty_not_an_error(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        assert writer.read_partition(QuarantineCause.POLICY, "2020-01-01") == []
        assert writer.counts_by_cause() == {}
        assert writer.total_bytes() == 0


class TestPurge:
    def _fill(self, writer: QuarantineWriter, days_ago: int) -> None:
        """Write one record whose event day is *days_ago* before T0."""
        event_ts = T0_MS - days_ago * MS_PER_DAY
        bad, record = quarantined(payload=ais_payload(mmsi=0, event_ts_ms=event_ts))
        writer.write_one(QuarantineRecord.build(delivery=bad, record=record))  # type: ignore[arg-type]

    def test_partitions_older_than_thirty_days_are_removed(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path, T0 + timedelta(days=0))
        self._fill(writer, days_ago=1)
        self._fill(writer, days_ago=31)
        assert writer.counts_by_cause()["range"] == 2

        receipt = writer.purge()
        assert receipt.removed_records == 1
        assert receipt.retention_days == RETENTION_DAYS
        assert writer.counts_by_cause()["range"] == 1

    def test_nothing_recent_is_removed(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        self._fill(writer, days_ago=0)
        self._fill(writer, days_ago=29)
        receipt = writer.purge()
        assert receipt.removed_records == 0
        assert receipt.removed_partitions == ()

    def test_a_dry_run_reports_without_deleting(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        self._fill(writer, days_ago=40)
        receipt = writer.purge(dry_run=True)
        assert receipt.removed_records == 1
        assert writer.counts_by_cause()["range"] == 1
        assert writer.purge_receipts() == []

    def test_deletion_is_auditable(self, tmp_path: Path) -> None:
        """Nothing is deleted silently: a receipt records exactly what went."""
        writer = writer_at(tmp_path)
        self._fill(writer, days_ago=45)
        receipt = writer.purge()
        receipts = writer.purge_receipts()
        assert len(receipts) == 1
        stored = receipts[0]
        assert stored["purge_id"] == receipt.purge_id
        assert stored["removed_records"] == 1
        assert stored["digest"] == receipt.digest
        assert stored["cutoff_date"] < "2026-12-02"
        assert stored["removed_partitions"] == ["cause=range/dt=2026-10-18"]

    def test_the_receipt_digest_covers_its_content(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        self._fill(writer, days_ago=60)
        receipt = writer.purge()
        assert len(receipt.digest) == 64
        assert receipt.digest != writer.purge(dry_run=True).digest

    def test_a_shorter_retention_can_be_requested_explicitly(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        self._fill(writer, days_ago=5)
        receipt = writer.purge(retention_days=2)
        assert receipt.removed_records == 1
        assert receipt.retention_days == 2

    def test_purge_receipts_are_not_counted_as_quarantined_bytes(self, tmp_path: Path) -> None:
        writer = writer_at(tmp_path)
        self._fill(writer, days_ago=40)
        before = writer.total_bytes()
        writer.purge()
        assert writer.total_bytes() < before
        assert writer.purge_receipts()
