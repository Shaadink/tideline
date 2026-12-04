"""Noticing that the world has moved under a score (feature M6).

A scoring policy is written against a fleet as it was. Nothing in it expires, which is the
dangerous part: when the population shifts - a new corridor comes into the feed, a receiver goes
dark for a month, a sanctions programme designates forty hulls in a week - the arithmetic keeps
producing confident numbers against a distribution nobody checked. This module measures that
shift so the check is a report rather than a hunch.

Three things are measured, because they fail differently:

* **Feature drift**, by population stability index (PSI) over a reference sample's own quantile
  bins. PSI is used rather than a hypothesis test because it does not grow more alarmed simply
  because the sample got bigger: the question here is "has the shape moved enough to matter",
  not "is the difference statistically detectable".
* **Unknown-rate drift**, separately and deliberately. A feature can hold its distribution while
  the share of hulls for which it is unknown doubles - coverage loss looks exactly like that, and
  it moves every score towards the neutral unknown contribution without moving any value.
* **Band mix**, the output side. A policy whose `severe` share triples has either found a real
  fleet or stopped discriminating, and which of those it is cannot be decided here - only raised.

PSI is computed in this file rather than imported so that a number in a drift report does not
depend on which version of which library was installed the day it was produced; the same reason
``train._auc`` is written out. Evidently remains in the environment for exploratory notebooks and
is deliberately not on this code path.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.timeutil import iso
from tideline.scoring.composite import RiskScore
from tideline.scoring.features import FeatureVector

#: Bins used for a PSI comparison. Ten is the convention and is coarse enough that a quantile
#: edge never lands on a single hull.
DEFAULT_BINS: Final[int] = 10

#: A tiny share substituted for an empty bin, so one unseen bin cannot send PSI to infinity.
EPSILON: Final[float] = 1e-6

#: The usual reading of PSI: below this, nothing to say.
PSI_STABLE: Final[float] = 0.10

#: At or above this, the feature has moved enough that the policy should be re-read.
PSI_SHIFTED: Final[float] = 0.25

#: How far the share of hulls with an unknown value may move before it is raised, in share points.
UNKNOWN_SHIFT: Final[float] = 0.10

#: How far a band's share of the population may move before it is raised, in share points.
BAND_SHIFT: Final[float] = 0.15


class DriftError(TidelineError):
    """A drift report could not be produced."""

    code = "drift_error"


def _psi(
    reference: Sequence[float], current: Sequence[float], *, bins: int = DEFAULT_BINS
) -> float:
    """Return the population stability index of *current* against *reference*.

    Bin edges come from the reference sample's quantiles, which is what makes the reference the
    reference: the same current sample scored against a different baseline is a different
    question and must not silently be the same number.
    """
    if not reference or not current:
        return 0.0
    ordered = sorted(reference)
    edges: list[float] = []
    for index in range(1, bins):
        position = index * (len(ordered) - 1) / bins
        low = math.floor(position)
        high = math.ceil(position)
        share = position - low
        edges.append(ordered[low] * (1.0 - share) + ordered[high] * share)
    edges = sorted(set(edges))

    def shares(values: Sequence[float]) -> list[float]:
        counts = [0] * (len(edges) + 1)
        for value in values:
            slot = 0
            while slot < len(edges) and value > edges[slot]:
                slot += 1
            counts[slot] += 1
        return [count / len(values) for count in counts]

    total = 0.0
    for expected, actual in zip(shares(ordered), shares(current), strict=True):
        safe_expected = max(expected, EPSILON)
        safe_actual = max(actual, EPSILON)
        total += (safe_actual - safe_expected) * math.log(safe_actual / safe_expected)
    return total


def _verdict(psi: float) -> str:
    """Return the word a reader of the report sees."""
    if psi >= PSI_SHIFTED:
        return "shifted"
    if psi >= PSI_STABLE:
        return "moving"
    return "stable"


@dataclass(frozen=True, slots=True)
class FeatureDrift:
    """How one feature's distribution and knownness have moved."""

    name: str
    psi: float
    reference_known: int
    current_known: int
    reference_unknown_share: float
    current_unknown_share: float

    @property
    def verdict(self) -> str:
        """``stable``, ``moving`` or ``shifted``."""
        return _verdict(self.psi)

    @property
    def unknown_shift(self) -> float:
        """Change in the share of hulls for which this feature is unknown."""
        return self.current_unknown_share - self.reference_unknown_share

    @property
    def coverage_lost(self) -> bool:
        """True when materially more hulls now have no value for this feature.

        Raised on its own because it is the failure a PSI over known values cannot see: the
        values that moved are the ones that stopped existing.
        """
        return self.unknown_shift >= UNKNOWN_SHIFT

    @property
    def is_notable(self) -> bool:
        """True when this feature belongs in the summary."""
        return self.psi >= PSI_STABLE or self.coverage_lost

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "feature": self.name,
            "psi": round(self.psi, 6),
            "verdict": self.verdict,
            "reference_known": self.reference_known,
            "current_known": self.current_known,
            "reference_unknown_share": round(self.reference_unknown_share, 4),
            "current_unknown_share": round(self.current_unknown_share, 4),
            "unknown_shift": round(self.unknown_shift, 4),
            "coverage_lost": self.coverage_lost,
        }


