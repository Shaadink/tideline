"""Module 13: explaining a score, and keeping the model's voice separate (feature M6).

Two explanations exist for the same hull and only one of them is evidence. The composite's
breakdown is arithmetic: it names the feature, the observation and the weight, and it adds to
the published score exactly. A SHAP value is a statement about how a gradient-boosted model's
output moved on rows whose labels the chaos generator invented.

So what is tested here is mostly separation. The model's view is labelled with the model's
fidelity, it is reported under its own heading, and - the property that matters most - asking
for it cannot change the score. Disagreement between the two methods is surfaced rather than
averaged away, because two methods differing on the same evidence is the signal an analyst
wants, not noise to smooth.
"""

from __future__ import annotations

import pytest

from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS, FixedClock, from_epoch_ms
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
)
from tideline.scoring.composite import CompositeScorer, default_policy
from tideline.scoring.explain import (
    DISAGREEMENT_BANDS,
    Attribution,
    ExplanationError,
    SecondOpinion,
    explain_score,
    score_rows,
    second_opinion,
    shap_attributions,
)
from tideline.scoring.features import FeatureVector, VesselObservation, build_features
from tideline.scoring.train import TrainedModel, TrainingExample, build_dataset, train_model

pytestmark = pytest.mark.unit

HULL = "imo:9074729"
NOW_MS = 1_796_000_000_000
CLOCK = FixedClock(from_epoch_ms(NOW_MS))


def vector(*, dark: int, designated: int, detentions: int | None) -> FeatureVector:
    """A feature vector built through the real builder from a few counts."""
    findings = tuple(
        Finding(
            code=DetectionCode.DARK_GAP,
            vessel_key=HULL,
            window_start_ms=NOW_MS - (index + 1) * MS_PER_DAY,
            window_end_ms=NOW_MS - (index + 1) * MS_PER_DAY + 3_600_000,
            rule_version="detect/1",
            severity=Severity.HIGH,
            scope=str(index),
            factors=(Factor(name="t", observed=1),),
        )
        for index in range(dark)
    )
    designations = tuple(
        SanctionsAssertion(
            assertion_id=sha256_hex(f"d{index}".encode())[:32],
            list_id=ListId.UK_SANCTIONS,
            snapshot_hash="a" * 64,
            subject_key=f"uk:{index}",
            subject_type=SubjectType.VESSEL,
            subject_name="NORDIC EMBER",
            imo=9074729,
            programme="SYN",
            measure=Measure.VESSEL_BLOCKING,
            valid_from_ms=NOW_MS - 90 * MS_PER_DAY,
            valid_to_ms=SENTINEL_END_MS,
            system_from_ms=NOW_MS - 90 * MS_PER_DAY,
            system_to_ms=SENTINEL_END_MS,
            source="uk_sanctions",
            source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
            licence="ogl-3.0",
        )
        for index in range(designated)
    )
    profile = (
        None
        if detentions is None
        else PscProfile(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            window_days=1095,
            inspections=5,
            detentions=detentions,
        )
    )
    return build_features(
        VesselObservation(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            findings=findings,
            designations=designations,
            psc=profile,
        )
    )


@pytest.fixture(scope="module")
def model() -> TrainedModel:
    """One model, fitted to an entirely synthetic, separable training set."""
    examples: list[TrainingExample] = []
    for index in range(80):
        risky = index % 2 == 0
        examples.append(
            TrainingExample(
                vector=vector(
                    dark=4 if risky else 0,
                    designated=1 if risky else 0,
                    detentions=2 if risky else 0,
                ),
                label=risky,
                case_id=f"case-{index}",
            )
        )
    return train_model(build_dataset(examples), clock=CLOCK)


class TestAttributions:
    """What the model's own explanation is allowed to claim."""

    def test_attributions_are_produced_and_ranked(self, model: TrainedModel) -> None:
        found = shap_attributions(model, vector(dark=4, designated=1, detentions=2))
        assert found
        magnitudes = [abs(item.impact) for item in found]
        assert magnitudes == sorted(magnitudes, reverse=True)

    def test_they_are_exact_and_do_not_move_between_runs(self, model: TrainedModel) -> None:
        # LightGBM's own pred_contrib, not a sampling explainer: an explanation that changed
        # between two reads of the same row would not be an explanation.
        subject = vector(dark=4, designated=1, detentions=2)
        first = shap_attributions(model, subject)
        again = shap_attributions(model, subject)
        assert [item.to_row() for item in first] == [item.to_row() for item in again]

    def test_the_limit_is_respected(self, model: TrainedModel) -> None:
        found = shap_attributions(model, vector(dark=4, designated=1, detentions=2), limit=2)
        assert len(found) <= 2

    def test_an_unknown_feature_is_reported_as_unknown_not_as_zero(
        self, model: TrainedModel
    ) -> None:
        subject = vector(dark=4, designated=1, detentions=None)
        rows = {item.feature: item for item in shap_attributions(model, subject, limit=99)}
        if "psc_detentions" in rows:
            assert rows["psc_detentions"].value is None

    def test_direction_is_stated_in_words(self) -> None:
        assert Attribution(feature="x", value=1.0, impact=0.4).direction == "towards risk"
        assert Attribution(feature="x", value=1.0, impact=-0.4).direction == "away from risk"
        assert Attribution(feature="x", value=None, impact=0.0).direction == "neither way"

    def test_a_model_that_cannot_explain_itself_raises_rather_than_inventing(
        self, model: TrainedModel
    ) -> None:
        class Broken:
            def predict(self, *args: object, **kwargs: object) -> object:
                raise RuntimeError("no contributions here")

        broken = TrainedModel(
            booster=Broken(),  # type: ignore[arg-type]
            feature_names=model.feature_names,
            metrics={},
            dataset={},
            label_fidelity=SourceFidelity.SYNTHETIC,
            seed=1,
            trained_at_ms=NOW_MS,
        )
        with pytest.raises(ExplanationError, match="could not explain itself"):
            shap_attributions(broken, vector(dark=1, designated=0, detentions=0))


