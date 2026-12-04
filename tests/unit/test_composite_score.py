"""Module 13: the composite score, which has to survive being argued with (feature M6).

A screening score gets challenged - by the customer whose vessel was held, by their lawyer, and
eventually by a regulator. So the tests here are less about "is 72 the right number" and more
about the properties that make 72 defensible:

* the breakdown **adds up to the score exactly**, not approximately;
* a designation in force outranks any amount of behaviour, because that is what the policy says
  and a policy nobody can read off the output is not a policy;
* the same evidence always scores the same, under a version that is published with it;
* unknown evidence is neutral - it never improves a hull's standing;
* more of the same behaviour saturates, so one noisy receiver cannot outrank a sanctioned hull.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import ListId, Measure, SanctionsAssertion, SubjectType
from tideline.scoring.composite import (
    MAX_SCORE,
    CompositeScorer,
    ScoringConfigError,
    ScoringPolicy,
    decay,
    default_policy,
    load_policy,
    saturate,
    score_many,
)
from tideline.scoring.features import VesselObservation

pytestmark = pytest.mark.unit

HULL = "imo:9074729"
NOW_MS = 1_796_000_000_000
POLICY = default_policy()


def finding(
    *,
    code: DetectionCode = DetectionCode.DARK_GAP,
    days_ago: float = 5.0,
    severity: Severity = Severity.MEDIUM,
    scope: str = "",
) -> Finding:
    """One finding at a stated age."""
    start = NOW_MS - int(days_ago * MS_PER_DAY)
    return Finding(
        code=code,
        vessel_key=HULL,
        window_start_ms=start,
        window_end_ms=start + 3_600_000,
        rule_version="detect/1",
        severity=severity,
        scope=scope,
        factors=(Factor(name="test", observed=1),),
    )


def designation(
    *, subject_key: str = "uk:1", list_id: ListId = ListId.UK_SANCTIONS
) -> SanctionsAssertion:
    """One designation in force."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(f"{subject_key}{list_id}".encode())[:32],
        list_id=list_id,
        snapshot_hash="a" * 64,
        subject_key=subject_key,
        subject_type=SubjectType.VESSEL,
        subject_name="NORDIC EMBER",
        imo=9074729,
        programme="SYN",
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=NOW_MS - 90 * MS_PER_DAY,
        valid_to_ms=SENTINEL_END_MS,
        system_from_ms=NOW_MS - 90 * MS_PER_DAY,
        system_to_ms=SENTINEL_END_MS,
        source=str(list_id),
        source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        licence="ogl-3.0",
    )


def observation(**overrides: object) -> VesselObservation:
    """An observation with sensible defaults."""
    base: dict[str, object] = {"vessel_key": HULL, "as_of_ms": NOW_MS, "known_at_ms": NOW_MS}
    base.update(overrides)
    return VesselObservation(**base)  # type: ignore[arg-type]


def score_of(**overrides: object) -> object:
    """Score an observation built from *overrides*."""
    return CompositeScorer().score_observation(observation(**overrides))


