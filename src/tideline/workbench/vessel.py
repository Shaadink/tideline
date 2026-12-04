"""Vessel 360: everything known about one hull, assembled for a person (feature M7).

The screen an investigator spends their day on. It answers four questions in one place - who is
this hull, what has it done, who is it connected to, and what do we not know - and the fourth is
the one most products leave out.

Three rules shape the assembly.

**It asserts nothing of its own.** Every panel is built from material produced elsewhere: the
identity history from the SCD, findings from the detectors, designations from the bitemporal
ledger, the score from the composite policy, exposure from the entity graph. This module arranges
and labels; it never computes a new fact about a ship, because a figure that exists only on a
summary screen cannot be reproduced from the ledger later.

**Inference is never shown as a record.** A designation on this hull and an ownership path to a
designated company are separate panels with separate wording, and the path carries its
confidence. The screen is read by people who make legal decisions, and the difference between
"this ship is designated" and "this ship's owner may be connected to a designated company" is
the entire difference between those decisions.

**Gaps are rendered, not hidden.** Unknown features, AIS coverage caveats, and the single
sentence that a dark gap in open water may be a coverage limit rather than a vessel going dark
(LIMITATIONS.md item 1) travel with the view, so an empty panel is never read as a clean record.

Everything here is a pure value built from inputs, so the same hull at the same moment produces
the same view and a screenshot in a demo is reproducible.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tideline.common.timeutil import MS_PER_DAY, iso
from tideline.detect.base import Finding, Severity
from tideline.entity.graph import Exposure
from tideline.entity.identity_scd import IdentityHistory
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import SanctionsAssertion
from tideline.scoring.composite import RiskScore
from tideline.workbench.models import Case

#: How long a hull's behaviour panel looks back by default.
DEFAULT_LOOKBACK_DAYS: int = 365

#: The sentence that goes with every absence of positions. Written once, carried by the view, so
#: no panel can render "no gaps found" as "clean".
COVERAGE_CAVEAT: str = (
    "Positions come from terrestrial AIS receivers. Beyond roughly 40 nautical miles from a "
    "receiver there may be no coverage, so an absence of positions is not by itself evidence "
    "that a vessel went dark."
)


@dataclass(frozen=True, slots=True)
class IdentityPanel:
    """Who the hull is, and what it has been called."""

    vessel_key: str
    imo: int | None = None
    mmsi: int | None = None
    name: str | None = None
    flag: str | None = None
    call_sign: str | None = None
    vessel_type: str | None = None
    history: IdentityHistory | None = None

    @property
    def name_changes(self) -> int:
        """How many times the name has changed in the recorded history."""
        if self.history is None:
            return 0
        return sum(1 for change in self.history.changes() if "vessel_name" in change.changed)

    @property
    def flag_changes(self) -> int:
        """How many times the flag has changed."""
        if self.history is None:
            return 0
        return sum(1 for change in self.history.changes() if "flag" in change.changed)

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "vessel_key": self.vessel_key,
            "imo": self.imo,
            "mmsi": self.mmsi,
            "name": self.name,
            "flag": self.flag,
            "call_sign": self.call_sign,
            "vessel_type": self.vessel_type,
            "name_changes": self.name_changes,
            "flag_changes": self.flag_changes,
            "spans": 0 if self.history is None else len(self.history.spans),
        }


@dataclass(frozen=True, slots=True)
class BehaviourPanel:
    """What the hull has done, by code, newest first."""

    findings: tuple[Finding, ...] = ()
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    as_of_ms: int = 0

    @property
    def by_code(self) -> dict[str, int]:
        """How many findings of each code."""
        counts: dict[str, int] = {}
        for finding in self.findings:
            key = str(finding.code)
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def worst_severity(self) -> Severity | None:
        """The highest severity in the window."""
        return max((finding.severity for finding in self.findings), default=None)

    @property
    def most_recent_ms(self) -> int | None:
        """When the newest finding in the window started."""
        return max((finding.window_start_ms for finding in self.findings), default=None)

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "lookback_days": self.lookback_days,
            "count": len(self.findings),
            "by_code": self.by_code,
            "worst_severity": None if self.worst_severity is None else self.worst_severity.name,
            "most_recent_ms": self.most_recent_ms,
            "most_recent": None if self.most_recent_ms is None else iso(self.most_recent_ms),
            "findings": [
                {
                    "alert_id": finding.alert_id,
                    "code": str(finding.code),
                    "severity": finding.severity.name,
                    "window_start_ms": finding.window_start_ms,
                    "window_start": iso(finding.window_start_ms),
                    "window_end_ms": finding.window_end_ms,
                    "scope": finding.scope,
                    "factors": [factor.to_row() for factor in finding.factors],
                }
                for finding in sorted(
                    self.findings, key=lambda item: (-item.window_start_ms, str(item.code))
                )
            ],
            "caveat": COVERAGE_CAVEAT,
        }


@dataclass(frozen=True, slots=True)
class SanctionsPanel:
    """Designations on this hull, and separately the paths that merely lead to one."""

    direct: tuple[SanctionsAssertion, ...] = ()
    exposure: Exposure | None = None
    as_of_ms: int = 0
    known_at_ms: int = 0

    @property
    def is_designated(self) -> bool:
        """True when a published list names this hull itself."""
        return bool(self.direct)

    @property
    def lists(self) -> tuple[str, ...]:
        """Which authorities name it, sorted."""
        return tuple(sorted({str(item.list_id) for item in self.direct}))

    @property
    def inferred_confidence(self) -> float | None:
        """The strongest ownership path's confidence, when there is one."""
        if self.exposure is None or not self.exposure.paths:
            return None
        return max(path.confidence for path in self.exposure.paths)

    def to_row(self) -> dict[str, Any]:
        """Return the row form.

        ``direct`` and ``inferred`` are separate keys with separate wording on purpose: a
        renderer cannot accidentally merge a legal fact with a graph walk.
        """
        return {
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms) if self.as_of_ms else None,
            "known_at_ms": self.known_at_ms,
            "is_designated": self.is_designated,
            "lists": list(self.lists),
            "direct": [
                {
                    "assertion_id": item.assertion_id,
                    "list_id": str(item.list_id),
                    "subject_name": item.subject_name,
                    "programme": item.programme,
                    "measure": str(item.measure),
                    "valid_from_ms": item.valid_from_ms,
                    "valid_from": iso(item.valid_from_ms),
                    "source": item.source,
                    "licence": item.licence,
                }
                for item in self.direct
            ],
            "inferred": {
                "explanation": (
                    "An ownership or management path to a designated party. This is a lead "
                    "derived from public sources, not a designation of this vessel."
                ),
                "confidence": self.inferred_confidence,
                "paths": [] if self.exposure is None else self.exposure.to_row()["paths"],
            },
        }


