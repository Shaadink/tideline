"""Tests for proof receipts.

A receipt has two jobs: carry everything needed to re-check a past verdict, and be impossible to
quietly edit afterwards. So the tests here check what a receipt records, that its digest depends on
the run rather than on when it was written, that the log detects its own alteration, and that the
honesty labels (architecture rule 9) survive every round trip.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from tideline.chaos.runner import ChaosRun, run_scenario
from tideline.common.errors import ProofFailure
from tideline.common.timeutil import FixedClock, from_epoch_ms
from tideline.oracle.pillars import (
    CheckResult,
    Pillar,
    PillarResult,
    ThreePillarProof,
    prove,
)
from tideline.oracle.receipts import (
    DATA_LABEL,
    GENESIS_HASH,
    LOCAL_LABEL,
    RECEIPT_DIRNAME,
    RECEIPT_SCHEMA_VERSION,
    ProofReceipt,
    ReceiptLog,
    build_receipt,
    read_receipts,
    receipt_dir,
    render_receipts,
    write_receipt,
)

pytestmark = pytest.mark.unit

ISSUED_MS = 1_764_633_600_000


def write_lines(path: Path, lines: list[str]) -> None:
    """Rewrite a JSONL file, standing in for someone editing receipts on disk."""
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def fixed_clock(offset_ms: int = 0) -> FixedClock:
    """A clock stopped at a known instant, so two receipts differ only where they should."""
    return FixedClock(from_epoch_ms(ISSUED_MS + offset_ms))


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> ChaosRun:
    """A completed run of the clean baseline scenario."""
    return run_scenario("s01", root=tmp_path_factory.mktemp("receipts-s01"))


@pytest.fixture(scope="module")
def proof(run: ChaosRun, tmp_path_factory: pytest.TempPathFactory) -> ThreePillarProof:
    """Its verdict."""
    return prove(run, replay_root=tmp_path_factory.mktemp("receipts-s01-replay"))


@pytest.fixture(scope="module")
def receipt(run: ChaosRun, proof: ThreePillarProof) -> ProofReceipt:
    """A receipt for the passing run."""
    return build_receipt(run, proof, clock=fixed_clock(), duration_ms=1234)


def failing_receipt(scenario: str = "s99") -> ProofReceipt:
    """A receipt recording a failed verdict, for the reporting tests."""
    return ProofReceipt(
        scenario=scenario,
        title="a scenario that did not hold",
        ok=False,
        seed=7,
        label=LOCAL_LABEL,
        data_label=DATA_LABEL,
        issued_at_ms=ISSUED_MS,
        truth_digest="a" * 64,
        scenario_digest="b" * 64,
        counts={"deliveries": 3},
        fingerprints={"effects": "c" * 64},
        params={"lateness_ms": 900_000},
        pillars=(
            PillarResult(
                pillar=Pillar.CONSERVATION,
                checks=(
                    CheckResult(
                        name="deliveries_dispositioned",
                        passed=False,
                        observed=2,
                        expected=3,
                        detail="one delivery vanished",
                    ),
                ),
            ),
        ),
    )


class TestBuildReceipt:
    """What a receipt records about a run."""

    def test_it_records_the_scenario_and_verdict(
        self, receipt: ProofReceipt, run: ChaosRun
    ) -> None:
        assert receipt.scenario == "s01"
        assert receipt.title == run.spec.title
        assert receipt.ok is True
        assert receipt.seed == run.spec.seed
        assert receipt.duration_ms == 1234

    def test_it_records_both_honesty_labels(self, receipt: ProofReceipt) -> None:
        # Rule 9: a number lifted out of a receipt must carry where it ran and what it ran on.
        assert receipt.label == LOCAL_LABEL
        assert receipt.data_label == DATA_LABEL

    def test_it_records_the_digests_the_proof_was_derived_from(
        self, receipt: ProofReceipt, run: ChaosRun
    ) -> None:
        assert receipt.truth_digest == run.ledger.digest()
        assert receipt.scenario_digest == run.spec.digest()
        assert receipt.fingerprints == run.fingerprints()

    def test_it_records_the_rule_constants_in_force(self, receipt: ProofReceipt) -> None:
        # Without these a receipt cannot be compared against a later run: a changed threshold
        # would look like a changed verdict.
        assert receipt.params["lateness_ms"] == 900_000
        assert receipt.params["dedup_window_ms"] > 0

    def test_it_records_the_counts_and_what_the_scenario_claims_to_prove(
        self, receipt: ProofReceipt, run: ChaosRun
    ) -> None:
        assert receipt.counts == run.counts()
        assert receipt.counts["deliveries"] > 0
        assert receipt.proves == run.spec.proves
        assert receipt.proves

    def test_it_keeps_every_pillar(self, receipt: ProofReceipt) -> None:
        assert len(receipt.pillars) == 3
        for pillar in Pillar:
            result = receipt.pillar(pillar)
            assert result is not None
            assert result.passed

    def test_it_records_what_was_injected(self, receipt: ProofReceipt) -> None:
        # s01 injects no faults, but the report still has to account for every planned delivery.
        assert receipt.injection["counts"] == {}
        assert receipt.injection["dropped"] == 0
        assert receipt.injection["delivered"] == receipt.injection["offered"] > 0

    def test_an_unrecorded_pillar_reads_as_absent(self) -> None:
        assert failing_receipt().pillar(Pillar.PARITY) is None

    def test_the_schema_version_is_stamped(self, receipt: ProofReceipt) -> None:
        assert receipt.receipt_schema_version == RECEIPT_SCHEMA_VERSION


class TestDigest:
    """A receipt's digest must depend on the run and nothing else."""

    def test_the_same_run_digests_the_same_at_a_different_time(
        self, run: ChaosRun, proof: ThreePillarProof, receipt: ProofReceipt
    ) -> None:
        later = build_receipt(run, proof, clock=fixed_clock(86_400_000))
        assert later.issued_at_ms != receipt.issued_at_ms
        assert later.digest == receipt.digest

    def test_a_different_fingerprint_digests_differently(self, receipt: ProofReceipt) -> None:
        altered = replace(receipt, fingerprints={**receipt.fingerprints, "effects": "0" * 64})
        assert altered.digest != receipt.digest

    def test_two_runs_of_one_scenario_agree_digest_for_digest(self, tmp_path: Path) -> None:
        # This is the property that makes a receipt worth keeping: a receipt from another day
        # that disagrees means something changed that nobody declared.
        first = run_scenario("s03", root=tmp_path / "a")
        second = run_scenario("s03", root=tmp_path / "b")
        first_proof = prove(first, replay_root=tmp_path / "a-replay")
        second_proof = prove(second, replay_root=tmp_path / "b-replay")
        one = build_receipt(first, first_proof, clock=fixed_clock())
        two = build_receipt(second, second_proof, clock=fixed_clock(5_000))
        assert one.digest == two.digest
        assert one.fingerprints == two.fingerprints