class TestTheBreakdownReconciles:
    """A breakdown that does not add up is worse than no breakdown."""

    @pytest.mark.parametrize(
        "subject",
        [
            {},
            {"findings": (finding(),)},
            {"designations": (designation(),)},
            {
                "findings": (finding(), finding(code=DetectionCode.SPOOF_JUMP, scope="s")),
                "designations": (designation(),),
                "psc": PscProfile(
                    vessel_key=HULL,
                    as_of_ms=NOW_MS,
                    window_days=1095,
                    inspections=6,
                    detentions=2,
                ),
            },
        ],
    )
    def test_the_contributions_add_up_to_the_score(self, subject: dict) -> None:
        score = CompositeScorer().score_observation(observation(**subject))
        assert score.reconciles(POLICY)
        expected = (
            MAX_SCORE * sum(item.points for item in score.contributions) / POLICY.total_weight
        )
        assert score.score == pytest.approx(expected, abs=1e-9)

    def test_every_published_contribution_names_its_feature_and_its_arithmetic(self) -> None:
        score = CompositeScorer().score_observation(observation(designations=(designation(),)))
        row = score.to_row()
        assert row["contributions"]
        for item in row["contributions"]:
            assert item["feature"]
            assert item["explain"]
            assert item["weight"] > 0
            assert "points" in item

    def test_the_score_never_leaves_the_scale(self) -> None:
        everything = observation(
            findings=tuple(
                finding(code=code, days_ago=1, severity=Severity.HIGH, scope=str(index))
                for index, code in enumerate(DetectionCode)
                if code.is_behaviour
            )
            * 5,
            designations=tuple(designation(subject_key=f"uk:{index}") for index in range(5)),
            psc=PscProfile(
                vessel_key=HULL,
                as_of_ms=NOW_MS,
                window_days=1095,
                inspections=10,
                detentions=9,
                banned=True,
            ),
            identity_doubt=True,
        )
        score = CompositeScorer().score_observation(everything)
        assert 0.0 <= score.score <= MAX_SCORE
        # The top of the scale is approached, never reached: saturation is asymptotic, so even
        # a hull doing everything at once keeps a little headroom. What matters is that the
        # worst case the policy can describe lands in the top bands.
        assert score.score >= 70.0
        assert score.band in {"high", "severe"}


class TestWhatOutranksWhat:
    """The policy, read off the output."""

    def test_a_designation_in_force_outranks_a_single_dark_gap(self) -> None:
        sanctioned = CompositeScorer().score_observation(observation(designations=(designation(),)))
        dark = CompositeScorer().score_observation(observation(findings=(finding(),)))
        assert sanctioned.score > dark.score

    def test_two_authorities_outrank_one(self) -> None:
        one = CompositeScorer().score_observation(observation(designations=(designation(),)))
        two = CompositeScorer().score_observation(
            observation(
                designations=(
                    designation(subject_key="uk:1", list_id=ListId.UK_SANCTIONS),
                    designation(subject_key="ofac:1", list_id=ListId.OFAC_SDN),
                )
            )
        )
        assert two.score > one.score

    def test_an_inferred_link_scores_less_than_being_named(self) -> None:
        named = CompositeScorer().score_observation(observation(designations=(designation(),)))
        inferred = CompositeScorer().score_observation(
            observation(linked_designations=((designation(), 0.6),))
        )
        assert inferred.score < named.score
        assert inferred.score > CompositeScorer().score_observation(observation()).score

    def test_an_ownership_path_with_no_confidence_earns_nothing(self) -> None:
        # A lead whose path nobody graded is not evidence.
        nothing = CompositeScorer().score_observation(observation())
        unrated = CompositeScorer().score_observation(
            observation(linked_designations=((designation(), 0.0),))
        )
        assert unrated.score == pytest.approx(nothing.score)

    def test_variety_beats_repetition(self) -> None:
        repeated = CompositeScorer().score_observation(
            observation(
                findings=tuple(finding(days_ago=index + 1, scope=str(index)) for index in range(3))
            )
        )
        varied = CompositeScorer().score_observation(
            observation(
                findings=(
                    finding(code=DetectionCode.DARK_GAP, days_ago=1),
                    finding(code=DetectionCode.SPOOF_JUMP, days_ago=2),
                    finding(code=DetectionCode.STS_MEETING, days_ago=3),
                )
            )
        )
        assert varied.score > repeated.score


