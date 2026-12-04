"""The composite risk score, and why it is not a model (feature M6).

This is the number TIDELINE publishes. It is a weighted sum over the feature vector, defined by
``weights.yaml``, and it is deliberately the simplest thing that can carry the weight put on it.

**Why the published score is arithmetic and the model is an assistant.** A screening decision
gets challenged. It is challenged by the customer whose vessel was held, by the customer's
lawyer, and eventually by a regulator who wants to know why this hull and not that one. The
answer has to be a sentence a person can check: "34 of the 72 is a designation in force on the
day you asked, 9 is a cloned identity nine days ago, 7 is two detentions." A gradient-boosted
model can be explained with SHAP, and SHAP is in this package, but an explanation reconstructed
after the fact is not the same thing as a decision made from stated reasons - and architecture
rule 8 keeps models out of the path that decides. So the model sits beside this one, and where
the two disagree, that disagreement is surfaced as a finding about the *score*, not folded into
it (see ``explain.py``).

**Contributions add up to the score, exactly.** Not approximately, not after rounding - the test
checks it to the floating-point epsilon. A breakdown that does not reconcile is worse than no
breakdown, because it invites the reader to trust it.

**Three bounded ideas, all in the YAML:**

*Saturation.* A factor reaches its full weight at ``full_at`` and goes no higher, through a
concave curve. The second dark gap matters much less than the first and the fortieth barely at
all; without this, one hull with a flapping receiver would outrank a sanctioned tanker.

*Decay.* Behaviour fades with a half-life; designations do not. A gap last week and a gap three
years ago are not the same signal, and a designation is in force or it is not.

*Unknowns are neutral.* A feature with no evidence contributes ``unknown_share`` of its weight -
not zero. "Never inspected" must not score better than "inspected and clean", or the system
would reward hulls that avoid inspection, which is precisely the population it exists to find.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat, model_validator

from tideline.common.errors import ConfigError
from tideline.common.timeutil import iso
from tideline.scoring.features import FeatureVector, VesselObservation, build_features

#: Where the shipped weights live.
WEIGHTS_PATH: Final[Path] = Path(__file__).with_name("weights.yaml")

#: The highest score. Fixed at 100 because every consumer - the API, the workbench, a tenant's
#: own threshold - treats it as a percentage of the worst case this policy can describe.
MAX_SCORE: Final[float] = 100.0


class ScoringConfigError(ConfigError):
    """The scoring policy could not be loaded."""

    code = "scoring_config_error"


class FactorWeight(BaseModel):
    """One factor of the composite score."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    feature: str = Field(min_length=1, max_length=64)
    weight: PositiveFloat
    #: The value at which this factor contributes its whole weight.
    full_at: PositiveFloat = 1.0
    decays: bool = False
    age_feature: str | None = None
    #: A feature whose value (0-1) scales this factor, for inferred rather than stated evidence.
    requires_confidence: str | None = None
    explain: str = ""

    @model_validator(mode="after")
    def _decay_needs_an_age(self) -> FactorWeight:
        """A factor cannot decay without something to measure its age by."""
        if self.decays and not self.age_feature:
            raise ValueError(f"factor {self.name} decays but names no age_feature")
        return self


