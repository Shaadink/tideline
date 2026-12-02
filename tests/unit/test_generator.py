"""Tests for the chaos generator and the bundled scenario files.

The generator is the one place a mistake would be invisible: a scenario that quietly fails to
plant what it claims produces a green proof about nothing. So the checks here are mostly about the
generator refusing to build a scenario it cannot describe honestly.
"""

from __future__ import annotations

import pytest

from tideline.chaos.faults import FaultKind
from tideline.chaos.generator import (
    DEFAULT_WARMUP_FACTS,
    ScenarioSpec,
    SegmentSpec,
    VesselSpec,
    available_scenarios,
    generate,
    generate_scenario,
    load_scenario,
    scenario_path,
)
from tideline.chaos.truth_ledger import BehaviourKind
from tideline.common.errors import ConfigError
from tideline.common.timeutil import MS_PER_MINUTE

pytestmark = pytest.mark.unit

#: Positions whose dark-gap threshold the reference zones agree on for the whole track.
DANISH_STRAITS = (55.6761, 12.5683)
NORTH_SEA = (56.5, 3.0)


def spec(**overrides: object) -> ScenarioSpec:
    """Return a small two-segment scenario built in code rather than from a file."""
    vessel = VesselSpec(
        mmsi=219000101,
        imo=9123453,
        lat=DANISH_STRAITS[0],
        lon=DANISH_STRAITS[1],
        speed_knots=3.0,
        dark_gap_threshold_hours=2.0,
        segments=(
            SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
            SegmentSpec(behaviour=BehaviourKind.DARK_GAP, minutes=150),
            SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
        ),
    )
    fields: dict[str, object] = {
        "scenario": "t03",
        "title": "generator unit scenario",
        "vessels": (vessel,),
    }
    fields.update(overrides)
    return ScenarioSpec(**fields)  # type: ignore[arg-type]


class TestBundledScenarios:
    """Every scenario file on disk must load, and say what it proves."""

    def test_the_day_one_scenarios_are_present(self) -> None:
        assert set(available_scenarios()) >= {"s01", "s02", "s03", "s04", "s05"}

    @pytest.mark.parametrize("name", ["s01", "s02", "s03", "s04", "s05"])
    def test_each_scenario_loads_and_declares_itself(self, name: str) -> None:
        loaded = load_scenario(name)
        assert loaded.scenario == name
        assert loaded.title
        assert loaded.description.strip()
        assert loaded.proves, "a scenario that does not say what it proves proves nothing"
        assert loaded.vessels

    @pytest.mark.parametrize("name", ["s01", "s02", "s03", "s04", "s05"])
    def test_each_scenario_generates_a_consistent_ledger(self, name: str) -> None:
        generated = generate_scenario(name)
        generated.ledger.verify()
        generated.ledger.assert_consistent()
        assert generated.deliveries

    def test_an_unknown_scenario_names_the_known_ones(self) -> None:
        with pytest.raises(ConfigError, match="unknown chaos scenario"):
            scenario_path("s99")

    def test_every_scenario_file_says_it_is_synthetic(self) -> None:
        # Architecture rule 9: generated data must be labelled wherever it is shown, and the
        # scenario file is where a reader meets it first.
        for name in available_scenarios():
            text = scenario_path(name).read_text(encoding="utf-8")
            assert "SYNTHETIC" in text, name

    def test_scenario_digests_differ_between_scenarios(self) -> None:
        digests = {name: load_scenario(name).digest() for name in available_scenarios()}
        assert len(set(digests.values())) == len(digests)