class TestSaturationAndDecay:
    """Two bounded ideas that keep one noisy hull from outranking a sanctioned one."""

    def test_saturation_is_concave_and_bounded(self) -> None:
        assert saturate(0.0, 1.0) == 0.0
        assert 0.0 < saturate(1.0, 1.0) < 1.0
        assert saturate(50.0, 1.0) <= 1.0
        first = saturate(1.0, 1.0) - saturate(0.0, 1.0)
        tenth = saturate(10.0, 1.0) - saturate(9.0, 1.0)
        assert first > tenth

    def test_the_fortieth_dark_gap_adds_almost_nothing(self) -> None:
        one = CompositeScorer().score_observation(observation(findings=(finding(),)))
        forty = CompositeScorer().score_observation(
            observation(
                findings=tuple(finding(days_ago=1, scope=str(index)) for index in range(40))
            )
        )
        assert forty.score > one.score
        assert forty.score < one.score * 3, "a flapping receiver must not outrank a designation"

    def test_a_single_designation_outranks_forty_dark_gaps(self) -> None:
        forty = CompositeScorer().score_observation(
            observation(
                findings=tuple(finding(days_ago=1, scope=str(index)) for index in range(40))
            )
        )
        sanctioned = CompositeScorer().score_observation(observation(designations=(designation(),)))
        assert sanctioned.score > forty.score

    def test_behaviour_decays_with_age(self) -> None:
        recent = CompositeScorer().score_observation(observation(findings=(finding(days_ago=1),)))
        old = CompositeScorer().score_observation(observation(findings=(finding(days_ago=300),)))
        assert recent.score > old.score

    def test_a_designation_does_not_decay(self) -> None:
        # A designation is in force or it is not; age is irrelevant while it stands.
        recent = CompositeScorer().score_observation(observation(designations=(designation(),)))
        contribution = next(
            item for item in recent.contributions if item.name == "direct_designation"
        )
        assert contribution.decay == 1.0

    def test_decay_halves_at_the_half_life(self) -> None:
        assert decay(
            POLICY.behaviour_half_life_days, POLICY.behaviour_half_life_days
        ) == pytest.approx(0.5)
        assert decay(0.0, 120.0) == 1.0
        assert decay(None, 120.0) == 1.0


class TestUnknownsAreNeutral:
    """Missing evidence must never make a hull look better."""

    def test_an_unknown_feature_contributes_the_neutral_share(self) -> None:
        score = CompositeScorer().score_observation(observation())
        detentions = next(item for item in score.contributions if item.feature == "psc_detentions")
        assert detentions.known is False
        assert detentions.points == pytest.approx(detentions.weight * POLICY.unknown_share)

    def test_a_hull_never_inspected_does_not_beat_one_inspected_and_clean(self) -> None:
        never = CompositeScorer().score_observation(observation())
        clean = CompositeScorer().score_observation(
            observation(
                psc=PscProfile(
                    vessel_key=HULL,
                    as_of_ms=NOW_MS,
                    window_days=1095,
                    inspections=5,
                    detentions=0,
                )
            )
        )
        assert never.score >= clean.score

    def test_the_score_says_which_evidence_was_missing(self) -> None:
        score = CompositeScorer().score_observation(observation())
        assert "psc_detentions" in score.unknown_features
        assert any("neutral" in note for note in score.notes)


class TestDeterminismAndVersioning:
    """A number produced today has to be explicable in two years."""

    def test_the_same_evidence_always_scores_the_same(self) -> None:
        subject = observation(findings=(finding(),), designations=(designation(),))
        first = CompositeScorer().score_observation(subject)
        second = CompositeScorer().score_observation(subject)
        assert first.to_row() == second.to_row()

    def test_every_score_carries_the_policy_version(self) -> None:
        score = CompositeScorer().score_observation(observation())
        assert score.model_version == POLICY.model_version
        assert score.to_row()["model_version"] == POLICY.model_version

    def test_a_changed_policy_produces_a_different_score_under_a_different_version(
        self, tmp_path: Path
    ) -> None:
        document = yaml.safe_load((Path("src/tideline/scoring/weights.yaml")).read_text("utf-8"))
        document["model_version"] = "composite/2"
        for factor in document["factors"]:
            if factor["name"] == "going_dark":
                factor["weight"] = 40.0
        path = tmp_path / "weights.yaml"
        path.write_text(yaml.safe_dump(document), encoding="utf-8")
        changed = CompositeScorer(policy=load_policy(path))
        subject = observation(findings=(finding(),))
        assert (
            changed.score_observation(subject).score
            != CompositeScorer().score_observation(subject).score
        )
        assert changed.model_version == "composite/2"

    def test_both_time_axes_reach_the_published_row(self) -> None:
        score = CompositeScorer().score_observation(
            observation(known_at_ms=NOW_MS + 3 * MS_PER_DAY)
        )
        row = score.to_row()
        assert row["as_of_ms"] == NOW_MS
        assert row["known_at_ms"] == NOW_MS + 3 * MS_PER_DAY