@dataclass(frozen=True, slots=True)
class RiskPanel:
    """The composite score, its breakdown, and what it did not know."""

    score: RiskScore | None = None

    @property
    def unknown_count(self) -> int:
        """How many features had no value."""
        return 0 if self.score is None else len(self.score.unknown_features)

    def to_row(self) -> dict[str, Any]:
        """Return the row form, breakdown included."""
        if self.score is None:
            return {
                "scored": False,
                "explanation": "This hull has not been scored yet; no band is shown.",
            }
        return {
            "scored": True,
            **self.score.to_row(),
            "unknown_count": self.unknown_count,
            "explanation": self.score.explain(),
        }


@dataclass(frozen=True, slots=True)
class HistoryPanel:
    """Port state control, and the cases this hull has had before."""

    psc: PscProfile | None = None
    cases: tuple[Case, ...] = ()

    @property
    def previous_adverse(self) -> int:
        """How many previous cases on this hull closed against the vessel."""
        return sum(
            1
            for case in self.cases
            if case.decision is not None and case.decision.outcome.is_adverse
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "psc": None if self.psc is None else self.psc.to_row(),
            "psc_known": self.psc is not None,
            "cases": [
                {
                    "case_id": case.case_id,
                    "state": case.state.value,
                    "opened_at_ms": case.opened_at_ms,
                    "opened_at": iso(case.opened_at_ms),
                    "outcome": None if case.decision is None else case.decision.outcome.value,
                }
                for case in sorted(self.cases, key=lambda item: -item.opened_at_ms)
            ],
            "previous_adverse": self.previous_adverse,
        }