class TestFactGeneration:
    """What the generator records about the world it invents."""

    def test_a_dark_gap_emits_no_facts_inside_its_window(self) -> None:
        generated = generate(spec())
        facts = generated.ledger.facts_for("imo:9123453")
        minutes = [
            (item.event_ts_ms - generated.spec.start_ts_ms) // MS_PER_MINUTE for item in facts
        ]
        assert minutes == [*range(0, 10), *range(160, 170)]

    def test_a_dark_gap_still_moves_the_hull(self) -> None:
        # The position after a dark period must be consistent with the time that passed; a hull
        # that reappears exactly where it vanished would be an obvious artefact.
        facts = generate(spec()).ledger.facts_for("imo:9123453")
        before, after = facts[9], facts[10]
        assert before.lat is not None and after.lat is not None
        assert abs(after.lat - before.lat) > 0.01

    def test_every_fact_carries_the_identity_the_rules_produce(self) -> None:
        from tideline.common.hashing import event_id as compute_event_id

        for item in generate(spec()).ledger.facts:
            assert item.event_id == compute_event_id(
                source="chaos",
                mmsi=item.mmsi,
                event_ts_ms=item.event_ts_ms,
                lat=item.lat,
                lon=item.lon,
                sog=item.sog,
                cog=item.cog,
            )

    def test_behaviours_are_recorded_with_their_declared_intent(self) -> None:
        behaviours = generate(spec()).ledger.behaviours
        kinds = [behaviour.kind for behaviour in behaviours]
        assert kinds == [BehaviourKind.UNDERWAY, BehaviourKind.DARK_GAP, BehaviourKind.UNDERWAY]
        dark = behaviours[1]
        assert dark.span_ms == 150 * MS_PER_MINUTE
        assert dark.expect_finding is True

    def test_a_short_dark_gap_declares_no_finding(self) -> None:
        shorter = spec(
            vessels=(
                VesselSpec(
                    mmsi=219000101,
                    lat=DANISH_STRAITS[0],
                    lon=DANISH_STRAITS[1],
                    speed_knots=3.0,
                    dark_gap_threshold_hours=2.0,
                    segments=(
                        SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
                        SegmentSpec(behaviour=BehaviourKind.DARK_GAP, minutes=30),
                        SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
                    ),
                ),
            )
        )
        behaviours = generate(shorter).ledger.behaviours
        assert behaviours[1].expect_finding is False

    def test_a_mid_hole_backfill_halves_the_declared_gap(self) -> None:
        # A provider that backfills the middle of a hole splits it in two, so a 150-minute outage
        # under a 120-minute threshold should end with no finding standing at all.
        halved = spec(
            vessels=(
                VesselSpec(
                    mmsi=219000101,
                    lat=DANISH_STRAITS[0],
                    lon=DANISH_STRAITS[1],
                    speed_knots=3.0,
                    dark_gap_threshold_hours=2.0,
                    segments=(
                        SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
                        SegmentSpec(
                            behaviour=BehaviourKind.PROVIDER_OUTAGE,
                            minutes=150,
                            backfill="middle",
                        ),
                        SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
                    ),
                ),
            )
        )
        behaviours = generate(halved).ledger.behaviours
        assert behaviours[1].expect_finding is False

    def test_a_provider_outage_records_facts_with_no_delivery(self) -> None:
        outage = spec(
            vessels=(
                VesselSpec(
                    mmsi=219000101,
                    lat=NORTH_SEA[0],
                    lon=NORTH_SEA[1],
                    speed_knots=11.4,
                    dark_gap_threshold_hours=4.0,
                    segments=(
                        SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
                        SegmentSpec(behaviour=BehaviourKind.PROVIDER_OUTAGE, minutes=60),
                        SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=10),
                    ),
                ),
            )
        )
        generated = generate(outage)
        assert len(generated.ledger.dropped_fact_ids()) == 60
        assert len(generated.ledger.facts) == 80
        assert len(generated.deliveries) == 20


class TestDeliveryPlanning:
    """How facts become deliveries."""

    def test_warmup_deliveries_are_protected_and_arrive_first(self) -> None:
        generated = generate(spec())
        first = generated.deliveries[:DEFAULT_WARMUP_FACTS]
        assert [item.sequence for item in first] == list(range(DEFAULT_WARMUP_FACTS))
        rows = generated.ledger.tables()["truth_deliveries"][:DEFAULT_WARMUP_FACTS]
        assert all(row["faults"] == "" for row in rows)

    def test_each_delivery_has_a_distinct_delivery_id(self) -> None:
        # Duplicate copies carry the same payload and arrival time, so without the arrival
        # sequence in the id two copies would be indistinguishable in the conservation proof.
        generated = generate_scenario("s02")
        ids = [item.delivery_id for item in generated.deliveries]
        assert len(set(ids)) == len(ids)

    def test_deliveries_are_in_arrival_order(self) -> None:
        generated = generate_scenario("s02")
        times = [item.received_ts_ms for item in generated.deliveries]
        assert times == sorted(times)

    def test_a_reordering_scenario_is_deliberately_not_in_arrival_order(self) -> None:
        # s03 exists to prove the pipeline survives partition fan-in with no global ordering, so
        # its stream must really be scrambled - otherwise it tests nothing s02 does not.
        generated = generate_scenario("s03")
        times = [item.received_ts_ms for item in generated.deliveries]
        assert times != sorted(times)

    def test_batches_cover_every_delivery_exactly_once(self) -> None:
        generated = generate_scenario("s02")
        batched = [item for batch in generated.batches() for item in batch]
        assert len(batched) == len(generated.deliveries)
        assert batched == list(generated.deliveries)

    def test_the_source_and_its_licence_are_recorded(self) -> None:
        sources = {source.source: source for source in generate(spec()).ledger.sources}
        assert sources["chaos"].registered
        assert sources["chaos"].fidelity == "SYNTHETIC"

    def test_an_unregistered_fault_source_is_recorded_as_unregistered(self) -> None:
        rogue = spec(
            faults=(
                type(load_scenario("s05").faults[2])(
                    kind=FaultKind.UNREGISTERED_SOURCE, probability=1.0, source="rogue-feed"
                ),
            )
        )
        sources = {source.source: source for source in generate(rogue).ledger.sources}
        assert sources["rogue-feed"].registered is False


