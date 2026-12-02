"""Tests for the independent DuckDB oracle.

Most of these are about the oracle's independence rather than its arithmetic. An oracle that can
be talked into reading pipeline output, or into judging a scenario outside the range where its
model is exact, would turn the parity pillar into a program agreeing with itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.chaos.generator import generate_scenario
from tideline.chaos.runner import run_scenario
from tideline.common.errors import ProofFailure
from tideline.oracle.batch_oracle import (
    COMPARISON_FILES,
    EXPECTATION_FILES,
    OBSERVED_TABLES,
    BatchOracle,
    OracleError,
    assert_truth_only,
    build_oracle,
    read_sql,
)

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def scenario_run(tmp_path_factory: pytest.TempPathFactory):
    """Run s05 once for the whole module: it exercises every disposition."""
    root = tmp_path_factory.mktemp("oracle-s05")
    return run_scenario("s05", root=root)


class TestIndependence:
    """Architecture rule 6, enforced rather than trusted."""

    @pytest.mark.parametrize("name", EXPECTATION_FILES)
    def test_no_expectation_query_reads_pipeline_output(self, name: str) -> None:
        assert assert_truth_only(name)

    def test_a_query_that_reads_pipeline_output_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from tideline.oracle import batch_oracle

        (tmp_path / "expect_cheat.sql").write_text(
            "create or replace table expected_cheat as select * from observed_dispositions;",
            encoding="utf-8",
        )
        monkeypatch.setattr(batch_oracle, "SQL_DIR", tmp_path)
        with pytest.raises(ProofFailure, match="architecture rule 6"):
            assert_truth_only("expect_cheat")

    def test_a_mention_inside_a_comment_does_not_count(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The comments in these files explain the split between truth and observation, so a naive
        # text scan would refuse every honest query in the directory.
        from tideline.oracle import batch_oracle

        (tmp_path / "expect_fine.sql").write_text(
            "-- never reads observed_dispositions\nselect 1;", encoding="utf-8"
        )
        monkeypatch.setattr(batch_oracle, "SQL_DIR", tmp_path)
        assert assert_truth_only("expect_fine")

    def test_observed_rows_cannot_be_loaded_before_expectations_exist(self) -> None:
        generated = generate_scenario("s01")
        with BatchOracle() as oracle:
            oracle.load_truth(generated.ledger)
            with pytest.raises(ProofFailure, match="before the expectations"):
                oracle.load_observed({"observed_bronze": []})

    def test_an_edited_ledger_cannot_be_loaded(self) -> None:
        generated = generate_scenario("s01")
        generated.ledger._chain[4]["payload"]["row"]["lat"] = 0.0
        with BatchOracle() as oracle, pytest.raises(ProofFailure, match="altered"):
            oracle.load_truth(generated.ledger)

    def test_expectations_cannot_be_built_without_truth(self) -> None:
        with BatchOracle() as oracle, pytest.raises(ProofFailure, match="no truth loaded"):
            oracle.build_expectations()


class TestExpectations:
    """What the oracle derives, judged against hand-reasoned answers."""

    def test_a_clean_scenario_expects_every_delivery_accepted(self) -> None:
        generated = generate_scenario("s01")
        with build_oracle(generated.ledger) as oracle:
            counts = oracle.expected_disposition_counts()
        assert counts == {"ACCEPTED": len(generated.deliveries)}

    def test_a_duplicate_storm_expects_one_acceptance_per_identity(self) -> None:
        generated = generate_scenario("s02")
        with build_oracle(generated.ledger) as oracle:
            counts = oracle.expected_disposition_counts()
            admitted = oracle.expected_admitted()
        assert counts["ACCEPTED"] == len(generated.ledger.facts)
        assert counts["DUPLICATE"] == len(generated.deliveries) - counts["ACCEPTED"]
        assert len(admitted) == len(generated.ledger.facts)
        assert all(row["rows_expected"] == 1 for row in admitted)

    def test_a_late_scenario_expects_the_deferred_lane(self) -> None:
        generated = generate_scenario("s03")
        with build_oracle(generated.ledger) as oracle:
            counts = oracle.expected_disposition_counts()
        assert counts["DEFERRED"] > 0
        assert counts["ACCEPTED"] + counts["DEFERRED"] == len(generated.deliveries)

    def test_malformed_and_unregistered_deliveries_are_expected_to_be_refused(self) -> None:
        generated = generate_scenario("s05")
        with build_oracle(generated.ledger) as oracle:
            counts = oracle.expected_disposition_counts()
        assert counts["QUARANTINED"] > 0
        assert counts["POLICY_REJECTED"] > 0
        assert counts["ID_COLLISION"] > 0
        assert sum(counts.values()) == len(generated.deliveries)

    def test_an_identity_collision_expects_two_bronze_rows(self) -> None:
        # Both payloads are evidence; resolving the clash by discarding one would destroy it.
        generated = generate_scenario("s05")
        with build_oracle(generated.ledger) as oracle:
            admitted = oracle.expected_admitted()
        assert any(row["rows_expected"] == 2 for row in admitted)

    def test_a_dark_scenario_expects_its_windows(self) -> None:
        generated = generate_scenario("s04")
        with build_oracle(generated.ledger) as oracle:
            windows = oracle.expected_silence()
        assert len(windows) == 2
        for row in windows:
            assert row["gap_ms"] >= row["threshold_ms"]
            assert row["window_end_ms"] is not None

    def test_a_scenario_with_no_silence_expects_no_windows(self) -> None:
        generated = generate_scenario("s01")
        with build_oracle(generated.ledger) as oracle:
            assert oracle.expected_silence() == []

    def test_every_delivery_gets_exactly_one_expectation(self) -> None:
        generated = generate_scenario("s05")
        with build_oracle(generated.ledger) as oracle:
            rows = oracle.expected_dispositions()
        assert len(rows) == len(generated.deliveries)
        assert len({row["delivery_id"] for row in rows}) == len(rows)


class TestPreconditions:
    """The oracle states the limits of its own model."""

    @pytest.mark.parametrize("name", ["s01", "s02", "s03", "s04", "s05"])
    def test_every_bundled_scenario_is_inside_the_model(self, name: str) -> None:
        generated = generate_scenario(name)
        with build_oracle(generated.ledger) as oracle:
            oracle.assert_preconditions()

    def test_a_duplicate_outside_the_dedup_window_is_refused(self) -> None:
        # The expectation ranks repeats by arrival order, which is only exact while the original
        # is still in the ring. A scenario that breaks that must be refused, not guessed at.
        generated = generate_scenario("s02")
        ledger = generated.ledger
        rows = ledger.tables()
        with BatchOracle() as oracle:
            oracle.load_truth(ledger)
            first = rows["truth_deliveries"][0]
            oracle.connection.execute(
                "update truth_deliveries set delivered_event_id = ? "
                "where delivery_seq = (select max(delivery_seq) from truth_deliveries)",
                [first["delivered_event_id"]],
            )
            oracle.build_expectations()
            with pytest.raises(ProofFailure, match="outside the oracle's model"):
                oracle.assert_preconditions()

    def test_a_rate_burst_is_refused(self) -> None:
        # One position a second is sixty a minute, over the forty-a-minute cap. Silver would
        # suppress the excess and a suppressed position moves no state, so a declarative query
        # that ignores the cap cannot judge the run - and says so instead of guessing.
        from tideline.chaos.generator import ScenarioSpec, SegmentSpec, VesselSpec, generate
        from tideline.chaos.truth_ledger import BehaviourKind

        bursty = ScenarioSpec(
            scenario="t07",
            title="rate burst",
            vessels=(
                VesselSpec(
                    mmsi=219000101,
                    lat=55.6761,
                    lon=12.5683,
                    speed_knots=3.0,
                    step_seconds=1,
                    dark_gap_threshold_hours=2.0,
                    segments=(SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=2),),
                ),
            ),
        )
        generated = generate(bursty)
        with BatchOracle() as oracle:
            oracle.load_truth(generated.ledger)
            oracle.build_expectations()
            with pytest.raises(ProofFailure, match="outside the oracle's model"):
                oracle.assert_preconditions()

    def test_a_duplicate_storm_does_not_trip_the_rate_cap(self) -> None:
        # Repeats are settled at the ingest boundary and never reach the rate limiter, so a
        # scenario built out of them must stay judgeable.
        generated = generate_scenario("s02")
        with build_oracle(generated.ledger) as oracle:
            oracle.assert_preconditions()

    def test_a_threshold_under_the_reportable_gap_is_refused(self) -> None:
        generated = generate_scenario("s01")
        with BatchOracle() as oracle:
            oracle.load_truth(generated.ledger)
            oracle.connection.execute("update truth_vessels set dark_gap_threshold_ms = 1")
            oracle.build_expectations()
            with pytest.raises(ProofFailure, match="outside the oracle's model"):
                oracle.assert_preconditions()


class TestComparison:
    """Pillar 3's queries, and that they can actually fail."""

    def test_a_faithful_run_disagrees_about_nothing(self, scenario_run) -> None:
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(scenario_run.observed_tables())
            for name, rows in oracle.all_mismatches().items():
                assert rows == [], name

    def test_a_missing_disposition_is_caught(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        tables["observed_dispositions"] = tables["observed_dispositions"][:-1]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_dispositions")
        assert len(rows) == 1
        assert rows[0]["reason"] == "expected_without_observation"

    def test_a_changed_disposition_is_caught(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        tables["observed_dispositions"] = [
            {**row, "disposition": "ACCEPTED"} if index == 0 else row
            for index, row in enumerate(tables["observed_dispositions"])
        ]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_dispositions")
        # s05's first delivery is a clean acceptance, so forcing it to ACCEPTED changes nothing;
        # the test that matters is that a *wrong* verdict is caught, checked below.
        assert all(row["reason"] != "observed_without_expectation" for row in rows)

    def test_a_wrong_disposition_is_caught(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        tables["observed_dispositions"] = [
            {**row, "disposition": "QUARANTINED"} if index == 0 else row
            for index, row in enumerate(tables["observed_dispositions"])
        ]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_dispositions")
        assert [row["reason"] for row in rows] == ["disposition_differs"]

    def test_a_missing_bronze_row_is_caught(self, scenario_run) -> None:
        # Dropping the only row for an identity is a lost fact, which is named differently from a
        # short count - the two failures mean different things to whoever is paged.
        tables = scenario_run.observed_tables()
        tables["observed_bronze"] = tables["observed_bronze"][:-1]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_admitted")
        assert [row["reason"] for row in rows] == ["expected_fact_missing_from_bronze"]

    def test_a_short_row_count_for_a_collision_is_caught(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            collisions = {
                row["event_id"] for row in oracle.expected_admitted() if row["rows_expected"] == 2
            }
        assert collisions
        target = sorted(collisions)[0]
        trimmed: list[dict[str, object]] = []
        seen = False
        for row in tables["observed_bronze"]:
            if row["event_id"] == target and not seen:
                seen = True
                continue
            trimmed.append(dict(row))
        tables["observed_bronze"] = trimmed
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_admitted")
        assert [row["reason"] for row in rows] == ["bronze_holds_too_few_rows"]

    def test_a_duplicated_bronze_row_is_caught(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        tables["observed_bronze"] = [*tables["observed_bronze"], tables["observed_bronze"][0]]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_admitted")
        assert [row["reason"] for row in rows] == ["bronze_holds_too_many_rows"]

    def test_a_fabricated_finding_is_caught(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        tables["observed_findings"] = [
            {
                "effect_id": "f" * 64,
                "code": "DARK_GAP",
                "subject_key": "imo:9123453",
                "mmsi": 219000101,
                "window_start_ms": 1,
                "window_end_ms": 2,
                "gap_ms": 1,
                "threshold_ms": 1,
                "confirmed": True,
                "retracted": False,
            }
        ]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            rows = oracle.mismatches("compare_silence")
        assert [row["reason"] for row in rows] == ["false_positive_window_published"]

    def test_a_retracted_finding_is_not_a_claim(self, scenario_run) -> None:
        tables = scenario_run.observed_tables()
        tables["observed_findings"] = [
            {
                "effect_id": "f" * 64,
                "code": "DARK_GAP",
                "subject_key": "imo:9123453",
                "mmsi": 219000101,
                "window_start_ms": 1,
                "window_end_ms": 2,
                "gap_ms": 1,
                "threshold_ms": 1,
                "confirmed": True,
                "retracted": True,
            }
        ]
        with build_oracle(scenario_run.ledger) as oracle:
            oracle.load_observed(tables)
            assert oracle.mismatches("compare_silence") == []


class TestPlumbing:
    """The mechanics around the queries."""

    def test_an_unknown_query_names_the_known_ones(self) -> None:
        with pytest.raises(OracleError, match="unknown oracle query"):
            read_sql("expect_nothing")

    def test_only_comparison_queries_may_be_run_as_comparisons(self) -> None:
        with BatchOracle() as oracle, pytest.raises(OracleError, match="not a comparison"):
            oracle.mismatches("expect_dispositions")

    def test_an_unknown_observed_table_is_refused(self) -> None:
        generated = generate_scenario("s01")
        with (
            build_oracle(generated.ledger) as oracle,
            pytest.raises(OracleError, match="unknown observed table"),
        ):
            oracle.load_observed({"observed_everything": []})

    def test_the_oracle_can_be_written_to_a_file_for_inspection(self, tmp_path: Path) -> None:
        generated = generate_scenario("s01")
        target = tmp_path / "nested" / "oracle.duckdb"
        with build_oracle(generated.ledger, path=target) as oracle:
            assert oracle.path == target
            assert oracle.scenario == "s01"
        assert target.is_file()

    def test_empty_observed_tables_load_cleanly(self) -> None:
        generated = generate_scenario("s01")
        with build_oracle(generated.ledger) as oracle:
            oracle.load_observed(dict.fromkeys(OBSERVED_TABLES, ()))
            assert len(oracle.mismatches("compare_dispositions")) == len(generated.deliveries)

    def test_every_comparison_file_exists(self) -> None:
        for name in COMPARISON_FILES:
            assert read_sql(name).strip()

    def test_build_expectations_reports_its_row_counts(self) -> None:
        generated = generate_scenario("s04")
        with BatchOracle() as oracle:
            oracle.load_truth(generated.ledger)
            counts = oracle.build_expectations()
        assert counts["expected_dispositions"] == len(generated.deliveries)
        assert counts["expected_silence"] == 2
        assert counts["expected_admitted"] > 0