class ScoringPolicy(BaseModel):
    """Every weight, band and curve the composite score is computed from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_version: str = Field(min_length=1, max_length=64)
    description: str = ""
    bands: Mapping[str, NonNegativeFloat]
    unknown_share: float = Field(default=0.35, ge=0.0, le=1.0)
    behaviour_half_life_days: PositiveFloat = 120.0
    factors: tuple[FactorWeight, ...]

    @model_validator(mode="after")
    def _shape(self) -> ScoringPolicy:
        """Check the policy is usable, and says what version it is.

        Raises:
            ValueError: if the version has no number, two factors share a name, or the bands do
                not start at zero - which would leave a score with no band at all.
        """
        prefix, _, number = self.model_version.partition("/")
        if not prefix or not number.isdigit():
            raise ValueError("model_version must look like 'composite/1'")
        names = [factor.name for factor in self.factors]
        if len(names) != len(set(names)):
            raise ValueError("two scoring factors share a name")
        if not self.factors:
            raise ValueError("a scoring policy with no factors scores nothing")
        if min(self.bands.values(), default=1.0) != 0.0:
            raise ValueError("the lowest band must start at zero, or a score can fall outside")
        return self

    @property
    def total_weight(self) -> float:
        """The score a hull would get if every factor were at its worst."""
        return sum(factor.weight for factor in self.factors)

    def band_for(self, score: float) -> str:
        """Return the band a score falls in."""
        chosen = ""
        for name, lower in sorted(self.bands.items(), key=lambda item: item[1]):
            if score >= lower:
                chosen = name
        return chosen


def load_policy(path: Path | None = None) -> ScoringPolicy:
    """Load a scoring policy from YAML.

    Raises:
        ScoringConfigError: if the file is missing or does not describe a policy.
    """
    resolved = WEIGHTS_PATH if path is None else path
    try:
        document = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ScoringConfigError("scoring weights cannot be read", path=str(resolved)) from exc
    except yaml.YAMLError as exc:
        raise ScoringConfigError("scoring weights are not valid YAML", path=str(resolved)) from exc
    if not isinstance(document, dict):
        raise ScoringConfigError("scoring weights are not a mapping", path=str(resolved))
    try:
        return ScoringPolicy.model_validate(document)
    except ValueError as exc:
        raise ScoringConfigError(
            "scoring weights are not a usable policy", path=str(resolved), detail=str(exc)
        ) from exc


@lru_cache(maxsize=1)
def default_policy() -> ScoringPolicy:
    """The shipped policy, loaded once."""
    return load_policy()


def saturate(value: float, full_at: float) -> float:
    """Return 0-1: how much of a factor's weight a value earns.

    Concave and bounded, reaching about 0.63 of the weight at ``full_at`` and approaching 1
    after that. The first occurrence of a behaviour is most of what it is going to say; the
    fortieth adds almost nothing, and a linear scale would let one noisy receiver outrank a
    designation.
    """
    if value <= 0.0 or full_at <= 0.0:
        return 0.0
    return 1.0 - math.exp(-value / full_at)


def decay(age_days: float | None, half_life_days: float) -> float:
    """Return 0-1: how much of its weight a finding of this age keeps.

    An unknown age keeps the whole weight: the caller only asks when a finding exists, and if
    its age cannot be established, discounting it would be guessing in the vessel's favour.
    """
    if age_days is None or age_days <= 0.0 or half_life_days <= 0.0:
        return 1.0
    return float(0.5 ** (age_days / half_life_days))


@dataclass(frozen=True, slots=True)
class Contribution:
    """One factor's share of a score, with the arithmetic shown."""

    name: str
    feature: str
    observed: float | None
    weight: float
    saturation: float
    decay: float
    confidence: float
    points: float
    known: bool
    explain: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API and the workbench render."""
        return {
            "name": self.name,
            "feature": self.feature,
            "observed": self.observed,
            "weight": round(self.weight, 4),
            "saturation": round(self.saturation, 4),
            "decay": round(self.decay, 4),
            "confidence": round(self.confidence, 4),
            "points": round(self.points, 4),
            "known": self.known,
            "explain": self.explain,
        }

    def render(self) -> str:
        """One line a person can read."""
        value = "unknown" if self.observed is None else f"{self.observed:g}"
        return f"{self.points:+.1f}  {self.name} ({self.feature}={value}) - {self.explain}"


@dataclass(frozen=True, slots=True)
class RiskScore:
    """A hull's composite risk at one moment, and every reason for it."""

    vessel_key: str
    as_of_ms: int
    known_at_ms: int
    score: float
    band: str
    model_version: str
    contributions: tuple[Contribution, ...] = ()
    unknown_features: tuple[str, ...] = ()
    features: FeatureVector | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def points(self) -> float:
        """The raw points before scaling to 100."""
        return sum(item.points for item in self.contributions)

    @property
    def top(self) -> tuple[Contribution, ...]:
        """Contributions that actually moved the score, largest first."""
        return tuple(
            sorted(
                (item for item in self.contributions if item.points > 0.0),
                key=lambda item: (-item.points, item.name),
            )
        )

    def reconciles(self, policy: ScoringPolicy, *, tolerance: float = 1e-9) -> bool:
        """True when the contributions add up to the published score.

        A breakdown that does not reconcile is worse than no breakdown: it invites the reader to
        trust it. This is asserted in the tests, not merely available.
        """
        expected = MAX_SCORE * self.points / policy.total_weight
        return abs(expected - self.score) <= tolerance

    def to_row(self) -> dict[str, Any]:
        """Return the row form published to Gold, the API and evidence packs."""
        return {
            "vessel_key": self.vessel_key,
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "known_at_ms": self.known_at_ms,
            "known_at": iso(self.known_at_ms),
            "score": round(self.score, 2),
            "band": self.band,
            "model_version": self.model_version,
            "contributions": [item.to_row() for item in self.contributions if item.points > 0.0],
            "unknown_features": list(self.unknown_features),
            "notes": list(self.notes),
        }

    def explain(self) -> str:
        """A short account of the score a person can read without the UI."""
        lines = [
            f"{self.vessel_key}: {self.score:.0f}/100 ({self.band}) "
            f"as at {iso(self.as_of_ms)}, known at {iso(self.known_at_ms)} "
            f"[{self.model_version}]"
        ]
        lines.extend(f"  {item.render()}" for item in self.top)
        if self.unknown_features:
            lines.append(
                f"  no evidence either way for: {', '.join(sorted(self.unknown_features))}"
            )
        return "\n".join(lines)