class TestRefusals:
    """A scenario the generator cannot describe honestly is not built."""

    def test_a_track_that_leaves_its_declared_threshold_is_refused(self) -> None:
        # Eleven knots leaves the Danish Straits chokepoint within a few hours, so the hull's
        # declared two-hour threshold would stop being true halfway through the run.
        drifting = spec(
            vessels=(
                VesselSpec(
                    mmsi=219000101,
                    lat=DANISH_STRAITS[0],
                    lon=DANISH_STRAITS[1],
                    speed_knots=11.4,
                    dark_gap_threshold_hours=2.0,
                    segments=(SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=600),),
                ),
            )
        )
        with pytest.raises(ConfigError, match="declares a dark-gap threshold"):
            generate(drifting)

    def test_a_wrong_declared_threshold_is_refused(self) -> None:
        wrong = spec(
            vessels=(
                VesselSpec(
                    mmsi=219000101,
                    lat=DANISH_STRAITS[0],
                    lon=DANISH_STRAITS[1],
                    speed_knots=3.0,
                    dark_gap_threshold_hours=4.0,
                    segments=(SegmentSpec(behaviour=BehaviourKind.UNDERWAY, minutes=30),),
                ),
            )
        )
        with pytest.raises(ConfigError, match="declares a dark-gap threshold"):
            generate(wrong)

    def test_a_scenario_with_no_vessels_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="at least one vessel"):
            ScenarioSpec.from_mapping({"scenario": "t04", "vessels": []})

    def test_a_vessel_with_no_segments_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="at least one segment"):
            VesselSpec.from_mapping({"mmsi": 1})

    def test_unknown_keys_are_refused_at_every_level(self) -> None:
        one_vessel = [{"mmsi": 1, "segments": [{"behaviour": "UNDERWAY", "minutes": 1}]}]
        with pytest.raises(ConfigError, match="unknown keys in scenario file"):
            ScenarioSpec.from_mapping({"scenario": "t05", "vessels": one_vessel, "whatever": 1})
        good_segment = [{"behaviour": "UNDERWAY", "minutes": 1}]
        with pytest.raises(ConfigError, match="unknown keys in scenario vessel"):
            VesselSpec.from_mapping({"mmsi": 1, "segments": good_segment, "speeed": 3})
        with pytest.raises(ConfigError, match="unknown keys in scenario segment"):
            SegmentSpec.from_mapping({"behaviour": "UNDERWAY", "minutes": 1, "mins": 2})

    def test_an_incomplete_segment_is_a_configuration_error(self) -> None:
        # A YAML typo must not surface as a constructor TypeError: whoever is fixing the scenario
        # file needs to be told which segment is wrong.
        with pytest.raises(ConfigError, match="segment is incomplete"):
            SegmentSpec.from_mapping({"behaviour": "UNDERWAY"})

    def test_a_file_whose_id_disagrees_with_its_name_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from tideline.chaos import generator

        path = tmp_path / "t06.yaml"
        path.write_text("scenario: s99\nvessels: []\n", encoding="utf-8")
        monkeypatch.setattr(generator, "SCENARIO_DIR", tmp_path)
        with pytest.raises(ConfigError):
            load_scenario("t06")


class TestDeterminism:
    """The same scenario file always produces the same run."""

    def test_two_generations_agree_on_every_delivery(self) -> None:
        first = generate_scenario("s05")
        second = generate_scenario("s05")
        assert [item.delivery_id for item in first.deliveries] == [
            item.delivery_id for item in second.deliveries
        ]
        assert first.ledger.digest() == second.ledger.digest()

    def test_the_tenant_book_assigns_the_same_hulls_every_time(self) -> None:
        first = generate_scenario("s01")
        second = generate_scenario("s01")
        assert first.spec.tenants.portfolios() == second.spec.tenants.portfolios()
