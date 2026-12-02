"""Bronze: append-only, idempotent at batch grain, and verifiable after the fact.

The three claims in the module docstring are each tested as a claim, not as a code path. Writing a
batch twice must not duplicate rows; overwriting must be impossible; and a partition that has been
tampered with must make verification fail rather than quietly report a smaller number somewhere
downstream.
"""

from __future__ import annotations

from pathlib import Path

import orjson
import pytest

from tests.factories import T0_MS, envelope, track
from tideline.common.errors import ProofFailure
from tideline.common.timeutil import MS_PER_HOUR, FixedClock, from_epoch_ms
from tideline.streaming.bronze import (
    BRONZE_SCHEMA_VERSION,
    BronzeError,
    BronzeReceipt,
    LocalBronzeWriter,
    batch_identity,
    bronze_row,
    content_digest,
)
from tideline.streaming.lanes import LaneSplitter

WRITE_CLOCK_MS = T0_MS + 5 * MS_PER_HOUR


@pytest.fixture
def writer(tmp_path: Path) -> LocalBronzeWriter:
    """A writer over a temporary root with a fixed clock, so receipts are reproducible."""
    return LocalBronzeWriter(tmp_path / "bronze", clock=FixedClock(from_epoch_ms(WRITE_CLOCK_MS)))


def rows_for(count: int = 3, **overrides: object) -> list[dict[str, object]]:
    """Return Bronze rows for a deterministic track."""
    return [bronze_row(item) for item in track(count=count, **overrides)]  # type: ignore[arg-type]


class TestBronzeRow:
    """What a Bronze row carries."""

    def test_the_row_is_the_envelope_plus_partitions_and_version(self) -> None:
        row = bronze_row(envelope())
        assert row["event_id"]
        assert row["dt"] == from_epoch_ms(T0_MS).strftime("%Y-%m-%d")
        assert row["hour"] == from_epoch_ms(T0_MS).hour
        assert row["bronze_schema_version"] == BRONZE_SCHEMA_VERSION

    def test_without_an_assignment_the_routing_fields_are_empty(self) -> None:
        row = bronze_row(envelope())
        assert row["lane"] is None
        assert row["arrival"] is None
        assert row["watermark_ms"] is None
        assert row["delay_ms"] == 60_000

    def test_with_an_assignment_the_routing_decision_is_recorded(self) -> None:
        # The arrival classification is only meaningful against the watermark as it stood at the
        # time, so it has to be stored: it cannot be recomputed once the watermark has moved on.
        item = envelope()
        assignment = LaneSplitter().classify(item)
        row = bronze_row(item, assignment=assignment, batch_id="abc")
        assert row["lane"] == "HOT"
        assert row["arrival"] == "IN_WINDOW"
        assert row["watermark_ms"] == assignment.watermark_ms
        assert row["batch_id"] == "abc"


class TestBatchIdentity:
    """The idempotency key."""

    def test_identity_is_order_independent(self) -> None:
        rows = rows_for(4)
        assert batch_identity(rows) == batch_identity(list(reversed(rows)))

    def test_identity_is_multiplicity_sensitive(self) -> None:
        # A batch holding an event twice is a different batch from one holding it once. Treating
        # them as equal would hide a duplication bug instead of preventing one.
        rows = rows_for(2)
        assert batch_identity(rows) != batch_identity([*rows, rows[0]])

    def test_different_content_gives_a_different_identity(self) -> None:
        assert batch_identity(rows_for(2)) != batch_identity(rows_for(3))

    def test_a_row_without_an_identity_is_refused(self) -> None:
        with pytest.raises(BronzeError, match="no event_id"):
            batch_identity([{"dt": "2026-12-02", "hour": 0}])

    def test_content_digest_is_order_independent(self) -> None:
        rows = rows_for(4)
        assert content_digest(rows) == content_digest(list(reversed(rows)))

    def test_content_digest_falls_back_to_the_whole_row(self) -> None:
        assert content_digest([{"event_id": "a", "value": 1}]) != content_digest(
            [{"event_id": "a", "value": 2}]
        )

    def test_content_digest_uses_the_payload_hash_when_present(self) -> None:
        # Format independence: the Delta writer stores the same rows differently, so the digest
        # must come from row content and never from file bytes.
        first = [{"event_id": "a", "payload_hash": "h", "stored_as": "json"}]
        second = [{"event_id": "a", "payload_hash": "h", "stored_as": "delta"}]
        assert content_digest(first) == content_digest(second)


