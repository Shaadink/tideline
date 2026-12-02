"""Tests for the three-pillar proof.

The most important tests in this file are the ones that make the proof *fail*. A proof that cannot
fail is decoration, so each pillar is checked twice: once against a faithful run, and once against
a run whose output has been damaged in the specific way that pillar exists to catch.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tideline.chaos.runner import ChaosRun, run_scenario
from tideline.common.errors import ProofFailure
from tideline.oracle.batch_oracle import build_oracle
from tideline.oracle.pillars import (
    CheckResult,
    Pillar,
    PillarResult,
    ThreePillarProof,
    check_conservation,
    check_idempotence,
    check_parity,
    conservation_equation,
    disposition_breakdown,
    prove,
)

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def clean_run(tmp_path_factory: pytest.TempPathFactory) -> ChaosRun:
    """A faithful run of the clean baseline scenario."""
    return run_scenario("s01", root=tmp_path_factory.mktemp("pillars-s01"))


@pytest.fixture(scope="module")
def clean_proof(clean_run: ChaosRun, tmp_path_factory: pytest.TempPathFactory) -> ThreePillarProof:
    """The verdict on the faithful run."""
    return prove(clean_run, replay_root=tmp_path_factory.mktemp("pillars-s01-replay"))


@pytest.fixture(scope="module")
def dark_run(tmp_path_factory: pytest.TempPathFactory) -> ChaosRun:
    """A run of the scenario that plants dark gaps, so parity has findings to compare."""
    return run_scenario("s04", root=tmp_path_factory.mktemp("pillars-s04"))


class TestAFaithfulRun:
    """All three pillars hold for a pipeline that behaved."""

    def test_the_proof_passes(self, clean_proof: ThreePillarProof) -> None:
        clean_proof.assert_ok()
        assert clean_proof.ok
        assert clean_proof.failures == ()

    def test_all_three_pillars_are_evaluated(self, clean_proof: ThreePillarProof) -> None:
        assert {result.pillar for result in clean_proof.results} == set(Pillar)

    def test_every_pillar_ran_more_than_one_check(self, clean_proof: ThreePillarProof) -> None:
        # A pillar with a single check would be a slogan rather than a proof.
        for result in clean_proof.results:
            assert len(result.checks) >= 2, result.pillar

    def test_the_summary_names_each_pillar(self, clean_proof: ThreePillarProof) -> None:
        summary = clean_proof.summary()
        assert summary.startswith("s01:")
        for pillar in Pillar:
            assert f"{pillar}=pass" in summary

    def test_a_pillar_can_be_looked_up(self, clean_proof: ThreePillarProof) -> None:
        assert clean_proof.result(Pillar.PARITY).passed
        with pytest.raises(KeyError):
            clean_proof.result("NOT_A_PILLAR")  # type: ignore[arg-type]

    def test_the_row_form_carries_the_claims(self, clean_proof: ThreePillarProof) -> None:
        row = clean_proof.to_row()
        assert row["ok"] is True
        claims = {entry["claim"] for entry in row["pillars"]}
        assert "0 unaccounted events" in claims
        assert "0 duplicate business effects" in claims

    def test_each_check_reports_itself(self, clean_proof: ThreePillarProof) -> None:
        for result in clean_proof.results:
            for check in result.checks:
                assert check.to_row()["name"] == check.name
                assert check.to_row()["passed"] is True


class TestConservation:
    """Pillar 1 catches silent loss."""

    def test_a_faithful_run_loses_nothing(self, clean_run: ChaosRun) -> None:
        result = check_conservation(clean_run)
        assert result.passed
        assert result.detail["equation"]

    def test_a_delivery_with_no_disposition_is_caught(self, clean_run: ChaosRun) -> None:
        # The run really produced one disposition per delivery; pretend one more delivery was
        # generated than the boundary ever saw, which is exactly a silently dropped row.
        damaged = replace(
            clean_run,
            generated=replace(
                clean_run.generated,
                deliveries=(*clean_run.generated.deliveries, clean_run.generated.deliveries[0]),
            ),
        )
        result = check_conservation(damaged)
        assert not result.passed
        assert "deliveries_dispositioned" in {check.name for check in result.failures}

    def test_a_missing_bronze_row_is_caught(self, tmp_path: Path) -> None:
        # Deleting a part file is the crudest possible loss, and the one a conservation pillar
        # exists to make impossible to miss.
        run = run_scenario("s01", root=tmp_path / "s01")
        before = run.bronze.row_count()
        part = sorted(run.bronze.root.rglob("part-*.jsonl"))[0]
        part.unlink()
        assert run.bronze.row_count() < before
        result = check_conservation(run)
        assert not result.passed
        assert "bronze_rows_match_fact_dispositions" in {check.name for check in result.failures}

    def test_the_equation_names_every_disposition(self, clean_run: ChaosRun) -> None:
        equation = conservation_equation()
        for name in disposition_breakdown(clean_run):
            assert name.lower() in equation

    def test_the_breakdown_includes_the_zeros(self, clean_run: ChaosRun) -> None:
        # A dashboard that hides a disposition because it was zero this run would make a new
        # failure mode look like an old one.
        breakdown = disposition_breakdown(clean_run)
        assert len(breakdown) == 6
        assert breakdown["QUARANTINED"] == 0
        assert breakdown["ACCEPTED"] > 0

    def test_a_run_with_faults_still_conserves(self, dark_run: ChaosRun) -> None:
        assert check_conservation(dark_run).passed


class TestIdempotence:
    """Pillar 2 catches work done twice, and output that is not a function of its input."""

    def test_a_faithful_run_is_idempotent(self, clean_proof: ThreePillarProof) -> None:
        result = clean_proof.result(Pillar.IDEMPOTENCE)
        assert result.passed
        assert any(check.name.startswith("replay_fingerprint_") for check in result.checks)

    def test_every_stage_is_fingerprinted_against_the_replay(
        self, clean_proof: ThreePillarProof
    ) -> None:
        names = {check.name for check in clean_proof.result(Pillar.IDEMPOTENCE).checks}
        for stage in ("truth", "dispositions", "bronze", "silver", "events", "effects"):
            assert f"replay_fingerprint_{stage}" in names

    def test_replaying_bronze_adds_no_rows(self, clean_run: ChaosRun, tmp_path: Path) -> None:
        result = check_idempotence(clean_run, replay_root=tmp_path / "replay")
        names = {check.name for check in result.checks}
        assert "bronze_row_count_stable_under_replay" in names
        assert "effects_digest_stable_under_bronze_replay" in names
        assert "bronze_batch_replay_wrote_again" not in names
        assert result.passed

    def test_a_duplicate_live_effect_is_caught(self, tmp_path: Path) -> None:
        run = run_scenario("s04", root=tmp_path / "s04")
        sink = run.publisher.sink
        live = sink.live_effects()[0]
        # Only a corrupted sink can reach this state: merge() supersedes the previous version.
        # Reaching past it is the point - the pillar must notice if a sink ever stops doing that.
        twin = replace(live, version=live.version + 1)
        sink._rows[twin.key] = twin
        sink._live[twin.identity] = twin.version
        result = check_idempotence(run, replay_root=tmp_path / "s04-replay")
        assert not result.passed
        failed = {check.name for check in result.failures}
        assert "no_duplicate_live_effects" in failed

    def test_a_non_deterministic_run_fails_the_fingerprint_check(
        self, clean_run: ChaosRun, tmp_path: Path
    ) -> None:
        # Stand in for a pipeline whose output depends on something other than its input: one
        # Silver row differs from what a second run over the same deliveries produces.
        damaged = replace(
            clean_run,
            silver=(replace(clean_run.silver[0], payload_hash="0" * 64), *clean_run.silver[1:]),
        )
        result = check_idempotence(damaged, replay_root=tmp_path / "replay2")
        assert not result.passed
        assert "replay_fingerprint_silver" in {check.name for check in result.failures}

    def test_the_replay_root_is_reported(self, clean_run: ChaosRun, tmp_path: Path) -> None:
        root = tmp_path / "named-replay"
        result = check_idempotence(clean_run, replay_root=root)
        assert result.detail["replay_root"] == str(root)
        assert root.exists()


class TestParity:
    """Pillar 3 catches a pipeline that disagrees with an independent recomputation."""

    def test_a_faithful_run_agrees_with_the_oracle(self, clean_run: ChaosRun) -> None:
        with build_oracle(clean_run.ledger) as oracle:
            oracle.load_observed(clean_run.observed_tables())
            result = check_parity(clean_run, oracle)
        assert result.passed
        assert result.detail["expected_windows"] == 0

    def test_a_dark_scenario_agrees_window_for_window(self, dark_run: ChaosRun) -> None:
        with build_oracle(dark_run.ledger) as oracle:
            oracle.load_observed(dark_run.observed_tables())
            result = check_parity(dark_run, oracle)
        assert result.passed
        assert result.detail["expected_windows"] == result.detail["live_windows"] > 0

    def test_a_fabricated_finding_fails_parity(self, tmp_path: Path) -> None:
        run = run_scenario("s01", root=tmp_path / "s01")
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            # A false positive is the cheapest failure to simulate and the most expensive to ship.
            oracle.connection.execute(
                "insert into observed_findings values "
                "('fake', 'DARK_GAP', 'imo:9123453', 219000101, 1, 2, 1, 1, true, false)"
            )
            result = check_parity(run, oracle)
        assert not result.passed
        assert "compare_silence" in {check.name for check in result.failures}

    def test_a_declared_silence_that_went_undetected_fails_parity(self, tmp_path: Path) -> None:
        # The scenario planted dark gaps; if the oracle's expectation set does not contain them,
        # the scenario proves nothing and must say so rather than quietly passing.
        run = run_scenario("s04", root=tmp_path / "s04")
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            oracle.connection.execute("delete from expected_silence")
            result = check_parity(run, oracle)
        assert not result.passed
        names = {check.name for check in result.failures}
        assert any(name.startswith("declared_silence_detected") for name in names)

    def test_a_missing_disposition_row_fails_parity(self, tmp_path: Path) -> None:
        run = run_scenario("s01", root=tmp_path / "s01")
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            oracle.connection.execute("delete from observed_dispositions where rowid = 0")
            result = check_parity(run, oracle)
        assert not result.passed
        assert "compare_dispositions" in {check.name for check in result.failures}

    def test_disposition_counts_are_compared(self, tmp_path: Path) -> None:
        run = run_scenario("s05", root=tmp_path / "s05")
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            result = check_parity(run, oracle)
        counts = next(check for check in result.checks if check.name == "disposition_counts_agree")
        assert counts.passed
        assert counts.observed == counts.expected
        # s05 is the malformed-payload scenario: it must actually produce more than one kind.
        assert len(counts.observed) > 1


class TestProve:
    """The whole proof, including the oracle it builds for itself."""

    def test_prove_builds_its_own_oracle(self, tmp_path: Path) -> None:
        run = run_scenario("s02", root=tmp_path / "s02")
        proof = prove(run, replay_root=tmp_path / "s02-replay")
        proof.assert_ok()
        assert proof.scenario == "s02"

    def test_prove_accepts_a_caller_s_oracle(self, tmp_path: Path) -> None:
        run = run_scenario("s03", root=tmp_path / "s03")
        with build_oracle(run.ledger) as oracle:
            oracle.load_observed(run.observed_tables())
            proof = prove(run, oracle=oracle, replay_root=tmp_path / "s03-replay")
            # The oracle is still usable: prove() must not close what it did not open.
            assert oracle.expected_dispositions()
        assert proof.ok


class TestVerdict:
    """How a failure is reported."""

    def test_a_failing_proof_names_its_pillars_and_checks(self) -> None:
        failing = ThreePillarProof(
            scenario="t08",
            results=(
                PillarResult(
                    pillar=Pillar.CONSERVATION,
                    checks=(
                        CheckResult(name="all_good", passed=True),
                        CheckResult(
                            name="lost_a_row", passed=False, observed=1, expected=0, detail="why"
                        ),
                    ),
                ),
            ),
        )
        assert not failing.ok
        assert len(failing.failures) == 1
        with pytest.raises(ProofFailure) as caught:
            failing.assert_ok()
        message = str(caught.value)
        assert "CONSERVATION" in message
        assert "lost_a_row" in message
        assert "FAIL" in failing.summary()

    def test_each_pillar_states_its_claim(self) -> None:
        assert Pillar.CONSERVATION.claim == "0 unaccounted events"
        assert Pillar.IDEMPOTENCE.claim == "0 duplicate business effects"
        assert "DuckDB oracle" in Pillar.PARITY.claim
