"""Module 13: training the assisting model, and keeping it labelled (feature M6).

A smoke test, deliberately: the thing worth proving about this model is not its accuracy - it is
fitted to labels the chaos generator invented, so its accuracy means nothing about the world -
but that it trains, that it is reproducible, and above all that **it cannot lose the fact that
its labels are synthetic**. A confident probability whose provenance has gone missing is the
most misleading artefact this package could produce.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import FixedClock, from_epoch_ms
from tideline.scoring.features import VesselObservation, build_features
from tideline.scoring.train import (
    DEFAULT_SEED,
    Dataset,
    TrainingError,
    TrainingExample,
    build_dataset,
    examples_from_vectors,
    load_model,
    log_to_mlflow,
    train_model,
)

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
CLOCK = FixedClock(from_epoch_ms(NOW_MS))


def vector(*, dark: float, designated: float, detentions: float | None) -> object:
    """A feature vector built by hand from counts, through the real builder."""
    from tideline.common.hashing import sha256_hex
    from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS
    from tideline.detect.base import DetectionCode, Factor, Finding
    from tideline.reference.psc import PscProfile
    from tideline.reference.sanctions.models import (
        ListId,
        Measure,
        SanctionsAssertion,
        SubjectType,
    )

    findings = tuple(
        Finding(
            code=DetectionCode.DARK_GAP,
            vessel_key="imo:9074729",
            window_start_ms=NOW_MS - int((index + 1) * MS_PER_DAY),
            window_end_ms=NOW_MS - int((index + 1) * MS_PER_DAY) + 3_600_000,
            rule_version="detect/1",
            scope=str(index),
            factors=(Factor(name="t", observed=1),),
        )
        for index in range(int(dark))
    )
    designations = tuple(
        SanctionsAssertion(
            assertion_id=sha256_hex(f"d{index}".encode())[:32],
            list_id=ListId.UK_SANCTIONS,
            snapshot_hash="a" * 64,
            subject_key=f"uk:{index}",
            subject_type=SubjectType.VESSEL,
            subject_name="X",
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
        for index in range(int(designated))
    )
    profile = (
        None
        if detentions is None
        else PscProfile(
            vessel_key="imo:9074729",
            as_of_ms=NOW_MS,
            window_days=1095,
            inspections=5,
            detentions=int(detentions),
        )
    )
    return build_features(
        VesselObservation(
            vessel_key="imo:9074729",
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            findings=findings,
            designations=designations,
            psc=profile,
        )
    )


def training_set(rows: int = 120) -> list[TrainingExample]:
    """A small, balanced, entirely synthetic training set."""
    examples: list[TrainingExample] = []
    for index in range(rows):
        risky = index % 2 == 0
        examples.append(
            TrainingExample(
                vector=vector(
                    dark=3 if risky else 0,
                    designated=1 if risky else 0,
                    detentions=2 if risky else (None if index % 4 == 1 else 0),
                ),
                label=risky,
                case_id=f"case-{index}",
            )
        )
    return examples


class TestTheDataset:
    """What goes in, and what it is allowed to be."""

    def test_a_dataset_knows_its_shape_and_its_balance(self) -> None:
        dataset = build_dataset(training_set(20))
        assert len(dataset) == 20
        assert dataset.positives == 10
        assert dataset.balance == pytest.approx(0.5)
        assert dataset.feature_names

    def test_an_unknown_feature_becomes_nan_not_zero(self) -> None:
        # Zero would tell the model "inspected and clean" where the truth is "never inspected".
        import math

        dataset = build_dataset(
            [TrainingExample(vector=vector(dark=0, designated=0, detentions=None), label=False)]
        )
        column = dataset.feature_names.index("psc_detentions")
        assert math.isnan(dataset.rows[0][column])

    def test_an_empty_dataset_is_refused(self) -> None:
        with pytest.raises(TrainingError, match="at least one example"):
            build_dataset([])

    def test_mixing_real_and_planted_labels_is_refused(self) -> None:
        # A model fitted to both is a model nobody could describe.
        mixed = [
            TrainingExample(vector=vector(dark=1, designated=0, detentions=0), label=True),
            TrainingExample(
                vector=vector(dark=0, designated=0, detentions=0),
                label=False,
                fidelity=SourceFidelity.OFFICIAL_REGISTER,
            ),
        ]
        with pytest.raises(TrainingError, match="mixes label provenances"):
            build_dataset(mixed)

    def test_the_digest_identifies_the_data(self) -> None:
        first = build_dataset(training_set(10))
        again = build_dataset(training_set(10))
        different = build_dataset(training_set(12))
        assert first.digest == again.digest
        assert first.digest != different.digest


class TestTraining:
    """It trains, it is reproducible, and it keeps its provenance."""

    def test_a_model_trains_and_separates_the_two_classes(self) -> None:
        model = train_model(build_dataset(training_set()), clock=CLOCK)
        assert model.metrics["rows"] == 120.0
        # In-sample AUC on a dataset this separable should be near perfect; anything less means
        # the features never reached the model.
        assert model.metrics["auc_in_sample"] > 0.95

    def test_two_runs_on_the_same_rows_produce_the_same_model(self) -> None:
        dataset = build_dataset(training_set())
        first = train_model(dataset, clock=CLOCK)
        second = train_model(dataset, clock=CLOCK)
        assert first.booster.model_to_string() == second.booster.model_to_string()

    def test_a_different_seed_is_still_recorded(self) -> None:
        model = train_model(build_dataset(training_set()), seed=7, clock=CLOCK)
        assert model.seed == 7
        assert model.params["seed"] == 7

    def test_a_single_class_dataset_is_refused(self) -> None:
        # It would be right on every row it ever sees and wrong about the world.
        only_false = [
            TrainingExample(vector=vector(dark=0, designated=0, detentions=0), label=False)
            for _ in range(20)
        ]
        with pytest.raises(TrainingError, match="one class"):
            train_model(build_dataset(only_false))

    def test_the_model_predicts_higher_for_the_risky_shape(self) -> None:
        model = train_model(build_dataset(training_set()), clock=CLOCK)
        risky = model.predict(vector(dark=3, designated=1, detentions=2))
        clean = model.predict(vector(dark=0, designated=0, detentions=0))
        assert 0.0 <= clean < risky <= 1.0


class TestProvenanceCannotBeLost:
    """The one property that matters more than accuracy."""

    def test_a_model_says_its_labels_were_synthetic(self) -> None:
        model = train_model(build_dataset(training_set()), clock=CLOCK)
        assert model.label_fidelity is SourceFidelity.SYNTHETIC
        assert model.is_synthetic is True
        assert model.to_row()["synthetic"] is True

    def test_the_provenance_survives_a_save_and_a_load(self, tmp_path: Path) -> None:
        model = train_model(build_dataset(training_set()), clock=CLOCK)
        model.save(tmp_path / "model")
        loaded = load_model(tmp_path / "model")
        assert loaded.is_synthetic is True
        assert loaded.feature_names == model.feature_names
        assert loaded.seed == DEFAULT_SEED
        assert loaded.dataset["digest"] == model.dataset["digest"]

    def test_a_loaded_model_predicts_what_the_saved_one_did(self, tmp_path: Path) -> None:
        model = train_model(build_dataset(training_set()), clock=CLOCK)
        model.save(tmp_path / "model")
        loaded = load_model(tmp_path / "model")
        subject = vector(dark=3, designated=1, detentions=2)
        assert loaded.predict(subject) == pytest.approx(model.predict(subject))

    def test_loading_from_an_empty_directory_fails_loudly(self, tmp_path: Path) -> None:
        with pytest.raises(TrainingError, match="no model"):
            load_model(tmp_path)


class TestTheRegistryIsOptional:
    """A registry outage is never a training failure."""

    def test_logging_to_an_unreachable_registry_returns_none_rather_than_raising(self) -> None:
        model = train_model(build_dataset(training_set(20)), clock=CLOCK)
        assert (
            log_to_mlflow(model, tracking_uri="http://127.0.0.1:1/unreachable", experiment="x")
            is None
        )

    def test_logging_to_a_local_store_records_the_synthetic_tag(self, tmp_path: Path) -> None:
        # sqlite, not the old './mlruns' file store: MLflow 3 refuses that backend outright.
        uri = f"sqlite:///{(tmp_path / 'mlflow.db').as_posix()}"
        model = train_model(build_dataset(training_set(20)), clock=CLOCK)
        run_id = log_to_mlflow(model, tracking_uri=uri, experiment="tideline-test")
        assert run_id
        import mlflow

        mlflow.set_tracking_uri(uri)
        run = mlflow.get_run(run_id)
        assert run.data.tags["label_fidelity"] == "SYNTHETIC"
        assert run.data.tags["synthetic"] == "true"
        assert run.data.tags["dataset_digest"]


class TestTheLabelHelper:
    """Named so nobody mistakes it for a real label."""

    def test_it_labels_on_severity_and_says_so_in_its_name(self) -> None:
        examples = examples_from_vectors([vector(dark=0, designated=0, detentions=0)])
        assert len(examples) == 1
        assert examples[0].fidelity is SourceFidelity.SYNTHETIC

    def test_a_dataset_built_from_it_carries_synthetic_fidelity(self) -> None:
        examples = examples_from_vectors(
            [vector(dark=3, designated=1, detentions=2), vector(dark=0, designated=0, detentions=0)]
        )
        dataset: Dataset = build_dataset(examples)
        assert dataset.fidelity is SourceFidelity.SYNTHETIC
        assert dataset.to_row()["label_fidelity"] == "SYNTHETIC"
