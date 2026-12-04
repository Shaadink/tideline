"""Tests for the command line (module 6).

The CLI is what the Makefile promises, so these tests run the real commands through typer's
runner: no mocked pipeline, no fake receipts. Two things matter beyond "it printed something":
the exit code, because CI and the nightly chaos workflow read nothing else, and the honesty labels
on everything it prints.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.conftest import REPO_ROOT
from tideline.cli import app
from tideline.common.config import get_settings
from tideline.common.errors import AdapterError
from tideline.ingest import live
from tideline.oracle.receipts import DATA_LABEL, LOCAL_LABEL, ReceiptLog, receipt_dir

pytestmark = pytest.mark.unit

runner = CliRunner()


def live_snapshot() -> dict:
    """Return a captured Digitraffic snapshot, trimmed to keep the CLI tests quick."""
    path = REPO_ROOT / "tests" / "fixtures" / "live" / "digitraffic_snapshot_1.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["features"] = document["features"][:12]
    return document


def dma_csv(*, rows: int = 4) -> str:
    """Return a small SYNTHETIC DMA-format CSV, timestamped relative to now.

    Relative rather than fixed: the boundary refuses an event time more than a day from now, and a
    fixture with a hard-coded date would start failing on its own one morning.
    """
    header = (
        "# Timestamp,Type of mobile,MMSI,Latitude,Longitude,Navigational status,ROT,SOG,COG,"
        "Heading,IMO,Callsign,Name,Ship type,Cargo type,Width,Length,"
        "Type of position fixing device,Draught,Destination,ETA,Data source type,A,B,C,D"
    )
    start = datetime.now(UTC) - timedelta(hours=1)
    lines = [header]
    for index in range(rows):
        stamp = (start + timedelta(minutes=index)).strftime("%d/%m/%Y %H:%M:%S")
        lines.append(
            f"{stamp},Class A,219000001,55.6761{index},12.5683{index},Under way using engine,"
            "0.0,11.4,183.2,183,9074729,OZSV,SYNTHETIC EDMONTON,Tanker,Unknown,32,200,GPS,12.5,"
            f"ROTTERDAM,{stamp},AIS,100,100,16,16"
        )
    return "\n".join(lines) + "\n"


@pytest.fixture
def data_dir() -> Path:
    """The temporary data directory the hermetic environment points settings at."""
    return get_settings().data_dir


class TestScenarios:
    """`tideline scenarios` - what can be run, and what each scenario claims."""

    def test_it_lists_every_bundled_scenario_with_its_claims(self) -> None:
        result = runner.invoke(app, ["scenarios"])
        assert result.exit_code == 0, result.output
        for name in ("s01", "s02", "s03", "s04", "s05"):
            assert name in result.output
        # Each scenario has to say what it proves, or a green run means nothing.
        assert result.output.count("      - ") >= 10


class TestChaos:
    """`make chaos S=sNN` - one scenario, proved."""

    def test_a_passing_scenario_exits_zero_and_prints_a_labelled_receipt(
        self, data_dir: Path
    ) -> None:
        result = runner.invoke(app, ["chaos", "--scenario", "s01"])
        assert result.exit_code == 0, result.output
        assert LOCAL_LABEL in result.output
        assert DATA_LABEL in result.output
        assert "verdict: PASS" in result.output
        assert "CONSERVATION" in result.output
        assert "IDEMPOTENCE" in result.output
        assert "PARITY" in result.output
        assert "receipt:" in result.output

    def test_it_writes_a_receipt_and_chains_it(self, data_dir: Path) -> None:
        assert runner.invoke(app, ["chaos", "-s", "s01"]).exit_code == 0
        directory = receipt_dir(data_dir)
        stored = json.loads((directory / "s01.json").read_text(encoding="utf-8"))
        assert stored["ok"] is True
        assert stored["scenario"] == "s01"
        assert stored["data_label"] == DATA_LABEL
        assert stored["counts"]["deliveries"] > 0
        assert ReceiptLog(directory / "receipts.jsonl").verify() == 1

    def test_it_writes_the_truth_ledger_the_proof_was_derived_from(self, data_dir: Path) -> None:
        # Without the ledger on disk the receipt's digests cannot be re-checked later.
        assert runner.invoke(app, ["chaos", "-s", "s01"]).exit_code == 0
        truth = data_dir / "chaos" / "s01" / "truth"
        assert (truth / "truth_facts.jsonl").is_file()
        assert (truth / "_chain.jsonl").is_file()
        manifest = json.loads((truth / "manifest.json").read_text(encoding="utf-8"))
        stored = json.loads((receipt_dir(data_dir) / "s01.json").read_text(encoding="utf-8"))
        assert manifest["digest"] == stored["truth_digest"]

    def test_running_the_same_scenario_twice_in_a_row_works(self, data_dir: Path) -> None:
        # Bronze refuses to overwrite a partition, which is right in production and a nuisance for
        # a command you run twice, so the run directory is cleared first.
        assert runner.invoke(app, ["chaos", "-s", "s01"]).exit_code == 0
        second = runner.invoke(app, ["chaos", "-s", "s01"])
        assert second.exit_code == 0, second.output
        assert len(ReceiptLog(receipt_dir(data_dir) / "receipts.jsonl")) == 2

    def test_no_keep_removes_the_run_directory(self, data_dir: Path) -> None:
        result = runner.invoke(app, ["chaos", "-s", "s01", "--no-keep"])
        assert result.exit_code == 0, result.output
        assert not (data_dir / "chaos" / "s01").exists()
        # The receipt outlives the run directory, which is the point of writing one.
        assert (receipt_dir(data_dir) / "s01.json").is_file()

    def test_a_custom_runs_directory_is_used(self, tmp_path: Path) -> None:
        runs = tmp_path / "elsewhere"
        result = runner.invoke(app, ["chaos", "-s", "s01", "--runs-dir", str(runs)])
        assert result.exit_code == 0, result.output
        assert (runs / "s01" / "bronze").is_dir()

    def test_an_unknown_scenario_fails_with_a_named_cause(self) -> None:
        result = runner.invoke(app, ["chaos", "-s", "s99"])
        assert result.exit_code == 2
        assert "s99" in result.output
        # The error has to name what does exist, or the operator is left guessing.
        assert "s01" in result.output

    @pytest.mark.parametrize("scenario", ["s02", "s03", "s04", "s05"])
    def test_every_bundled_scenario_passes_through_the_cli(self, scenario: str) -> None:
        result = runner.invoke(app, ["chaos", "-s", scenario])
        assert result.exit_code == 0, result.output
        assert "verdict: PASS" in result.output


class TestProof:
    """`make proof` - what was proved, read back from disk."""

    def test_with_no_receipts_it_says_how_to_make_one(self) -> None:
        result = runner.invoke(app, ["proof"])
        assert result.exit_code == 0
        assert "make chaos" in result.output

    def test_it_prints_every_receipt_with_a_verdict_line(self) -> None:
        assert runner.invoke(app, ["chaos", "-s", "s01"]).exit_code == 0
        assert runner.invoke(app, ["chaos", "-s", "s04"]).exit_code == 0
        result = runner.invoke(app, ["proof"])
        assert result.exit_code == 0, result.output
        assert "2/2 scenarios pass all three pillars [LOCAL]" in result.output
        assert "s01" in result.output
        assert "s04" in result.output

    def test_a_recorded_failure_makes_it_exit_nonzero(self, data_dir: Path) -> None:
        # CI reads the exit code, not the text: a stored FAIL must still fail the command.
        assert runner.invoke(app, ["chaos", "-s", "s01"]).exit_code == 0
        path = receipt_dir(data_dir) / "s01.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored["ok"] = False
        path.write_text(json.dumps(stored), encoding="utf-8")
        result = runner.invoke(app, ["proof"])
        assert result.exit_code == 1
        assert "verdict: FAIL" in result.output
        assert "0/1 scenarios pass" in result.output


class TestOracle:
    """`make oracle` - the independent recomputation, and every disagreement it finds."""

    def test_it_reports_each_comparison_and_exits_zero(self, tmp_path: Path) -> None:
        database = tmp_path / "oracle.duckdb"
        result = runner.invoke(app, ["oracle", "-s", "s01", "--database", str(database)])
        assert result.exit_code == 0, result.output
        assert "compare_dispositions: 0 disagreement(s)" in result.output
        assert "compare_admitted: 0 disagreement(s)" in result.output
        assert "compare_silence: 0 disagreement(s)" in result.output
        assert database.is_file()

    def test_the_oracle_file_is_queryable_afterwards(self, tmp_path: Path) -> None:
        # The file is the artefact an investigator opens to see why a run disagreed, so it has to
        # survive the command rather than live only in memory.
        import duckdb

        database = tmp_path / "oracle.duckdb"
        result = runner.invoke(app, ["oracle", "-s", "s04", "--database", str(database)])
        assert result.exit_code == 0, result.output
        with duckdb.connect(str(database), read_only=True) as connection:
            tables = {row[0] for row in connection.execute("show tables").fetchall()}
        assert "truth_facts" in tables
        assert "expected_silence" in tables
        assert "observed_findings" in tables

    def test_it_defaults_to_the_configured_duckdb_directory(self, data_dir: Path) -> None:
        result = runner.invoke(app, ["oracle", "-s", "s01"])
        assert result.exit_code == 0, result.output
        assert (get_settings().duckdb_path.parent / "s01.duckdb").is_file()


class TestIngestLive:
    """`make ingest-live` - the live feed, bounded so the command ends with a proof.

    The network is replaced by a captured snapshot: a CLI test that depended on Fintraffic being
    up would fail for reasons nobody here can fix. The real endpoint has its own integration test.
    """

    def test_it_polls_the_feed_and_reports_what_reached_gold(
        self, monkeypatch: pytest.MonkeyPatch, data_dir: Path
    ) -> None:
        document = live_snapshot()
        monkeypatch.setattr(live, "fetch_snapshot", lambda **_kwargs: document)
        result = runner.invoke(app, ["ingest-live", "--polls", "2", "--interval", "0.01"])
        assert result.exit_code == 0, result.output
        assert "polled 2 times" in result.output
        assert "codes in gold.vessel_alerts" in result.output
        receipt = json.loads(
            (data_dir / "live" / "digitraffic" / "pipeline_receipt.json").read_text(
                encoding="utf-8"
            )
        )
        assert receipt["offered"] == 2 * len(document["features"])
        assert receipt["unaccounted"] == 0

    def test_a_feed_outage_is_reported_rather_than_crashing_the_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(**_kwargs: object) -> dict:
            raise AdapterError("synthetic outage", source="digitraffic")

        monkeypatch.setattr(live, "fetch_snapshot", explode)
        result = runner.invoke(app, ["ingest-live", "--polls", "2", "--interval", "0.01"])
        assert result.exit_code == 0, result.output
        assert "poll(s) failed and were recorded as provider outages" in result.output
        assert "outage " in result.output

    def test_a_source_that_is_not_live_is_refused(self) -> None:
        result = runner.invoke(app, ["ingest-live", "--source", "dma"])
        assert result.exit_code == 2
        assert "not a live source" in result.output

    def test_a_live_stream_without_a_poller_says_so_instead_of_doing_nothing(self) -> None:
        # aisstream is a websocket feed. Pretending to poll it would be worse than refusing.
        result = runner.invoke(app, ["ingest-live", "--source", "aisstream"])
        assert result.exit_code == 2
        assert "only digitraffic polls today" in result.output


class TestReplay:
    """`make replay` - a historical file through the same pipeline the live feed uses."""

    def test_it_replays_a_file_and_accounts_for_every_row(self, tmp_path: Path) -> None:
        path = tmp_path / "aisdk-sample.csv"
        path.write_text(dma_csv(), encoding="utf-8")
        result = runner.invoke(
            app, ["replay", "--path", str(path), "--speed", "0", "--batch-size", "2"]
        )
        assert result.exit_code == 0, result.output
        assert "replaying" in result.output
        assert "replay: batches=" in result.output
        assert "ACCEPTED:" in result.output

    def test_the_limit_stops_it_early(self, tmp_path: Path) -> None:
        path = tmp_path / "aisdk-sample.csv"
        path.write_text(dma_csv(rows=10), encoding="utf-8")
        result = runner.invoke(app, ["replay", "--path", str(path), "--speed", "0", "--limit", "3"])
        assert result.exit_code == 0, result.output
        assert "offered=3" in result.output

    def test_with_no_file_it_says_where_to_put_one_rather_than_downloading_gigabytes(
        self,
    ) -> None:
        result = runner.invoke(app, ["replay", "--speed", "0"])
        assert result.exit_code == 2
        assert "Nothing is downloaded for you" in result.output

    def test_a_path_that_does_not_exist_is_refused(self, tmp_path: Path) -> None:
        result = runner.invoke(app, ["replay", "--path", str(tmp_path / "absent.csv")])
        assert result.exit_code == 2
        assert "no dma file found" in result.output

    def test_a_source_that_reads_no_files_is_refused(self) -> None:
        result = runner.invoke(app, ["replay", "--source", "digitraffic"])
        assert result.exit_code == 2
        assert "not a historical source" in result.output

    def test_a_batch_size_that_is_not_positive_is_refused(self, tmp_path: Path) -> None:
        result = runner.invoke(app, ["replay", "--batch-size", "0"])
        assert result.exit_code == 2
        assert "--batch-size must be positive" in result.output


class TestShell:
    """The shape of the command line itself."""

    def test_with_no_arguments_it_prints_help_rather_than_doing_something(self) -> None:
        result = runner.invoke(app, [])
        assert "chaos" in result.output
        assert "proof" in result.output
        assert "oracle" in result.output
        assert "scenarios" in result.output
        assert "ingest-live" in result.output
        assert "replay" in result.output

    def test_an_unknown_command_is_an_error(self) -> None:
        assert runner.invoke(app, ["sail"]).exit_code != 0
