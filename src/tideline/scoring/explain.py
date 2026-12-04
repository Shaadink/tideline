"""Explaining a score, and what to do when the model disagrees with it (feature M6).

Two kinds of explanation live here, and keeping them apart is the point of the module.

**The composite's breakdown is the explanation of record.** It is what the API returns, what the
workbench renders and what goes in an evidence pack, because it is the arithmetic that actually
produced the decision: the contributions add to the score exactly, and each one names the
feature, the observation and the weight behind it.

**SHAP explains the assisting model, and only that.** A SHAP value is a statement about how a
model's output moved, not about why a vessel is suspicious. Presenting one as the reason for a
decision the model did not make would be a straightforward misrepresentation, so attributions
here are always labelled with the model they came from, carry that model's label fidelity, and
never appear in the same list as the composite's contributions.

**Disagreement is information, not a problem to average away.** When the model ranks a hull far
from where the composite puts it, the useful response is to say so - a hull the composite calls
elevated and the model calls severe is worth an analyst's attention precisely because two
different methods looked at the same evidence and differed. :class:`SecondOpinion` reports that
gap. It never changes the score.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np

from tideline.common.errors import TidelineError
from tideline.common.licences import SourceFidelity
from tideline.scoring.composite import MAX_SCORE, CompositeScorer, RiskScore, ScoringPolicy
from tideline.scoring.features import FeatureVector
from tideline.scoring.train import TrainedModel

#: How many band steps apart the two methods must be before the gap is worth raising.
DISAGREEMENT_BANDS: Final[int] = 2

#: How many attributions to carry in a second opinion. Enough to be useful, few enough that
#: nobody mistakes the list for a complete account of a model with seventeen inputs.
TOP_ATTRIBUTIONS: Final[int] = 6


class ExplanationError(TidelineError):
    """An explanation could not be produced."""

    code = "explanation_error"


@dataclass(frozen=True, slots=True)
class Attribution:
    """How one feature moved the assisting model's output."""

    feature: str
    value: float | None
    impact: float

    @property
    def direction(self) -> str:
        """Which way it pushed."""
        if self.impact > 0:
            return "towards risk"
        if self.impact < 0:
            return "away from risk"
        return "neither way"

    def to_row(self) -> dict[str, Any]:
        """Return the row form, always shown under the model's own heading."""
        return {
            "feature": self.feature,
            "value": self.value,
            "impact": round(self.impact, 6),
            "direction": self.direction,
        }


@dataclass(frozen=True, slots=True)
class SecondOpinion:
    """What the assisting model made of a hull the composite has already scored."""

    vessel_key: str
    composite_score: float
    composite_band: str
    model_probability: float
    model_band: str
    label_fidelity: SourceFidelity
    attributions: tuple[Attribution, ...] = ()
    band_gap: int = 0

    @property
    def is_advisory_only(self) -> bool:
        """True while the model's labels are generated, which today they always are.

        Kept as a property rather than a comment so that anything rendering a second opinion has
        to decide what to do with it, and the honest answer - "this is a triage hint, not a
        finding" - is one attribute away.
        """
        return self.label_fidelity is SourceFidelity.SYNTHETIC

    @property
    def disagrees(self) -> bool:
        """True when the two methods are far enough apart to be worth an analyst's eye."""
        return abs(self.band_gap) >= DISAGREEMENT_BANDS

    def to_row(self) -> dict[str, Any]:
        """Return the row form, under a heading that names it as the model's view."""
        return {
            "vessel_key": self.vessel_key,
            "composite_score": round(self.composite_score, 2),
            "composite_band": self.composite_band,
            "model_probability": round(self.model_probability, 4),
            "model_band": self.model_band,
            "band_gap": self.band_gap,
            "disagrees": self.disagrees,
            "advisory_only": self.is_advisory_only,
            "label_fidelity": str(self.label_fidelity),
            "attributions": [item.to_row() for item in self.attributions],
        }

    def render(self) -> str:
        """One or two lines a person can read."""
        lead = (
            f"model says {self.model_probability:.0%} ({self.model_band}); "
            f"composite says {self.composite_score:.0f} ({self.composite_band})"
        )
        if self.disagrees:
            lead += " - they disagree, which is itself worth a look"
        if self.is_advisory_only:
            lead += ". Advisory only: the model was fitted to SYNTHETIC labels."
        return lead


def shap_attributions(
    model: TrainedModel, vector: FeatureVector, *, limit: int = TOP_ATTRIBUTIONS
) -> tuple[Attribution, ...]:
    """Return the features that moved this model's output most, largest absolute first.

    Uses LightGBM's own exact SHAP contributions (``pred_contrib``) rather than the sampling
    explainer: for a tree model they are exact, they need no background dataset, and an
    explanation that changed between runs because of a sample would not be an explanation.

    Raises:
        ExplanationError: if the model cannot produce contributions.
    """
    values = vector.as_mapping()
    row = [
        float("nan") if values.get(name) is None else float(values[name] or 0.0)
        for name in model.feature_names
    ]
    try:
        contributions = model.booster.predict(
            np.asarray([row], dtype=np.float64), pred_contrib=True
        )[0]
    except Exception as exc:
        raise ExplanationError("the model could not explain itself", detail=str(exc)) from exc
    # The last element is the expected value, not a feature.
    impacts = [
        Attribution(
            feature=name,
            value=values.get(name),
            impact=float(contributions[index]),
        )
        for index, name in enumerate(model.feature_names)
    ]
    ranked = sorted(impacts, key=lambda item: (-abs(item.impact), item.feature))
    return tuple(item for item in ranked[:limit] if item.impact != 0.0)


def _band_index(policy: ScoringPolicy, band: str) -> int:
    """Return a band's position in the ordered list of bands."""
    ordered = [name for name, _ in sorted(policy.bands.items(), key=lambda item: item[1])]
    return ordered.index(band) if band in ordered else -1


def second_opinion(
    score: RiskScore,
    model: TrainedModel,
    vector: FeatureVector,
    *,
    scorer: CompositeScorer | None = None,
) -> SecondOpinion:
    """Ask the assisting model what it makes of a hull the composite has scored.

    The composite's score is passed in rather than recomputed, so this function cannot change
    it: there is no code path here that produces a number the product publishes.
    """
    active = CompositeScorer() if scorer is None else scorer
    probability = model.predict(vector)
    model_band = active.policy.band_for(probability * MAX_SCORE)
    gap = _band_index(active.policy, model_band) - _band_index(active.policy, score.band)
    return SecondOpinion(
        vessel_key=score.vessel_key,
        composite_score=score.score,
        composite_band=score.band,
        model_probability=probability,
        model_band=model_band,
        label_fidelity=model.label_fidelity,
        attributions=shap_attributions(model, vector),
        band_gap=gap,
    )


def explain_score(score: RiskScore, *, opinion: SecondOpinion | None = None) -> str:
    """Return the full written explanation of a score, model view included but kept apart."""
    lines = [score.explain()]
    if opinion is not None:
        lines.append("")
        lines.append("Assisting model (does not affect the score above):")
        lines.append(f"  {opinion.render()}")
        for attribution in opinion.attributions:
            value = "unknown" if attribution.value is None else f"{attribution.value:g}"
            lines.append(
                f"    {attribution.impact:+.3f}  {attribution.feature}={value} "
                f"({attribution.direction})"
            )
    return "\n".join(lines)


def score_rows(scores: Sequence[RiskScore]) -> list[dict[str, Any]]:
    """Return the published rows for a batch of scores."""
    return [item.to_row() for item in scores]