@dataclass(frozen=True, slots=True)
class Vessel360:
    """One hull, as at one moment in valid time and known at one moment in system time."""

    vessel_key: str
    as_of_ms: int
    known_at_ms: int
    identity: IdentityPanel
    behaviour: BehaviourPanel
    sanctions: SanctionsPanel
    risk: RiskPanel
    history: HistoryPanel
    caveats: tuple[str, ...] = field(default_factory=tuple)

    @property
    def headline(self) -> str:
        """One line a person reads first, and which never overstates what is known."""
        name = self.identity.name or self.vessel_key
        if self.sanctions.is_designated:
            return f"{name}: named on {', '.join(self.sanctions.lists)}"
        if self.risk.score is not None:
            return f"{name}: {self.risk.score.band} risk ({self.risk.score.score:.0f}/100)"
        if self.behaviour.findings:
            return f"{name}: {len(self.behaviour.findings)} detections, not yet scored"
        return f"{name}: nothing recorded in this window"

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns and the UI renders."""
        return {
            "vessel_key": self.vessel_key,
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "known_at_ms": self.known_at_ms,
            "known_at": iso(self.known_at_ms),
            "headline": self.headline,
            "identity": self.identity.to_row(),
            "behaviour": self.behaviour.to_row(),
            "sanctions": self.sanctions.to_row(),
            "risk": self.risk.to_row(),
            "history": self.history.to_row(),
            "caveats": list(self.caveats),
        }


def build_vessel_360(
    *,
    vessel_key: str,
    as_of_ms: int,
    known_at_ms: int | None = None,
    identity: IdentityHistory | None = None,
    facts: Mapping[str, Any] | None = None,
    findings: Sequence[Finding] = (),
    designations: Sequence[SanctionsAssertion] = (),
    exposure: Exposure | None = None,
    score: RiskScore | None = None,
    psc: PscProfile | None = None,
    cases: Sequence[Case] = (),
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> Vessel360:
    """Assemble the 360 view for one hull.

    The window is closed at both ends in valid time: a finding older than the lookback and a
    finding dated after *as_of_ms* are both left out, so asking what was known on a Tuesday is
    never answered with Wednesday's evidence. Designations are filtered the same way, through
    the ledger's own ``is_in_force_at``.
    """
    known = as_of_ms if known_at_ms is None else known_at_ms
    window_start = as_of_ms - lookback_days * MS_PER_DAY
    in_window = tuple(
        finding
        for finding in findings
        if window_start <= finding.window_start_ms <= as_of_ms and finding.vessel_key == vessel_key
    )
    in_force = tuple(item for item in designations if item.is_in_force_at(as_of_ms))
    known_facts = dict(facts or {})
    caveats = [COVERAGE_CAVEAT]
    if psc is None:
        caveats.append(
            "This hull has no port state control record in the free inspection data, which "
            "means it was not found there - not that it has never been inspected."
        )
    if score is not None and score.unknown_features:
        caveats.append(
            "Some factors behind the score are unknown and contribute a neutral share: "
            + ", ".join(sorted(score.unknown_features))
        )
    return Vessel360(
        vessel_key=vessel_key,
        as_of_ms=as_of_ms,
        known_at_ms=known,
        identity=IdentityPanel(
            vessel_key=vessel_key,
            imo=known_facts.get("imo"),
            mmsi=known_facts.get("mmsi"),
            name=known_facts.get("name"),
            flag=known_facts.get("flag"),
            call_sign=known_facts.get("call_sign"),
            vessel_type=known_facts.get("vessel_type"),
            history=identity,
        ),
        behaviour=BehaviourPanel(
            findings=in_window, lookback_days=lookback_days, as_of_ms=as_of_ms
        ),
        sanctions=SanctionsPanel(
            direct=in_force, exposure=exposure, as_of_ms=as_of_ms, known_at_ms=known
        ),
        risk=RiskPanel(score=score),
        history=HistoryPanel(psc=psc, cases=tuple(cases)),
        caveats=tuple(caveats),
    )