class TestWriting:
    """Landing a batch."""

    def test_rows_land_in_event_time_partitions(self, writer: LocalBronzeWriter) -> None:
        receipt = writer.write(rows_for(3))
        assert receipt.row_count == 3
        assert receipt.was_written
        dt = from_epoch_ms(T0_MS).strftime("%Y-%m-%d")
        hour = from_epoch_ms(T0_MS).hour
        assert receipt.partitions == (f"dt={dt}/hour={hour:02d}",)
        assert writer.read_partition(dt, hour) != []

    def test_a_batch_spanning_two_hours_writes_two_files(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(2) + rows_for(2, start_ts_ms=T0_MS + MS_PER_HOUR, lat=56.0)
        receipt = writer.write(rows)
        assert len(receipt.partitions) == 2
        assert len(receipt.files) == 2
        assert writer.row_count() == 4

    def test_the_receipt_is_stamped_from_the_injected_clock(
        self, writer: LocalBronzeWriter
    ) -> None:
        assert writer.write(rows_for(1)).written_at_ms == WRITE_CLOCK_MS

    def test_an_empty_batch_writes_nothing(self, writer: LocalBronzeWriter) -> None:
        receipt = writer.write([])
        assert receipt.row_count == 0
        assert receipt.files == ()
        assert writer.batch_ids() == ()

    def test_a_row_without_partition_keys_is_refused(self, writer: LocalBronzeWriter) -> None:
        with pytest.raises(BronzeError, match="partition keys"):
            writer.write([{"event_id": "a" * 32, "payload_hash": "b" * 64}])

    def test_a_boolean_hour_is_not_a_partition(self, writer: LocalBronzeWriter) -> None:
        # bool is a subclass of int, so a careless check would accept hour=True and write to
        # "hour=01" for a row that has no hour at all.
        with pytest.raises(BronzeError, match="partition keys"):
            writer.write([{"event_id": "a" * 32, "dt": "2026-12-02", "hour": True}])

    def test_rows_are_stored_as_canonical_json(self, writer: LocalBronzeWriter) -> None:
        receipt = writer.write(rows_for(2))
        path = writer.root / receipt.files[0]
        lines = path.read_bytes().strip().split(b"\n")
        assert len(lines) == 2
        first = orjson.loads(lines[0])
        assert list(first) == sorted(first)

    def test_envelopes_can_be_written_with_their_assignments(
        self, writer: LocalBronzeWriter
    ) -> None:
        splitter = LaneSplitter()
        split = splitter.split(track(count=3))
        receipt = writer.write_envelopes(split.hot)
        assert receipt.row_count == 3
        stored = writer.read_batch(receipt.batch_id)
        assert {row["lane"] for row in stored} == {"HOT"}
        assert {row["arrival"] for row in stored} == {"IN_WINDOW"}


class TestIdempotence:
    """Replay must not double-count: pillar 2 at the storage layer."""

    def test_writing_the_same_batch_twice_lands_it_once(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(3)
        first = writer.write(rows)
        second = writer.write(rows)
        assert second.batch_id == first.batch_id
        assert second.already_present
        assert not second.was_written
        assert writer.row_count() == 3

    def test_the_second_receipt_is_the_original(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(2)
        first = writer.write(rows)
        second = writer.write(rows)
        assert second.content_digest == first.content_digest
        assert second.row_count == first.row_count
        assert second.written_at_ms == first.written_at_ms

    def test_reordering_a_batch_is_still_the_same_batch(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(4)
        writer.write(rows)
        assert writer.write(list(reversed(rows))).already_present
        assert writer.row_count() == 4

    def test_a_batch_with_one_extra_row_is_a_new_batch(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(3)
        writer.write(rows)
        bigger = [*rows, bronze_row(envelope(event_ts_ms=T0_MS + 600_000, lat=56.5))]
        receipt = writer.write(bigger)
        assert receipt.was_written
        assert writer.row_count() == 7
        assert len(writer.batch_ids()) == 2

    def test_has_batch_and_receipt_for_report_what_landed(self, writer: LocalBronzeWriter) -> None:
        receipt = writer.write(rows_for(2))
        assert writer.has_batch(receipt.batch_id)
        assert not writer.has_batch("0" * 64)
        assert writer.receipt_for("0" * 64) is None
        restored = writer.receipt_for(receipt.batch_id)
        assert restored is not None
        assert restored.already_present
        assert restored.batch_id == receipt.batch_id


class TestImmutability:
    """Bronze cannot be rewritten, and says so loudly."""

    def test_a_part_file_without_a_manifest_blocks_the_write(
        self, writer: LocalBronzeWriter
    ) -> None:
        # This is the crash-mid-write case: part files on disk, no manifest. Appending to it would
        # produce a partition whose contents no receipt describes.
        rows = rows_for(2)
        batch_id = batch_identity(rows)
        dt = from_epoch_ms(T0_MS).strftime("%Y-%m-%d")
        hour = from_epoch_ms(T0_MS).hour
        directory = writer.partition_path(dt, hour)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"part-{batch_id}.jsonl").write_text("{}\n", encoding="utf-8")
        with pytest.raises(BronzeError, match="refusing to overwrite"):
            writer.write(rows)

    def test_an_existing_batch_is_never_rewritten(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(2)
        receipt = writer.write(rows)
        before = (writer.root / receipt.files[0]).read_bytes()
        writer.write(rows)
        assert (writer.root / receipt.files[0]).read_bytes() == before


class TestReading:
    """Getting the rows back."""

    def test_partitions_are_listed_in_order(self, writer: LocalBronzeWriter) -> None:
        writer.write(rows_for(1, start_ts_ms=T0_MS + MS_PER_HOUR, lat=56.0))
        writer.write(rows_for(1))
        partitions = writer.partitions()
        assert len(partitions) == 2
        assert partitions == tuple(sorted(partitions))

    def test_an_absent_partition_reads_as_empty(self, writer: LocalBronzeWriter) -> None:
        assert writer.read_partition("2020-01-01", 3) == []

    def test_an_unknown_batch_reads_as_empty(self, writer: LocalBronzeWriter) -> None:
        assert writer.read_batch("0" * 64) == []

    def test_iter_rows_walks_every_partition(self, writer: LocalBronzeWriter) -> None:
        writer.write(rows_for(2))
        writer.write(rows_for(3, start_ts_ms=T0_MS + MS_PER_HOUR, lat=56.0))
        assert len(list(writer.iter_rows())) == 5

    def test_rows_read_back_identically(self, writer: LocalBronzeWriter) -> None:
        rows = rows_for(2)
        receipt = writer.write(rows)
        stored = writer.read_batch(receipt.batch_id)
        assert content_digest(stored) == content_digest(rows)

    def test_an_empty_dataset_reports_nothing(self, tmp_path: Path) -> None:
        writer = LocalBronzeWriter(tmp_path / "empty")
        assert writer.partitions() == ()
        assert writer.batch_ids() == ()
        assert writer.row_count() == 0


class TestVerification:
    """Reading Bronze back and checking it against its manifests."""

    def test_a_clean_dataset_verifies(self, writer: LocalBronzeWriter) -> None:
        writer.write(rows_for(3))
        writer.write(rows_for(2, start_ts_ms=T0_MS + MS_PER_HOUR, lat=56.0))
        report = writer.verify()
        assert report.ok
        assert report.batches_checked == 2
        assert report.rows_read == 5
        report.raise_for_mismatch()

    def test_a_truncated_partition_fails_verification(self, writer: LocalBronzeWriter) -> None:
        receipt = writer.write(rows_for(3))
        path = writer.root / receipt.files[0]
        lines = path.read_bytes().strip().split(b"\n")
        path.write_bytes(b"\n".join(lines[:2]) + b"\n")
        report = writer.verify()
        assert not report.ok
        assert "2 rows on disk" in report.mismatches[0]
        with pytest.raises(ProofFailure, match="does not match its manifests"):
            report.raise_for_mismatch()

    def test_an_altered_row_fails_verification(self, writer: LocalBronzeWriter) -> None:
        receipt = writer.write(rows_for(2))
        path = writer.root / receipt.files[0]
        lines = path.read_bytes().strip().split(b"\n")
        tampered = orjson.loads(lines[0])
        tampered["payload_hash"] = "0" * 64
        path.write_bytes(
            b"\n".join([orjson.dumps(tampered, option=orjson.OPT_SORT_KEYS), *lines[1:]]) + b"\n"
        )
        report = writer.verify()
        assert not report.ok
        assert any("content digest" in mismatch for mismatch in report.mismatches)

    def test_a_part_file_belonging_to_no_manifest_is_reported(
        self, writer: LocalBronzeWriter
    ) -> None:
        writer.write(rows_for(2))
        dt = from_epoch_ms(T0_MS).strftime("%Y-%m-%d")
        hour = from_epoch_ms(T0_MS).hour
        (writer.partition_path(dt, hour) / "part-orphan.jsonl").write_text("{}\n", encoding="utf-8")
        report = writer.verify()
        assert not report.ok
        assert any("belongs to no manifest" in mismatch for mismatch in report.mismatches)

    def test_swapped_rows_between_batches_are_caught(self, writer: LocalBronzeWriter) -> None:
        # The row count still matches, so only the identity recomputation catches this.
        first = writer.write(rows_for(2))
        writer.write(rows_for(2, start_ts_ms=T0_MS + MS_PER_HOUR, lat=56.0))
        path = writer.root / first.files[0]
        replacement = bronze_row(envelope(event_ts_ms=T0_MS + 7_200_000, lat=57.0))
        lines = path.read_bytes().strip().split(b"\n")
        path.write_bytes(
            b"\n".join([lines[0], orjson.dumps(replacement, option=orjson.OPT_SORT_KEYS)]) + b"\n"
        )
        report = writer.verify()
        assert not report.ok


class TestFingerprint:
    """One digest over the whole dataset, for the proof receipts."""

    def test_the_fingerprint_changes_when_a_batch_is_added(self, writer: LocalBronzeWriter) -> None:
        writer.write(rows_for(2))
        before = writer.fingerprint()
        writer.write(rows_for(2, start_ts_ms=T0_MS + MS_PER_HOUR, lat=56.0))
        assert writer.fingerprint() != before

    def test_the_fingerprint_is_stable_across_rereads(self, writer: LocalBronzeWriter) -> None:
        writer.write(rows_for(3))
        assert writer.fingerprint() == writer.fingerprint()

    def test_a_replayed_batch_does_not_change_the_fingerprint(
        self, writer: LocalBronzeWriter
    ) -> None:
        rows = rows_for(3)
        writer.write(rows)
        before = writer.fingerprint()
        writer.write(rows)
        assert writer.fingerprint() == before


class TestReceiptSerialisation:
    """Receipts round-trip through the manifest."""

    def test_a_receipt_round_trips(self) -> None:
        receipt = BronzeReceipt(
            batch_id="a" * 64,
            row_count=2,
            content_digest="b" * 64,
            partitions=("dt=2026-12-02/hour=00",),
            files=("dt=2026-12-02/hour=00/part-a.jsonl",),
            written_at_ms=WRITE_CLOCK_MS,
        )
        restored = BronzeReceipt.from_row(receipt.to_row(), already_present=True)
        assert restored.batch_id == receipt.batch_id
        assert restored.partitions == receipt.partitions
        assert restored.already_present

    def test_the_manifest_records_the_schema_version(self) -> None:
        receipt = BronzeReceipt(
            batch_id="a" * 64,
            row_count=0,
            content_digest="b" * 64,
            partitions=(),
            files=(),
            written_at_ms=0,
        )
        assert receipt.to_row()["bronze_schema_version"] == BRONZE_SCHEMA_VERSION