class TestRowForm:
    """Round-tripping a receipt through its stored form."""

    def test_the_row_is_json_serialisable(self, receipt: ProofReceipt) -> None:
        text = json.dumps(receipt.to_row(), sort_keys=True)
        assert json.loads(text)["scenario"] == "s01"

    def test_the_row_carries_a_readable_timestamp_and_the_equation(
        self, receipt: ProofReceipt
    ) -> None:
        row = receipt.to_row()
        assert row["issued_at"].endswith("Z")
        assert row["conservation_equation"].startswith("delivered = ")
        assert row["digest"] == receipt.digest

    def test_from_row_restores_the_record(self, receipt: ProofReceipt) -> None:
        restored = ProofReceipt.from_row(receipt.to_row())
        assert restored.scenario == receipt.scenario
        assert restored.ok == receipt.ok
        assert restored.label == LOCAL_LABEL
        assert restored.data_label == DATA_LABEL
        assert restored.fingerprints == receipt.fingerprints
        assert restored.digest == receipt.digest

    def test_from_row_does_not_rebuild_the_pillar_objects(self, receipt: ProofReceipt) -> None:
        # A stored receipt is evidence of a past verdict; re-deriving the verdict from the record
        # would be circular, so the live objects are deliberately not reconstructed.
        assert ProofReceipt.from_row(receipt.to_row()).pillars == ()

    def test_a_sparse_row_still_loads(self) -> None:
        restored = ProofReceipt.from_row({"scenario": "s01", "ok": True})
        assert restored.label == LOCAL_LABEL
        assert restored.counts == {}


class TestRender:
    """What `make proof` prints."""

    def test_a_passing_receipt_renders_its_labels_and_claims(self, receipt: ProofReceipt) -> None:
        text = receipt.render()
        assert LOCAL_LABEL in text
        assert DATA_LABEL in text
        assert "verdict: PASS" in text
        assert "0 unaccounted events" in text
        assert "parity with an independent DuckDB oracle" in text

    def test_a_failing_receipt_names_the_failing_check(self) -> None:
        text = failing_receipt().render()
        assert "verdict: FAIL" in text
        assert "deliveries_dispositioned" in text
        assert "observed 2" in text
        assert "expected 3" in text

    def test_several_receipts_render_with_a_verdict_line(self, receipt: ProofReceipt) -> None:
        text = render_receipts([receipt, failing_receipt()])
        assert "1/2 scenarios pass all three pillars [LOCAL]" in text
        assert text.count("verdict:") == 2

    def test_no_receipts_says_how_to_make_one(self) -> None:
        assert "make chaos" in render_receipts([])


