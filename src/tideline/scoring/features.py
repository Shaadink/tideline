"""What a risk score is computed from (feature M6).

A score is only defensible if the numbers behind it are. This module turns the facts TIDELINE
already holds - findings, designations as the ledger believed them, port state control history,
identity evidence - into a flat, named, bounded :class:`FeatureVector`, and nothing else. It
reads no clock, opens no connection and decides nothing.

Three properties, each of which is a test:

**As at a stated time, on both axes.** A score takes ``as_of_ms`` (what was true in the world) and
``known_at_ms`` (what TIDELINE believed, and when). Both are carried into the vector, so a score
produced today for a question about last Tuesday is reproducible next year - which is the point
of the bitemporal ledger, and would be lost if the scorer reached for "current" anything.

**Absence is a value, not a zero.** "Never inspected" and "inspected and found clean" are
different facts. A feature whose evidence is missing is recorded as missing (``None``) and the
scorer decides what to do about it, rather than being silently handed a zero that reads as good
news. A fleet that avoids inspection must not score better than one that passes it.

**Recency is explicit.** A dark gap last week and a dark gap three years ago are not the same
signal, so behavioural features are counted inside a stated window and the age of the most recent
one is carried alongside the count. The decay itself belongs to the scorer, not here: this module
states the observation, and the policy that weighs it lives in ``weights.yaml`` where it can be
changed and versioned without touching code.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from tideline.common.timeutil import MS_PER_DAY, iso
from tideline.detect.base import DetectionCode, Finding, Severity
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import Measure, SanctionsAssertion

#: How far back behavioural evidence counts, in days. Beyond this a finding is history: it stays
#: in the record and in the vessel's file, and it stops driving today's score.
DEFAULT_WINDOW_DAYS: Final[int] = 365

#: Codes that say something about evasion rather than about data quality. ``DATA_QUALITY`` is
#: excluded on purpose: a broken AIS encoder is a reason to distrust a reading, never a reason to
#: call a vessel suspicious, and letting it raise a risk score would punish the victims of bad
#: receivers (architecture rule: label honestly).
BEHAVIOUR_CODES: Final[tuple[DetectionCode, ...]] = tuple(
    code for code in DetectionCode if code.is_behaviour
)

#: Severity, as a number the scorer can weigh. Deliberately not the enum's own values: those are
#: ordering, and arithmetic on them would make HIGH exactly four times INFO by accident.
SEVERITY_WEIGHT: Final[Mapping[Severity, float]] = {
    Severity.INFO: 0.1,
    Severity.LOW: 0.3,
    Severity.MEDIUM: 0.6,
    Severity.HIGH: 1.0,
}

#: Measures that bite a vessel directly, as opposed to freezing a person's assets.
VESSEL_MEASURES: Final[frozenset[Measure]] = frozenset({Measure.VESSEL_BLOCKING, Measure.PORT_BAN})


@dataclass(frozen=True, slots=True)
class VesselObservation:
    """Everything known about one hull at one moment, as the score's input.

    Assembled by the caller from the ledger, the alert store and the reference data. Keeping it
    an explicit object rather than letting the scorer fetch things is what makes a score
    reproducible: everything that went into it is in here, and can be stored beside the result.
    """

    vessel_key: str
    as_of_ms: int
    known_at_ms: int
    findings: tuple[Finding, ...] = ()
    #: Designations in force over this hull *and* over parties linked to it, as the ledger
    #: believed them at ``known_at_ms``.
    designations: tuple[SanctionsAssertion, ...] = ()
    #: Designations reached through ownership or management rather than naming the hull itself,
    #: with the confidence of the path that found them. Kept apart, because an inferred link is
    #: not a designation and must never be scored as one.
    linked_designations: tuple[tuple[SanctionsAssertion, float], ...] = ()
    psc: PscProfile | None = None
    flag: str | None = None
    ship_type: int | None = None
    #: How much of the window the feed actually covered, 0-1. A hull nobody was watching has not
    #: been proved quiet.
    coverage: float | None = None
    #: True when the hull's identity itself is in doubt - a failed IMO checksum, a flag that does
    #: not match the MMSI's country.
    identity_doubt: bool = False
    window_days: int = DEFAULT_WINDOW_DAYS

    @property
    def window_from_ms(self) -> int:
        """The start of the behavioural window."""
        return self.as_of_ms - self.window_days * MS_PER_DAY

    def in_window(self, finding: Finding) -> bool:
        """True when a finding falls inside the window this observation covers."""
        return self.window_from_ms <= finding.window_start_ms <= self.as_of_ms


@dataclass(frozen=True, slots=True)
class Feature:
    """One named number, with the evidence that produced it."""

    name: str
    value: float | None
    detail: str = ""
    evidence: tuple[str, ...] = ()

    @property
    def is_known(self) -> bool:
        """True when there was evidence either way."""
        return self.value is not None

    def to_row(self) -> dict[str, Any]:
        """Return the row form stored beside a score."""
        return {
            "name": self.name,
            "value": self.value,
            "known": self.is_known,
            "detail": self.detail,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class FeatureVector:
    """The flat input to a score, and the record of where it came from."""

    vessel_key: str
    as_of_ms: int
    known_at_ms: int
    window_days: int
    features: tuple[Feature, ...] = ()
    #: Names in a fixed order, so a model trained on one vector can be fed another.
    order: tuple[str, ...] = field(default_factory=tuple)

    def get(self, name: str) -> Feature | None:
        """Return one feature by name, or None when this vector does not carry it."""
        for item in self.features:
            if item.name == name:
                return item
        return None

    def value(self, name: str, default: float = 0.0) -> float:
        """Return a feature's value, or *default* when it is unknown or absent.

        The default is the caller's decision and is never silently zero: the scorer passes what
        an unknown should count as, which for most features is "neutral", not "good".
        """
        found = self.get(name)
        if found is None or found.value is None:
            return default
        return found.value

    def as_mapping(self) -> dict[str, float | None]:
        """Return ``{name: value}`` in the vector's own order, for a model or a dataframe."""
        values = {item.name: item.value for item in self.features}
        return {name: values.get(name) for name in self.order or tuple(values)}

    @property
    def unknown_names(self) -> tuple[str, ...]:
        """Which features had no evidence behind them."""
        return tuple(item.name for item in self.features if not item.is_known)

    def to_row(self) -> dict[str, Any]:
        """Return the row form stored beside a score."""
        return {
            "vessel_key": self.vessel_key,
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "known_at_ms": self.known_at_ms,
            "known_at": iso(self.known_at_ms),
            "window_days": self.window_days,
            "features": [item.to_row() for item in self.features],
            "unknown": list(self.unknown_names),
        }


