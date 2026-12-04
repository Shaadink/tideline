"""Training the assisting model, and being honest about what it is worth (feature M6).

The model here is a LightGBM classifier over the same feature vector the composite score reads.
It never decides anything: the published score is the composite (see ``composite.py`` and
architecture rule 8). What the model adds is a second opinion and a set of attributions, and the
place that is useful is triage - which of two hundred elevated hulls an analyst opens first.

**The labels are the honest problem.** A supervised model needs outcomes: cases closed as true
or false. TIDELINE has none, because nobody has used it yet. Training here therefore runs on
dispositions planted by the chaos generator, and every artefact it produces is stamped
``SYNTHETIC`` and says so in the model card. A model fitted to generated labels learns the
generator, and a number that learned the generator is a number dressed as evidence. This module
is built so that fact is impossible to lose: :class:`TrainedModel` carries the fidelity of the
data it was fitted to, refuses to claim otherwise, and anything that serves a model prediction
has to carry it too.

**Determinism.** Fixed seed, single thread, ``deterministic`` and ``force_row_wise`` on. Two
runs over the same rows produce the same model file, byte for byte, which is what makes a
training run reproducible evidence rather than a story about one.

**MLflow is optional.** The registry is a convenience for a human comparing runs, not a
dependency of anything: training works with no server, logs to a local file store when asked,
and a logging failure never fails a run that has already produced a model.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import numpy as np

from tideline.common.errors import TidelineError
from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import Clock, SystemClock, iso
from tideline.scoring.features import FEATURE_ORDER, FeatureVector

#: Parameters every training run uses. Chosen small on purpose: the dataset is a few thousand
#: synthetic rows on a laptop, and a deeper model would fit the generator harder rather than
#: learn anything truer.
DEFAULT_PARAMS: Final[Mapping[str, Any]] = {
    "objective": "binary",
    "metric": "auc",
    "learning_rate": 0.05,
    "num_leaves": 15,
    "min_data_in_leaf": 20,
    "feature_fraction": 0.9,
    "bagging_fraction": 0.9,
    "bagging_freq": 1,
    "verbose": -1,
    # Reproducibility. Without these, two runs on the same rows differ in the last decimal and a
    # "deterministic" claim quietly stops being true.
    "deterministic": True,
    "force_row_wise": True,
    "num_threads": 1,
}

#: Rounds of boosting. Early stopping would need a validation split the synthetic dataset is too
#: small to spare; a fixed, modest number is the honest alternative.
DEFAULT_ROUNDS: Final[int] = 120

#: The default seed, as everything deterministic in TIDELINE uses.
DEFAULT_SEED: Final[int] = 20261202

#: What a model file is called inside its directory.
MODEL_FILE: Final[str] = "model.txt"
METADATA_FILE: Final[str] = "model.json"


class TrainingError(TidelineError):
    """A model could not be trained or loaded."""

    code = "training_error"


@dataclass(frozen=True, slots=True)
class TrainingExample:
    """One labelled hull: the features, and whether the case turned out to be real."""

    vector: FeatureVector
    label: bool
    #: Where the label came from. ``SYNTHETIC`` for a planted disposition, which is all there is
    #: today; a real closed case would be an ``OFFICIAL_REGISTER``-grade fact about an outcome.
    fidelity: SourceFidelity = SourceFidelity.SYNTHETIC
    case_id: str = ""


@dataclass(frozen=True, slots=True)
class Dataset:
    """A training set, flattened, with the provenance of its labels."""

    rows: tuple[tuple[float, ...], ...]
    labels: tuple[int, ...]
    feature_names: tuple[str, ...]
    fidelity: SourceFidelity = SourceFidelity.SYNTHETIC
    #: Value substituted for a feature with no evidence. NaN, not zero: LightGBM handles missing
    #: values natively, and zero would tell it "inspected and clean" where the truth is "never
    #: inspected".
    missing_as_nan: bool = True

    def __len__(self) -> int:
        """How many rows."""
        return len(self.rows)

    @property
    def positives(self) -> int:
        """How many rows are labelled true."""
        return sum(self.labels)

    @property
    def balance(self) -> float:
        """Share of rows labelled true."""
        return self.positives / len(self.labels) if self.labels else 0.0

    @property
    def digest(self) -> str:
        """A hash of the data, so a model can name exactly what it was fitted to."""
        payload = json.dumps(
            {"names": list(self.feature_names), "rows": self.rows, "labels": self.labels},
            sort_keys=True,
            default=lambda value: None if isinstance(value, float) and math.isnan(value) else value,
        )
        return sha256_hex(payload.encode("utf-8"))

    def to_row(self) -> dict[str, Any]:
        """Return the summary stored with a model."""
        return {
            "rows": len(self.rows),
            "positives": self.positives,
            "balance": round(self.balance, 4),
            "features": len(self.feature_names),
            "label_fidelity": str(self.fidelity),
            "digest": self.digest,
        }


def build_dataset(
    examples: Sequence[TrainingExample], *, feature_names: Sequence[str] = FEATURE_ORDER
) -> Dataset:
    """Flatten labelled examples into a dataset.

    Raises:
        TrainingError: if there are no examples, or they are not all of one label provenance -
            mixing real outcomes with planted ones would produce a model nobody could describe.
    """
    if not examples:
        raise TrainingError("a dataset needs at least one example")
    fidelities = {example.fidelity for example in examples}
    if len(fidelities) > 1:
        raise TrainingError(
            "a dataset mixes label provenances",
            found=sorted(str(item) for item in fidelities),
        )
    names = tuple(feature_names)
    rows: list[tuple[float, ...]] = []
    for example in examples:
        values = example.vector.as_mapping()
        rows.append(
            tuple(
                float("nan") if values.get(name) is None else float(values[name] or 0.0)
                for name in names
            )
        )
    return Dataset(
        rows=tuple(rows),
        labels=tuple(int(example.label) for example in examples),
        feature_names=names,
        fidelity=next(iter(fidelities)),
    )


@dataclass(frozen=True, slots=True)
class TrainedModel:
    """A fitted model, and everything needed to say what it is worth.

    The fidelity is not decoration. It travels with the model into every prediction and every
    screen that shows one, because the single most misleading thing this package could produce
    is a confident probability whose training labels were invented by its own chaos generator.
    """

    booster: Any
    feature_names: tuple[str, ...]
    metrics: Mapping[str, float]
    dataset: Mapping[str, Any]
    label_fidelity: SourceFidelity
    seed: int
    trained_at_ms: int
    params: Mapping[str, Any] = field(default_factory=dict)
    rounds: int = DEFAULT_ROUNDS

    @property
    def is_synthetic(self) -> bool:
        """True when this model was fitted to generated labels, which today it always is."""
        return self.label_fidelity is SourceFidelity.SYNTHETIC

    def predict(self, vector: FeatureVector) -> float:
        """Return the model's probability for one hull, 0-1."""
        values = vector.as_mapping()
        row = [
            float("nan") if values.get(name) is None else float(values[name] or 0.0)
            for name in self.feature_names
        ]
        raw = self.booster.predict(_matrix([tuple(row)]))
        return float(raw[0])

    def to_row(self) -> dict[str, Any]:
        """Return the metadata written beside the model and logged to the registry."""
        return {
            "feature_names": list(self.feature_names),
            "metrics": {name: round(value, 6) for name, value in self.metrics.items()},
            "dataset": dict(self.dataset),
            "label_fidelity": str(self.label_fidelity),
            "synthetic": self.is_synthetic,
            "seed": self.seed,
            "rounds": self.rounds,
            "trained_at_ms": self.trained_at_ms,
            "trained_at": iso(self.trained_at_ms),
            "params": dict(self.params),
        }

    def save(self, directory: Path) -> Path:
        """Write the model and its metadata to *directory*, and return the directory."""
        directory.mkdir(parents=True, exist_ok=True)
        self.booster.save_model(str(directory / MODEL_FILE))
        (directory / METADATA_FILE).write_text(
            json.dumps(self.to_row(), indent=2, sort_keys=True), encoding="utf-8"
        )
        return directory