class TestTheBands:
    """What a tenant actually filters on."""

    def test_a_clean_hull_is_not_elevated(self) -> None:
        clean = CompositeScorer().score_observation(
            observation(
                psc=PscProfile(
                    vessel_key=HULL,
                    as_of_ms=NOW_MS,
                    window_days=1095,
                    inspections=5,
                    detentions=0,
                )
            )
        )
        assert clean.band in {"minimal", "low"}

    def test_the_bands_are_ordered_and_cover_the_scale(self) -> None:
        for value in (0.0, 24.9, 25.0, 69.9, 85.0, 100.0):
            assert POLICY.band_for(value)

    def test_scoring_a_batch_sorts_by_risk(self) -> None:
        scores = score_many(
            [
                observation(vessel_key="imo:1"),
                observation(vessel_key="imo:2", designations=(designation(),)),
            ]
        )
        assert [item.vessel_key for item in scores] == ["imo:2", "imo:1"]


class TestThePolicyFileItself:
    """The file is the policy, so the file is validated."""

    def test_the_shipped_policy_loads_and_is_cached(self) -> None:
        assert default_policy() is default_policy()
        assert default_policy().factors

    def test_a_factor_that_decays_must_say_how_to_age_it(self) -> None:
        with pytest.raises(ValueError, match="age_feature"):
            ScoringPolicy(
                model_version="composite/9",
                bands={"minimal": 0},
                factors=[
                    {
                        "name": "x",
                        "feature": "count_dark_gap",
                        "weight": 1.0,
                        "decays": True,
                    }
                ],
            )

    def test_a_version_with_no_number_is_refused(self) -> None:
        with pytest.raises(ValueError, match="composite/1"):
            ScoringPolicy(
                model_version="latest",
                bands={"minimal": 0},
                factors=[{"name": "x", "feature": "count_dark_gap", "weight": 1.0}],
            )

    def test_bands_that_do_not_start_at_zero_are_refused(self) -> None:
        # Otherwise a score of 3 falls in no band at all.
        with pytest.raises(ValueError, match="start at zero"):
            ScoringPolicy(
                model_version="composite/9",
                bands={"low": 10},
                factors=[{"name": "x", "feature": "count_dark_gap", "weight": 1.0}],
            )

    def test_a_missing_file_fails_loudly(self, tmp_path: Path) -> None:
        with pytest.raises(ScoringConfigError, match="cannot be read"):
            load_policy(tmp_path / "absent.yaml")

    def test_a_file_that_is_not_a_policy_fails_loudly(self, tmp_path: Path) -> None:
        path = tmp_path / "weights.yaml"
        path.write_text("model_version: composite/1\n", encoding="utf-8")
        with pytest.raises(ScoringConfigError, match="usable policy"):
            load_policy(path)


class TestTheWrittenExplanation:
    """What a person reads when they ask why."""

    def test_it_names_the_hull_the_score_the_band_and_the_version(self) -> None:
        text = (
            CompositeScorer()
            .score_observation(observation(designations=(designation(),)))
            .explain()
        )
        assert HULL in text
        assert "composite/1" in text
        assert "direct_designation" in text

    def test_it_lists_only_what_moved_the_score(self) -> None:
        score = CompositeScorer().score_observation(observation(designations=(designation(),)))
        assert all(item.points > 0 for item in score.top)
        assert len(score.top) < len(score.contributions)