def _age_days(observation: VesselObservation, findings: Sequence[Finding]) -> float | None:
    """Days since the most recent of *findings*, or None when there are none."""
    if not findings:
        return None
    newest = max(finding.window_start_ms for finding in findings)
    return max(0.0, (observation.as_of_ms - newest) / MS_PER_DAY)


def _weighted(findings: Sequence[Finding]) -> float:
    """Sum the findings by severity weight."""
    return sum(SEVERITY_WEIGHT.get(finding.severity, 0.5) for finding in findings)


def behaviour_features(observation: VesselObservation) -> list[Feature]:
    """Return one count and one recency feature per behavioural code, plus the totals."""
    in_window = [
        finding
        for finding in observation.findings
        if observation.in_window(finding) and finding.code.is_behaviour
    ]
    features: list[Feature] = []
    for code in BEHAVIOUR_CODES:
        matching = [finding for finding in in_window if finding.code is code]
        key = str(code).casefold()
        features.append(
            Feature(
                name=f"count_{key}",
                value=float(len(matching)),
                detail=f"{code} findings in the last {observation.window_days} days",
                evidence=tuple(finding.alert_id for finding in matching[:8]),
            )
        )
        features.append(
            Feature(
                name=f"days_since_{key}",
                value=_age_days(observation, matching),
                detail=f"days since the most recent {code}, or unknown when there is none",
            )
        )
    severe = [finding for finding in in_window if finding.severity >= Severity.HIGH]
    features.append(
        Feature(
            name="behaviour_weighted_total",
            value=_weighted(in_window),
            detail="all behavioural findings in the window, weighted by severity",
        )
    )
    features.append(
        Feature(
            name="count_high_severity",
            value=float(len(severe)),
            detail="findings a detector graded HIGH, before any scoring",
            evidence=tuple(finding.alert_id for finding in severe[:8]),
        )
    )
    features.append(
        Feature(
            name="distinct_behaviours",
            value=float(len({finding.code for finding in in_window})),
            detail=(
                "how many different behaviours were seen: three kinds of evasion once each is a "
                "stronger signal than one kind three times"
            ),
        )
    )
    return features