def _matrix(rows: Sequence[tuple[float, ...]]) -> Any:
    """Return *rows* as a float matrix.

    LightGBM accepts a list of rows only as arrays, and a dense float matrix is also the one
    shape whose NaNs mean "unknown" to the library rather than "could not parse".
    """
    return np.asarray(rows, dtype=np.float64)


def _auc(labels: Sequence[int], scores: Sequence[float]) -> float:
    """Return the area under the ROC curve, by rank.

    Written out rather than imported so a metric in a model card does not depend on which
    version of which library was installed the day it was produced.
    """
    pairs = sorted(zip(scores, labels, strict=True), key=lambda item: item[0])
    positives = sum(labels)
    negatives = len(labels) - positives
    if positives == 0 or negatives == 0:
        return float("nan")
    rank_sum = 0.0
    index = 0
    while index < len(pairs):
        stop = index
        while stop + 1 < len(pairs) and pairs[stop + 1][0] == pairs[index][0]:
            stop += 1
        average_rank = (index + stop) / 2.0 + 1.0
        for position in range(index, stop + 1):
            if pairs[position][1] == 1:
                rank_sum += average_rank
        index = stop + 1
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def train_model(
    dataset: Dataset,
    *,
    seed: int = DEFAULT_SEED,
    rounds: int = DEFAULT_ROUNDS,
    params: Mapping[str, Any] | None = None,
    clock: Clock | None = None,
) -> TrainedModel:
    """Fit a LightGBM classifier on *dataset*.

    Raises:
        TrainingError: if the dataset has only one class, which produces a model that is right
            on every row it ever sees and wrong about the world.
    """
    if dataset.positives in (0, len(dataset)):
        raise TrainingError(
            "a dataset with one class cannot train a classifier",
            rows=len(dataset),
            positives=dataset.positives,
        )
    try:
        import lightgbm
    except ImportError as exc:  # pragma: no cover - lightgbm is a declared dependency
        raise TrainingError("lightgbm is not installed") from exc

    resolved = {**DEFAULT_PARAMS, **(params or {}), "seed": seed, "data_random_seed": seed}
    training = lightgbm.Dataset(
        _matrix(dataset.rows),
        label=list(dataset.labels),
        feature_name=list(dataset.feature_names),
        free_raw_data=False,
    )
    booster = lightgbm.train(resolved, training, num_boost_round=rounds)
    predictions = [float(value) for value in booster.predict(_matrix(dataset.rows))]
    metrics = {
        "auc_in_sample": _auc(dataset.labels, predictions),
        "mean_prediction": sum(predictions) / len(predictions),
        "rows": float(len(dataset)),
        "positives": float(dataset.positives),
    }
    return TrainedModel(
        booster=booster,
        feature_names=dataset.feature_names,
        metrics=metrics,
        dataset=dataset.to_row(),
        label_fidelity=dataset.fidelity,
        seed=seed,
        trained_at_ms=(SystemClock() if clock is None else clock).now_ms(),
        params=resolved,
        rounds=rounds,
    )


