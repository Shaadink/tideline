"""Every bundled chaos scenario, through the real pipeline, proved by all three pillars.

This is the suite the nightly workflow and `make test-chaos` run, and the one that decides whether
TIDELINE's central claim is true today: 0 unaccounted events, 0 duplicate business effects, parity
with an independent DuckDB oracle.

Three rules this file keeps:

* **Nothing is skipped.** A scenario that cannot be proved fails; it is never marked expected.
* **Nothing is re-rolled.** The seed comes from the scenario file. A flaky chaos test is a bug in
  the pipeline or in the scenario, and the fix is never a different seed.
* **Each scenario must earn its place.** It is not enough that the proof passes: the scenario has
  to have actually produced the conditions it claims to test, or a passing run proves nothing.
  That is what the per-scenario expectations below check.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.chaos.generator import available_scenarios, load_scenario
from tideline.chaos.runner import ChaosRun, run_scenario
from tideline.ingest.dispositions import Disposition
from tideline.oracle.batch_oracle import build_oracle
from tideline.oracle.pillars import Pillar, ThreePillarProof, prove
from tideline.oracle.receipts import DATA_LABEL, LOCAL_LABEL, ReceiptLog, build_receipt

pytestmark = pytest.mark.chaos

SCENARIOS = available_scenarios()


def run_and_prove(scenario: str, root: Path) -> tuple[ChaosRun, ThreePillarProof]:
    """Run a scenario and prove it, the way the CLI does."""
    run = run_scenario(scenario, root=root / scenario)
    with build_oracle(run.ledger) as oracle:
        oracle.load_observed(run.observed_tables())
        oracle.assert_preconditions()
        proof = prove(run, oracle=oracle, replay_root=root / f"{scenario}-replay")
    return run, proof


Proved = dict[str, tuple[ChaosRun, ThreePillarProof]]


@pytest.fixture(scope="module")
def proved(tmp_path_factory: pytest.TempPathFactory) -> Proved:
    """Every scenario, run once and proved once, shared across the assertions below."""
    root = tmp_path_factory.mktemp("chaos")
    return {scenario: run_and_prove(scenario, root) for scenario in SCENARIOS}


class TestEveryScenario:
    """The claim itself."""

    def test_at_least_five_scenarios_are_bundled(self) -> None:
        # A shrinking chaos suite is the quietest way for a proof to stop meaning anything.
        assert len(SCENARIOS) >= 5
        assert list(SCENARIOS) == sorted(SCENARIOS)

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_all_three_pillars_hold(self, scenario: str, proved: Proved) -> None:
        _, proof = proved[scenario]
        proof.assert_ok()

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_nothing_is_unaccounted_for(self, scenario: str, proved: Proved) -> None:
        run, proof = proved[scenario]
        assert proof.result(Pillar.CONSERVATION).passed
        assert run.counter.unaccounted == 0
        assert run.counter.dispositioned == len(run.generated.deliveries)
        assert run.publish.unaccounted == 0

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_no_identity_has_two_live_effects(self, scenario: str, proved: Proved) -> None:
        run, _ = proved[scenario]
        run.publisher.sink.assert_no_duplicate_effects()

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_the_oracle_agrees_table_for_table(self, scenario: str, proved: Proved) -> None:
        run, _ = proved[scenario]
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            assert oracle.all_mismatches() == {
                "compare_dispositions": [],
                "compare_admitted": [],
                "compare_silence": [],
            }

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_the_truth_ledger_is_intact(self, scenario: str, proved: Proved) -> None:
        run, _ = proved[scenario]
        run.ledger.verify()
        run.ledger.assert_consistent()

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_a_second_run_agrees_fingerprint_for_fingerprint(
        self, scenario: str, tmp_path: Path, proved: Proved
    ) -> None:
        # Not the same as the replay inside pillar 2: this one starts from the scenario file
        # again, so it also covers the generator and the fault injector.
        run, _ = proved[scenario]
        again = run_scenario(scenario, root=tmp_path / "again")
        assert again.fingerprints() == run.fingerprints()
        assert again.counts() == run.counts()


class TestWhatEachScenarioActuallyExercised:
    """A scenario only proves something if it produced the conditions it claims to test."""

    def test_s01_is_a_clean_baseline(self, proved: Proved) -> None:
        run, _ = proved["s01"]
        counts = run.counter.counts
        assert counts[Disposition.ACCEPTED] == len(run.generated.deliveries)
        assert run.publisher.live_windows() == ()
        # No faults at all: the baseline exists to show the pipeline is quiet when the world is.
        assert run.extra["injection"]["counts"] == {}

    def test_s02_really_duplicated(self, proved: Proved) -> None:
        run, _ = proved["s02"]
        assert run.counter.counts.get(Disposition.DUPLICATE, 0) > 50
        # Every repeat is recognised, so Bronze holds one row per distinct fact.
        assert run.bronze.row_count() == run.counter.counts[Disposition.ACCEPTED]

    def test_s03_really_arrived_late_and_out_of_order(self, proved: Proved) -> None:
        run, _ = proved["s03"]
        assert run.counter.counts.get(Disposition.DEFERRED, 0) > 20
        arrival_order = [record.received_ts_ms for record in run.records]
        assert arrival_order != sorted(arrival_order), "s03 must not arrive in order"
        # The watermark is monotone even though the stream is not.
        watermarks = [batch.split.watermark_after_ms for batch in run.batches]
        assert watermarks == sorted(watermarks)

    def test_s04_really_went_dark_and_really_retracted(self, proved: Proved) -> None:
        run, _ = proved["s04"]
        live = run.publisher.live_windows()
        assert len(live) == 2, [window.vessel_key for window in live]
        assert all(window.confirmed for window in live)
        # One hull's hole was backfilled from the middle, which withdraws a published finding:
        # the hardest case, because the finding was already true when it was published.
        retracted = [window for window in run.publisher.windows() if window.retracted]
        assert retracted, "s04 must exercise a retraction"
        assert len(run.publisher.corrector.log) > 0

    def test_s05_really_was_malformed_collided_and_misrouted(self, proved: Proved) -> None:
        run, _ = proved["s05"]
        counts = run.counter.counts
        assert counts.get(Disposition.QUARANTINED, 0) > 0
        assert counts.get(Disposition.ID_COLLISION, 0) > 0
        assert counts.get(Disposition.POLICY_REJECTED, 0) > 0
        # Both sides of a collision are kept: the evidence is the disagreement itself.
        assert (
            run.bronze.row_count()
            == counts[Disposition.ACCEPTED] + counts[Disposition.ID_COLLISION]
        )

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_each_scenario_declares_what_it_proves(self, scenario: str) -> None:
        spec = load_scenario(scenario)
        assert spec.title
        assert spec.proves, f"{scenario} claims nothing"
        assert spec.seed


class TestReceipts:
    """What the run leaves behind for someone who was not there."""

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_a_receipt_is_issued_with_its_honesty_labels(
        self, scenario: str, proved: Proved
    ) -> None:
        run, proof = proved[scenario]
        receipt = build_receipt(run, proof)
        assert receipt.ok
        assert receipt.label == LOCAL_LABEL
        assert receipt.data_label == DATA_LABEL
        assert receipt.truth_digest == run.ledger.digest()
        assert len(receipt.pillars) == 3

    def test_the_receipts_chain(self, proved: Proved, tmp_path: Path) -> None:
        log = ReceiptLog(tmp_path / "receipts.jsonl")
        for run, proof in proved.values():
            log.append(build_receipt(run, proof))
        assert log.verify() == len(SCENARIOS)
        assert set(log.latest()) == set(SCENARIOS)
        assert all(receipt.ok for receipt in log.latest().values())