def sanctions_features(observation: VesselObservation) -> list[Feature]:
    """Return the designation exposure, direct and inferred, kept strictly apart."""
    direct = [
        assertion
        for assertion in observation.designations
        if assertion.is_in_force_at(observation.as_of_ms)
    ]
    vessel_measures = [item for item in direct if item.measure in VESSEL_MEASURES]
    lists = {str(item.list_id) for item in direct}
    programmes = {item.programme for item in direct}
    linked_in_force = [
        (assertion, confidence)
        for assertion, confidence in observation.linked_designations
        if assertion.is_in_force_at(observation.as_of_ms)
    ]
    best_link = max((confidence for _, confidence in linked_in_force), default=None)
    return [
        Feature(
            name="designations_direct",
            value=float(len(direct)),
            detail="designations naming this hull, in force at the time asked about",
            evidence=tuple(item.assertion_id for item in direct[:8]),
        ),
        Feature(
            name="designation_lists",
            value=float(len(lists)),
            detail=(
                "how many different authorities designated it: two regimes agreeing is a "
                f"stronger fact than one saying it twice ({', '.join(sorted(lists)) or 'none'})"
            ),
        ),
        Feature(
            name="designation_programmes",
            value=float(len(programmes)),
            detail="distinct sanctions programmes naming this hull",
        ),
        Feature(
            name="vessel_specific_measures",
            value=float(len(vessel_measures)),
            detail="designations whose measure bites the ship itself: blocking or a port ban",
        ),
        Feature(
            name="linked_designations",
            value=float(len(linked_in_force)),
            detail=(
                "designations reached through ownership or management rather than naming the "
                "hull: a lead, never a designation"
            ),
            evidence=tuple(item.assertion_id for item, _ in linked_in_force[:8]),
        ),
        Feature(
            name="linked_confidence",
            value=best_link,
            detail="confidence of the strongest ownership path to a designated party",
        ),
    ]


def inspection_features(observation: VesselObservation) -> list[Feature]:
    """Return the port state control history, with "never inspected" said out loud."""
    profile = observation.psc
    if profile is None or profile.is_unknown:
        return [
            Feature(
                name="psc_detentions",
                value=None,
                detail="no port state control record for this hull",
            ),
            Feature(name="psc_detention_rate", value=None, detail="never inspected"),
            Feature(name="psc_days_since_detention", value=None, detail="never inspected"),
            Feature(
                name="psc_banned",
                value=None,
                detail="unknown, which is not the same as not banned",
            ),
        ]
    return [
        Feature(
            name="psc_detentions",
            value=float(profile.detentions),
            detail=f"detentions in the last {profile.window_days} days",
        ),
        Feature(
            name="psc_detention_rate",
            value=profile.detention_rate,
            detail="detentions per inspection",
        ),
        Feature(
            name="psc_days_since_detention",
            value=profile.days_since_detention,
            detail="days since the most recent detention, or unknown when there has been none",
        ),
        Feature(
            name="psc_banned",
            value=1.0 if profile.banned else 0.0,
            detail="under a regional ban",
        ),
    ]


def context_features(observation: VesselObservation) -> list[Feature]:
    """Return what is known about the evidence itself, rather than about the vessel."""
    return [
        Feature(
            name="coverage",
            value=observation.coverage,
            detail=(
                "share of the window the feed actually covered; a hull nobody was watching has "
                "not been proved quiet"
            ),
        ),
        Feature(
            name="identity_doubt",
            value=1.0 if observation.identity_doubt else 0.0,
            detail="the hull's own identifiers do not hold together",
        ),
        Feature(
            name="findings_total",
            value=float(len(observation.findings)),
            detail="every finding on file, inside the window or not",
        ),
    ]


#: The order features are presented in, and the order a model sees them in. Fixed, because a
#: model trained on one ordering and fed another produces numbers that look plausible and are not.
FEATURE_ORDER: Final[tuple[str, ...]] = tuple(
    item.name
    for item in [
        *behaviour_features(VesselObservation(vessel_key="", as_of_ms=0, known_at_ms=0)),
        *sanctions_features(VesselObservation(vessel_key="", as_of_ms=0, known_at_ms=0)),
        *inspection_features(VesselObservation(vessel_key="", as_of_ms=0, known_at_ms=0)),
        *context_features(VesselObservation(vessel_key="", as_of_ms=0, known_at_ms=0)),
    ]
)


def build_features(observation: VesselObservation) -> FeatureVector:
    """Return the feature vector for one hull at one moment.

    Pure and deterministic: the same observation always produces the same vector, in the same
    order, with the same evidence ids.
    """
    features = [
        *behaviour_features(observation),
        *sanctions_features(observation),
        *inspection_features(observation),
        *context_features(observation),
    ]
    return FeatureVector(
        vessel_key=observation.vessel_key,
        as_of_ms=observation.as_of_ms,
        known_at_ms=observation.known_at_ms,
        window_days=observation.window_days,
        features=tuple(features),
        order=FEATURE_ORDER,
    )