def load_model(directory: Path) -> TrainedModel:
    """Load a model written by :meth:`TrainedModel.save`.

    Raises:
        TrainingError: if the directory does not hold a model and its metadata.
    """
    model_path = directory / MODEL_FILE
    metadata_path = directory / METADATA_FILE
    if not model_path.exists() or not metadata_path.exists():
        raise TrainingError("no model in this directory", path=str(directory))
    try:
        import lightgbm
    except ImportError as exc:  # pragma: no cover - lightgbm is a declared dependency
        raise TrainingError("lightgbm is not installed") from exc
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    return TrainedModel(
        booster=lightgbm.Booster(model_file=str(model_path)),
        feature_names=tuple(metadata["feature_names"]),
        metrics=dict(metadata.get("metrics", {})),
        dataset=dict(metadata.get("dataset", {})),
        label_fidelity=SourceFidelity(metadata.get("label_fidelity", "SYNTHETIC")),
        seed=int(metadata.get("seed", DEFAULT_SEED)),
        trained_at_ms=int(metadata.get("trained_at_ms", 0)),
        params=dict(metadata.get("params", {})),
        rounds=int(metadata.get("rounds", DEFAULT_ROUNDS)),
    )


def log_to_mlflow(
    model: TrainedModel,
    *,
    tracking_uri: str,
    experiment: str = "tideline-risk",
    run_name: str = "composite-assist",
) -> str | None:
    """Log a run to MLflow, and return its id, or None when the registry is unreachable.

    Never raises. A registry is a convenience for a person comparing runs; a training run that
    has already produced a model must not be failed by a logging server being down, and a model
    that exists must not be hidden because nobody could write a note about it.
    """
    try:
        import mlflow
    except ImportError:  # pragma: no cover - mlflow is a declared dependency
        return None
    try:
        mlflow.set_tracking_uri(tracking_uri)
        mlflow.set_experiment(experiment)
        with mlflow.start_run(run_name=run_name) as run:
            mlflow.log_params({key: str(value) for key, value in model.params.items()})
            mlflow.log_metrics(
                {
                    name: value
                    for name, value in model.metrics.items()
                    if isinstance(value, float) and not math.isnan(value)
                }
            )
            # The tag that matters most: a reader of this registry must not have to dig to find
            # out that the labels were invented.
            mlflow.set_tags(
                {
                    "label_fidelity": str(model.label_fidelity),
                    "synthetic": str(model.is_synthetic).lower(),
                    "dataset_digest": str(model.dataset.get("digest", "")),
                    "seed": str(model.seed),
                }
            )
            return str(run.info.run_id)
    except Exception:
        return None


def label_from_findings(vector: FeatureVector, *, threshold: float = 1.0) -> bool:
    """A placeholder label rule for smoke tests: did this hull do anything severe?

    Not a training label for anything real, and named so nobody mistakes it for one. Real labels
    come from closed cases, which is what :class:`TrainingExample` is shaped for.
    """
    return vector.value("count_high_severity", default=0.0) >= threshold


def examples_from_vectors(
    vectors: Iterable[FeatureVector],
    *,
    label: Any = label_from_findings,
    fidelity: SourceFidelity = SourceFidelity.SYNTHETIC,
) -> tuple[TrainingExample, ...]:
    """Build labelled examples from vectors, with a callable deciding the label."""
    return tuple(
        TrainingExample(vector=vector, label=bool(label(vector)), fidelity=fidelity)
        for vector in vectors
    )
