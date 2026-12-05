"""Where the hull screen's material comes from (feature M7).

:func:`~tideline.workbench.vessel.build_vessel_360` assembles a view from findings, designations,
exposure, a score and an inspection record. Something has to fetch those, and in this product
they live in four different places: Gold tables on Delta, the bitemporal ledger in Postgres, the
entity graph in memory, the scoring policy in code.

Rather than let the API reach into all four, the router asks a :class:`Vessel360Source`. Two
implementations exist by design:

* :class:`MemorySource` - holds material handed to it. What the tests, the chaos runner and the
  demo seed use, and what makes a hull screen in a recording reproducible.
* the Gold-backed source, which arrives with M10 when the DuckDB/Delta read path exists.

The protocol is deliberately a *query*, not a repository: one call, one hull, one moment in each
of the two time axes. That shape is what keeps the screen bitemporal - a caller cannot ask for
"the latest" without saying when - and it is the same shape the screening API (M8) will need.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from tideline.detect.base import Finding
from tideline.entity.graph import EntityGraph, Exposure
from tideline.entity.identity_scd import IdentityHistory
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import SanctionsAssertion
from tideline.scoring.composite import CompositeScorer, RiskScore
from tideline.scoring.features import VesselObservation, build_features
from tideline.workbench.models import Case
from tideline.workbench.vessel import Vessel360, build_vessel_360


@dataclass(frozen=True, slots=True)
class VesselMaterial:
    """Everything known about one hull, before it is arranged into a view."""

    vessel_key: str
    facts: Mapping[str, Any] = field(default_factory=dict)
    identity: IdentityHistory | None = None
    findings: tuple[Finding, ...] = ()
    designations: tuple[SanctionsAssertion, ...] = ()
    exposure: Exposure | None = None
    psc: PscProfile | None = None
    score: RiskScore | None = None


@dataclass(frozen=True, slots=True)
class FleetEntry:
    """One hull in the fleet summary: enough for a map marker and an alert count."""

    vessel_key: str
    lat: float | None = None
    lon: float | None = None
    name: str = ""
    mmsi: int | None = None
    imo: int | None = None
    flag: str = ""
    open_findings: int = 0
    max_severity: str = ""
    score: float | None = None


class Vessel360Source(Protocol):
    """Fetches the material for one hull at one moment."""

    def material(self, vessel_key: str, *, as_of_ms: int, known_at_ms: int) -> VesselMaterial:
        """Return what was known about *vessel_key* as at *as_of_ms*, known at *known_at_ms*."""
        ...


class MemorySource:
    """A source over material held in memory.

    Scores are computed on demand through the real composite policy rather than stored, so a
    screen never shows a score that a caller passed in and nobody can reproduce.
    """

    __slots__ = ("_designations", "_facts", "_findings", "_graph", "_identities", "_psc", "_scorer")

    def __init__(
        self,
        *,
        graph: EntityGraph | None = None,
        scorer: CompositeScorer | None = None,
    ) -> None:
        """Start empty."""
        self._findings: dict[str, list[Finding]] = {}
        self._designations: dict[str, list[SanctionsAssertion]] = {}
        self._facts: dict[str, dict[str, Any]] = {}
        self._identities: dict[str, IdentityHistory] = {}
        self._psc: dict[str, PscProfile] = {}
        self._graph = graph
        self._scorer = CompositeScorer() if scorer is None else scorer

    def add_findings(self, findings: Iterable[Finding]) -> None:
        """Record detections, keyed by hull."""
        for finding in findings:
            self._findings.setdefault(finding.vessel_key, []).append(finding)

    def add_designations(self, vessel_key: str, items: Iterable[SanctionsAssertion]) -> None:
        """Record designations that name a hull."""
        self._designations.setdefault(vessel_key, []).extend(items)

    def set_facts(self, vessel_key: str, facts: Mapping[str, Any]) -> None:
        """Record a hull's identity facts as currently believed."""
        self._facts[vessel_key] = dict(facts)

    def set_identity(self, history: IdentityHistory) -> None:
        """Record a hull's identity history."""
        self._identities[history.vessel_key] = history

    def set_psc(self, profile: PscProfile) -> None:
        """Record a hull's inspection profile."""
        self._psc[profile.vessel_key] = profile

    def vessels(self) -> tuple[str, ...]:
        """Every hull this source knows anything about, sorted."""
        return tuple(
            sorted(
                set(self._findings)
                | set(self._designations)
                | set(self._facts)
                | set(self._psc)
                | set(self._identities)
            )
        )

    def fleet_summary(self, *, as_of_ms: int, known_at_ms: int) -> tuple[FleetEntry, ...]:
        """Return one entry per hull for the control tower map."""
        entries: list[FleetEntry] = []
        for key in self.vessels():
            facts = self._facts.get(key, {})
            findings = [
                f for f in self._findings.get(key, ()) if f.window_start_ms <= as_of_ms
            ]
            max_sev = max((f.severity for f in findings), default=None)
            entries.append(
                FleetEntry(
                    vessel_key=key,
                    lat=facts.get("lat"),
                    lon=facts.get("lon"),
                    name=str(facts.get("name", "")),
                    mmsi=facts.get("mmsi"),
                    imo=facts.get("imo"),
                    flag=str(facts.get("flag", "")),
                    open_findings=len(findings),
                    max_severity="" if max_sev is None else max_sev.name,
                    score=None,  # computed only on the per-hull screen
                )
            )
        return tuple(entries)

    def material(self, vessel_key: str, *, as_of_ms: int, known_at_ms: int) -> VesselMaterial:
        """Return the material for one hull, filtered to the two moments asked about."""
        findings = tuple(
            item for item in self._findings.get(vessel_key, ()) if item.window_start_ms <= as_of_ms
        )
        designations = tuple(
            item
            for item in self._designations.get(vessel_key, ())
            if item.system_from_ms <= known_at_ms
        )
        psc = self._psc.get(vessel_key)
        vector = build_features(
            VesselObservation(
                vessel_key=vessel_key,
                as_of_ms=as_of_ms,
                known_at_ms=known_at_ms,
                findings=findings,
                designations=tuple(item for item in designations if item.is_in_force_at(as_of_ms)),
                psc=psc,
            )
        )
        return VesselMaterial(
            vessel_key=vessel_key,
            facts=self._facts.get(vessel_key, {}),
            identity=self._identities.get(vessel_key),
            findings=findings,
            designations=designations,
            exposure=None if self._graph is None else self._graph.exposure(vessel_key),
            psc=psc,
            score=self._scorer.score(vector),
        )


def view_for(
    source: Vessel360Source,
    *,
    vessel_key: str,
    as_of_ms: int,
    known_at_ms: int | None = None,
    cases: Sequence[Case] = (),
    lookback_days: int | None = None,
) -> Vessel360:
    """Fetch and assemble the hull screen.

    The one function the API calls, so the order of operations - fetch, then arrange, never
    compute a new fact in between - is the same everywhere.
    """
    known = as_of_ms if known_at_ms is None else known_at_ms
    found = source.material(vessel_key, as_of_ms=as_of_ms, known_at_ms=known)
    extra: dict[str, Any] = {} if lookback_days is None else {"lookback_days": lookback_days}
    return build_vessel_360(
        vessel_key=vessel_key,
        as_of_ms=as_of_ms,
        known_at_ms=known,
        identity=found.identity,
        facts=found.facts,
        findings=found.findings,
        designations=found.designations,
        exposure=found.exposure,
        score=found.score,
        psc=found.psc,
        cases=cases,
        **extra,
    )