class TestTheSecondOpinionCannotChangeTheScore:
    """The property that keeps architecture rule 8 true in code, not only in prose."""

    def test_the_composite_score_is_passed_through_untouched(self, model: TrainedModel) -> None:
        subject = vector(dark=4, designated=1, detentions=2)
        score = CompositeScorer().score(subject)
        opinion = second_opinion(score, model, subject)
        assert opinion.composite_score == score.score
        assert opinion.composite_band == score.band

    def test_asking_twice_leaves_the_score_identical(self, model: TrainedModel) -> None:
        subject = vector(dark=4, designated=1, detentions=2)
        scorer = CompositeScorer()
        score = scorer.score(subject)
        second_opinion(score, model, subject)
        second_opinion(score, model, subject)
        assert scorer.score(subject).to_row() == score.to_row()

    def test_the_score_still_reconciles_after_an_opinion_was_taken(
        self, model: TrainedModel
    ) -> None:
        subject = vector(dark=4, designated=1, detentions=2)
        score = CompositeScorer().score(subject)
        second_opinion(score, model, subject)
        assert score.reconciles(default_policy())


class TestProvenanceTravelsWithTheOpinion:
    """A probability without its label fidelity is the artefact this module exists to prevent."""

    def test_an_opinion_is_advisory_while_the_labels_are_generated(
        self, model: TrainedModel
    ) -> None:
        subject = vector(dark=4, designated=1, detentions=2)
        opinion = second_opinion(CompositeScorer().score(subject), model, subject)
        assert opinion.label_fidelity is SourceFidelity.SYNTHETIC
        assert opinion.is_advisory_only is True
        assert opinion.to_row()["advisory_only"] is True
        assert "Advisory only" in opinion.render()

    def test_a_model_fitted_to_real_outcomes_would_not_be_advisory(self) -> None:
        # Written as the opposite case so the flag is known to track fidelity rather than being
        # hard-coded true.
        opinion = SecondOpinion(
            vessel_key=HULL,
            composite_score=40.0,
            composite_band="elevated",
            model_probability=0.4,
            model_band="elevated",
            label_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        )
        assert opinion.is_advisory_only is False
        assert "Advisory only" not in opinion.render()


class TestDisagreement:
    """A gap between the two methods is surfaced, not smoothed."""

    def test_agreement_is_not_reported_as_disagreement(self) -> None:
        opinion = SecondOpinion(
            vessel_key=HULL,
            composite_score=55.0,
            composite_band="elevated",
            model_probability=0.56,
            model_band="elevated",
            label_fidelity=SourceFidelity.SYNTHETIC,
            band_gap=0,
        )
        assert opinion.disagrees is False
        assert "disagree" not in opinion.render()

    def test_a_gap_of_two_bands_is_raised_in_either_direction(self) -> None:
        for gap in (DISAGREEMENT_BANDS, -DISAGREEMENT_BANDS):
            opinion = SecondOpinion(
                vessel_key=HULL,
                composite_score=30.0,
                composite_band="low",
                model_probability=0.9,
                model_band="severe",
                label_fidelity=SourceFidelity.SYNTHETIC,
                band_gap=gap,
            )
            assert opinion.disagrees is True
            assert "disagree" in opinion.render()

    def test_one_band_apart_is_not_worth_an_analyst_s_time(self) -> None:
        opinion = SecondOpinion(
            vessel_key=HULL,
            composite_score=30.0,
            composite_band="low",
            model_probability=0.55,
            model_band="elevated",
            label_fidelity=SourceFidelity.SYNTHETIC,
            band_gap=1,
        )
        assert opinion.disagrees is False

    def test_the_gap_is_measured_in_bands_the_policy_defines(self, model: TrainedModel) -> None:
        subject = vector(dark=4, designated=1, detentions=2)
        opinion = second_opinion(CompositeScorer().score(subject), model, subject)
        assert opinion.model_band in default_policy().bands
        assert opinion.composite_band in default_policy().bands


class TestTheWrittenExplanation:
    """What a person reads, and what it keeps apart."""

    def test_the_composite_breakdown_stands_alone(self) -> None:
        score = CompositeScorer().score(vector(dark=4, designated=1, detentions=2))
        text = explain_score(score)
        assert score.vessel_key in text
        assert "Assisting model" not in text

    def test_the_model_view_is_under_its_own_heading(self, model: TrainedModel) -> None:
        subject = vector(dark=4, designated=1, detentions=2)
        score = CompositeScorer().score(subject)
        text = explain_score(score, opinion=second_opinion(score, model, subject))
        assert "Assisting model (does not affect the score above)" in text
        assert "Advisory only" in text

    def test_unknown_values_read_as_unknown_in_the_text(self, model: TrainedModel) -> None:
        subject = vector(dark=4, designated=1, detentions=None)
        score = CompositeScorer().score(subject)
        text = explain_score(score, opinion=second_opinion(score, model, subject))
        assert "unknown" in text

    def test_the_published_rows_carry_no_model_output(self, model: TrainedModel) -> None:
        # The score rows are what the API and the evidence pack publish. A model probability
        # must not travel in them.
        subject = vector(dark=4, designated=1, detentions=2)
        score = CompositeScorer().score(subject)
        second_opinion(score, model, subject)
        rows = score_rows([score])
        assert len(rows) == 1
        assert "model_probability" not in rows[0]
        assert all("shap" not in key for key in rows[0])