class CompositeScorer:
    """Turns a feature vector into a score that explains itself."""

    def __init__(self, *, policy: ScoringPolicy | None = None) -> None:
        """Create a scorer over a policy, using the shipped weights by default."""
        self._policy = default_policy() if policy is None else policy

    @property
    def policy(self) -> ScoringPolicy:
        """The policy this scorer applies."""
        return self._policy

    @property
    def model_version(self) -> str:
        """The version every score carries."""
        return self._policy.model_version

    def score(self, vector: FeatureVector) -> RiskScore:
        """Score one feature vector.

        Deterministic: the same vector always produces the same score, the same band and the
        same breakdown, under the same policy version.
        """
        contributions = [self._contribution(factor, vector) for factor in self._policy.factors]
        points = sum(item.points for item in contributions)
        score = MAX_SCORE * points / self._policy.total_weight
        unknown = tuple(item.feature for item in contributions if not item.known)
        notes: list[str] = []
        if unknown:
            notes.append(
                "features with no evidence either way were scored neutral, at "
                f"{self._policy.unknown_share:.0%} of their weight: they neither helped nor hurt"
            )
        return RiskScore(
            vessel_key=vector.vessel_key,
            as_of_ms=vector.as_of_ms,
            known_at_ms=vector.known_at_ms,
            score=score,
            band=self._policy.band_for(score),
            model_version=self._policy.model_version,
            contributions=tuple(contributions),
            unknown_features=unknown,
            features=vector,
            notes=tuple(notes),
        )

    def score_observation(self, observation: VesselObservation) -> RiskScore:
        """Build the features for an observation and score them."""
        return self.score(build_features(observation))

    def _contribution(self, factor: FactorWeight, vector: FeatureVector) -> Contribution:
        """Compute one factor's share."""
        feature = vector.get(factor.feature)
        if feature is None or feature.value is None:
            # Neutral, not zero: see the module docstring.
            share = self._policy.unknown_share
            return Contribution(
                name=factor.name,
                feature=factor.feature,
                observed=None,
                weight=factor.weight,
                saturation=share,
                decay=1.0,
                confidence=1.0,
                points=factor.weight * share,
                known=False,
                explain=f"{factor.explain} (no evidence either way)".strip(),
            )

        saturation = saturate(float(feature.value), factor.full_at)
        age = vector.value(factor.age_feature, default=0.0) if factor.age_feature else None
        aged = (
            decay(age, self._policy.behaviour_half_life_days)
            if factor.decays and feature.value > 0.0
            else 1.0
        )
        confidence = 1.0
        if factor.requires_confidence is not None:
            # An inferred link is a lead, not a fact: it carries only the weight its own path
            # earned. With no confidence recorded, it carries none.
            confidence = vector.value(factor.requires_confidence, default=0.0)
        points = factor.weight * saturation * aged * confidence
        return Contribution(
            name=factor.name,
            feature=factor.feature,
            observed=float(feature.value),
            weight=factor.weight,
            saturation=saturation,
            decay=aged,
            confidence=confidence,
            points=points,
            known=True,
            explain=factor.explain,
        )


def score_many(
    observations: Sequence[VesselObservation], *, scorer: CompositeScorer | None = None
) -> tuple[RiskScore, ...]:
    """Score a batch of hulls, highest first then by key, so output order is never incidental."""
    active = CompositeScorer() if scorer is None else scorer
    scores = [active.score_observation(observation) for observation in observations]
    return tuple(sorted(scores, key=lambda item: (-item.score, item.vessel_key)))