class TestReceiptLog:
    """The chain, and what it refuses."""

    def test_an_empty_log_digests_to_genesis(self) -> None:
        log = ReceiptLog()
        assert len(log) == 0
        assert log.head is None
        assert log.digest() == GENESIS_HASH
        assert log.verify() == 0

    def test_appending_links_each_entry_to_the_last(self, receipt: ProofReceipt) -> None:
        log = ReceiptLog()
        first = log.append(receipt)
        second = log.append(failing_receipt())
        assert log.head == second
        entries = log.entries()
        assert entries[0]["prev_hash"] is None
        assert entries[1]["prev_hash"] == first
        assert log.verify() == 2

    def test_the_chain_cannot_be_edited_through_a_handed_out_copy(
        self, receipt: ProofReceipt
    ) -> None:
        log = ReceiptLog()
        log.append(failing_receipt())
        log.entries()[0]["payload"]["ok"] = True
        assert log.verify() == 1
        assert log.receipts()[0].ok is False

    def test_editing_a_recorded_verdict_on_disk_is_detected(
        self, receipt: ProofReceipt, tmp_path: Path
    ) -> None:
        path = tmp_path / "receipts.jsonl"
        log = ReceiptLog(path)
        log.append(failing_receipt())
        log.append(receipt)
        # Turning a FAIL into a PASS is the edit the chain exists to make impossible.
        lines = path.read_text(encoding="utf-8").splitlines()
        first = json.loads(lines[0])
        first["payload"]["ok"] = True
        lines[0] = json.dumps(first, sort_keys=True)
        write_lines(path, lines)
        with pytest.raises(ProofFailure, match="altered"):
            ReceiptLog(path).verify()

    def test_removing_an_entry_on_disk_is_detected(
        self, receipt: ProofReceipt, tmp_path: Path
    ) -> None:
        path = tmp_path / "receipts.jsonl"
        log = ReceiptLog(path)
        log.append(receipt)
        log.append(failing_receipt())
        log.append(failing_receipt("s98"))
        lines = path.read_text(encoding="utf-8").splitlines()
        write_lines(path, [lines[0], lines[2]])
        with pytest.raises(ProofFailure):
            ReceiptLog(path).verify()

    def test_the_latest_receipt_per_scenario_wins(self, receipt: ProofReceipt) -> None:
        log = ReceiptLog()
        log.append(failing_receipt("s01"))
        log.append(receipt)
        latest = log.latest()
        assert set(latest) == {"s01"}
        assert latest["s01"].ok is True

    def test_a_log_on_disk_survives_being_reopened(
        self, receipt: ProofReceipt, tmp_path: Path
    ) -> None:
        path = tmp_path / "nested" / "receipts.jsonl"
        head = ReceiptLog(path).append(receipt)
        reopened = ReceiptLog(path)
        assert reopened.path == path
        assert len(reopened) == 1
        assert reopened.head == head
        assert reopened.receipts()[0].scenario == "s01"
        # A second process appending must continue the same chain, not start a new one.
        reopened.append(failing_receipt())
        assert ReceiptLog(path).verify() == 2
        assert len(path.read_text(encoding="utf-8").splitlines()) == 2


class TestOnDisk:
    """Where receipts live and how they are read back."""

    def test_the_receipt_directory_hangs_off_the_data_directory(self, tmp_path: Path) -> None:
        assert receipt_dir(tmp_path) == tmp_path / RECEIPT_DIRNAME

    def test_writing_a_receipt_leaves_a_file_and_a_chain_entry(
        self, receipt: ProofReceipt, tmp_path: Path
    ) -> None:
        directory = receipt_dir(tmp_path)
        path = write_receipt(receipt, directory)
        assert path == directory / "s01.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["digest"] == receipt.digest
        assert stored["data_label"] == DATA_LABEL
        assert ReceiptLog(directory / "receipts.jsonl").verify() == 1

    def test_rewriting_a_scenario_replaces_its_file_and_appends_to_the_chain(
        self, receipt: ProofReceipt, tmp_path: Path
    ) -> None:
        directory = receipt_dir(tmp_path)
        write_receipt(failing_receipt("s01"), directory)
        write_receipt(receipt, directory)
        # The newest verdict is what the file says; the chain still holds both.
        assert read_receipts(directory)[0].ok is True
        assert len(ReceiptLog(directory / "receipts.jsonl")) == 2

    def test_receipts_read_back_in_scenario_order(
        self, receipt: ProofReceipt, tmp_path: Path
    ) -> None:
        directory = receipt_dir(tmp_path)
        write_receipt(failing_receipt("s02"), directory)
        write_receipt(receipt, directory)
        assert [item.scenario for item in read_receipts(directory)] == ["s01", "s02"]

    def test_an_empty_directory_reads_as_no_receipts(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        assert read_receipts(tmp_path) == []