@dataclass(frozen=True, slots=True)
class BandDrift:
    """How the share of hulls in one band has moved."""

    band: str
    reference_share: float
    current_share: float

    @property
    def shift(self) -> float:
        """Change in share, in share points."""
        return self.current_share - self.reference_share

    @property
    def is_notable(self) -> bool:
        """True when the move is large enough to raise."""
        return abs(self.shift) >= BAND_SHIFT

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "band": self.band,
            "reference_share": round(self.reference_share, 4),
            "current_share": round(self.current_share, 4),
            "shift": round(self.shift, 4),
            "notable": self.is_notable,
        }


@dataclass(frozen=True, slots=True)
class DriftReport:
    """One comparison of a current population against a reference one."""

    model_version: str
    reference_rows: int
    current_rows: int
    as_of_ms: int
    features: tuple[FeatureDrift, ...] = ()
    bands: tuple[BandDrift, ...] = ()
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def shifted(self) -> tuple[FeatureDrift, ...]:
        """Features whose distribution has moved enough to re-read the policy, worst first."""
        return tuple(
            sorted(
                (item for item in self.features if item.psi >= PSI_SHIFTED),
                key=lambda item: (-item.psi, item.name),
            )
        )

    @property
    def coverage_losses(self) -> tuple[FeatureDrift, ...]:
        """Features that are unknown for materially more hulls than before."""
        return tuple(
            sorted(
                (item for item in self.features if item.coverage_lost),
                key=lambda item: (-item.unknown_shift, item.name),
            )
        )

    @property
    def needs_attention(self) -> bool:
        """True when anything in this report should reach a person.

        Drift is never an error and never changes a score: a report that needs attention is a
        prompt to re-read ``weights.yaml``, or to look at why a feed stopped arriving.
        """
        return bool(self.shifted or self.coverage_losses) or any(
            item.is_notable for item in self.bands
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form published to the control tower."""
        return {
            "model_version": self.model_version,
            "reference_rows": self.reference_rows,
            "current_rows": self.current_rows,
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "needs_attention": self.needs_attention,
            "features": [item.to_row() for item in self.features if item.is_notable],
            "bands": [item.to_row() for item in self.bands],
            "notes": list(self.notes),
        }

    def render(self) -> str:
        """A short account a person can read without the UI."""
        lines = [
            f"drift {self.model_version}: {self.current_rows} hulls against "
            f"{self.reference_rows} reference, as at {iso(self.as_of_ms)}"
        ]
        if not self.needs_attention:
            lines.append("  nothing has moved enough to act on")
        for item in self.shifted:
            lines.append(f"  shifted  {item.name} PSI {item.psi:.3f}")
        for item in self.coverage_losses:
            lines.append(
                f"  coverage {item.name} unknown for "
                f"{item.current_unknown_share:.0%} of hulls, was "
                f"{item.reference_unknown_share:.0%}"
            )
        for band in self.bands:
            if band.is_notable:
                lines.append(
                    f"  band     {band.band} {band.reference_share:.0%} -> {band.current_share:.0%}"
                )
        lines.extend(f"  note     {note}" for note in self.notes)
        return "\n".join(lines)


def _columns(vectors: Sequence[FeatureVector]) -> tuple[dict[str, list[float]], dict[str, int]]:
    """Return known values per feature, and how many hulls had no value for it."""
    values: dict[str, list[float]] = {}
    unknown: dict[str, int] = {}
    for vector in vectors:
        for name, value in vector.as_mapping().items():
            column = values.setdefault(name, [])
            unknown.setdefault(name, 0)
            if value is None:
                unknown[name] += 1
            else:
                column.append(float(value))
    return values, unknown


def feature_drift(
    reference: Sequence[FeatureVector],
    current: Sequence[FeatureVector],
    *,
    bins: int = DEFAULT_BINS,
) -> tuple[FeatureDrift, ...]:
    """Compare two populations of feature vectors, feature by feature.

    Raises:
        DriftError: if either population is empty, which would make every number here a
            statement about nothing.
    """
    if not reference or not current:
        raise DriftError(
            "drift needs a reference population and a current one",
            reference_rows=len(reference),
            current_rows=len(current),
        )
    reference_values, reference_unknown = _columns(reference)
    current_values, current_unknown = _columns(current)
    names = sorted(set(reference_values) | set(current_values))
    return tuple(
        FeatureDrift(
            name=name,
            psi=_psi(reference_values.get(name, []), current_values.get(name, []), bins=bins),
            reference_known=len(reference_values.get(name, [])),
            current_known=len(current_values.get(name, [])),
            reference_unknown_share=reference_unknown.get(name, 0) / len(reference),
            current_unknown_share=current_unknown.get(name, 0) / len(current),
        )
        for name in names
    )


def band_drift(
    reference: Sequence[RiskScore], current: Sequence[RiskScore], *, bands: Sequence[str] = ()
) -> tuple[BandDrift, ...]:
    """Compare the band mix of two populations of scores."""
    if not reference or not current:
        raise DriftError(
            "a band comparison needs scores on both sides",
            reference_rows=len(reference),
            current_rows=len(current),
        )

    def shares(scores: Sequence[RiskScore]) -> Mapping[str, float]:
        counts: dict[str, int] = {}
        for score in scores:
            counts[score.band] = counts.get(score.band, 0) + 1
        return {name: count / len(scores) for name, count in counts.items()}

    before = shares(reference)
    after = shares(current)
    names = list(bands) if bands else sorted(set(before) | set(after))
    return tuple(
        BandDrift(
            band=name,
            reference_share=before.get(name, 0.0),
            current_share=after.get(name, 0.0),
        )
        for name in names
    )


def build_report(
    reference: Sequence[FeatureVector],
    current: Sequence[FeatureVector],
    *,
    model_version: str,
    as_of_ms: int,
    reference_scores: Sequence[RiskScore] = (),
    current_scores: Sequence[RiskScore] = (),
    bins: int = DEFAULT_BINS,
) -> DriftReport:
    """Build the whole report: feature drift, coverage loss and, when given, band mix."""
    features = feature_drift(reference, current, bins=bins)
    bands: tuple[BandDrift, ...] = ()
    notes: list[str] = []
    if reference_scores and current_scores:
        bands = band_drift(reference_scores, current_scores)
    else:
        notes.append("no scores were supplied, so the band mix was not compared")
    losses = [item for item in features if item.coverage_lost]
    if losses:
        notes.append(
            "more hulls now have no value for "
            + ", ".join(item.name for item in losses)
            + "; check the feed before reading the scores as a change in behaviour"
        )
    return DriftReport(
        model_version=model_version,
        reference_rows=len(reference),
        current_rows=len(current),
        as_of_ms=as_of_ms,
        features=features,
        bands=bands,
        notes=tuple(notes),
    )
