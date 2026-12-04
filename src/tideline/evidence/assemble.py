"""Gathering the evidence a pack is built from (feature M9).

Kept apart from :mod:`tideline.evidence.pack` on purpose. Building a pack is about manifests,
signatures and licences; *assembling* one is about asking the product what it knows, in the right
order, at the stated moment. Mixing the two would mean the API, the chaos runner and the demo
seeder each gathering evidence their own way, and a pack that differed by who asked for it.

The order matters and is the same everywhere: **fetch what was known, then arrange it - never
compute a new fact in between**. A score that appeared while a pack was being assembled would be
a number that exists in the pack and nowhere else, which is exactly what a reproducible artefact
cannot contain.
"""

from __future__ import annotations

from collections.abc import Sequence

from tideline.evidence.manifest import Provenance
from tideline.evidence.pack import EvidenceContent, PackError, SubjectKind, VoyageWindow
from tideline.screening.models import SCREENING_POLICY, Subject
from tideline.screening.screen import Screener
from tideline.workbench.cases import CaseService
from tideline.workbench.models import Actor
from tideline.workbench.source import Vessel360Source

#: The scoring policy the composite publishes under. Carried in provenance so a reader can ask
#: what that version weighted.
SCORING_POLICY = "composite/1"


def provenance_for(
    *,
    rule_version: str = "detect/1",
    list_snapshots: dict[str, str] | None = None,
    synthetic: Sequence[str] = (),
    software_version: str = "",
) -> Provenance:
    """Return the provenance block for a pack built from this deployment."""
    return Provenance(
        rule_version=rule_version,
        scoring_policy=SCORING_POLICY,
        screening_policy=SCREENING_POLICY,
        list_snapshots=dict(list_snapshots or {}),
        synthetic_components=tuple(synthetic),
        software_version=software_version,
    )


def content_for_vessel(
    source: Vessel360Source,
    *,
    vessel_key: str,
    tenant_id: str,
    as_of_ms: int,
    known_at_ms: int | None = None,
    screener: Screener | None = None,
    derived_from: Sequence[str] = (),
    software_version: str = "",
) -> EvidenceContent:
    """Assemble a pack's content for one hull.

    The screening answer is produced here rather than read from a cache, because a pack states
    what was true at a moment and a cached answer states what was true when it was cached. It
    carries its own policy version and both time axes, so the pack remains reproducible.
    """
    known = as_of_ms if known_at_ms is None else known_at_ms
    material = source.material(vessel_key, as_of_ms=as_of_ms, known_at_ms=known)
    screenings = []
    if screener is not None:
        imo = material.facts.get("imo")
        name = material.facts.get("name")
        if imo is not None or name:
            screenings.append(
                screener.screen(
                    Subject(
                        imo=None if imo is None else int(imo),
                        name=None if not name else str(name),
                        client_ref=vessel_key,
                    ),
                    as_of_ms=as_of_ms,
                    known_at_ms=known,
                )
            )
    # The source returns every designation believed by then, ended ones included. The report says
    # "in force at the valid time stated", so only those go in.
    designations = tuple(
        item
        for item in material.designations
        if item.is_in_force_at(as_of_ms) and item.system_from_ms <= known < item.system_to_ms
    )
    snapshots = {
        str(item.list_id): item.snapshot_hash for item in designations if item.snapshot_hash
    }
    return EvidenceContent(
        subject_kind=SubjectKind.VESSEL,
        subject_key=vessel_key,
        tenant_id=tenant_id,
        as_of_ms=as_of_ms,
        known_at_ms=known,
        findings=material.findings,
        score=material.score,
        screenings=tuple(screenings),
        designations=designations,
        derived_from=tuple(derived_from),
        provenance=provenance_for(list_snapshots=snapshots, software_version=software_version),
    )


def content_for_voyage(
    source: Vessel360Source,
    *,
    window: VoyageWindow,
    tenant_id: str,
    known_at_ms: int,
    screener: Screener | None = None,
    derived_from: Sequence[str] = (),
    software_version: str = "",
) -> EvidenceContent:
    """Assemble a pack's content for one hull over one stretch of time.

    A finding belongs to the voyage when its window overlaps it, and a designation when it was in
    force at any moment inside it - one that ended half way through still applied to the first
    half. The hull is screened as at the end of the window. No composite score is carried: a score
    is computed over its own lookback as at one instant, and printing it under a voyage would
    present it as a judgement of the voyage.

    Raises:
        PackError: if nothing at all was recorded for the hull in the window.
    """
    material = source.material(window.vessel_key, as_of_ms=window.end_ms, known_at_ms=known_at_ms)
    findings = tuple(
        item
        for item in material.findings
        if item.window_start_ms <= window.end_ms
        and (item.window_end_ms is None or item.window_end_ms >= window.start_ms)
    )
    designations = tuple(
        item
        for item in material.designations
        if item.valid_from_ms <= window.end_ms
        and item.valid_to_ms > window.start_ms
        and item.system_from_ms <= known_at_ms < item.system_to_ms
    )
    if not findings and not designations:
        raise PackError(
            "nothing was recorded for this hull inside the voyage window",
            vessel_key=window.vessel_key,
            start_ms=window.start_ms,
            end_ms=window.end_ms,
        )
    hull = content_for_vessel(
        source,
        vessel_key=window.vessel_key,
        tenant_id=tenant_id,
        as_of_ms=window.end_ms,
        known_at_ms=known_at_ms,
        screener=screener,
        derived_from=derived_from,
        software_version=software_version,
    )
    return EvidenceContent(
        subject_kind=SubjectKind.VOYAGE,
        subject_key=window.key,
        tenant_id=tenant_id,
        as_of_ms=window.end_ms,
        known_at_ms=known_at_ms,
        findings=findings,
        screenings=hull.screenings,
        designations=designations,
        derived_from=tuple(derived_from),
        window=window,
        caveats=(
            "A voyage here is a stretch of time stated by whoever asked for this pack. Ports, "
            "legs and cargo have not been reconstructed or verified.",
        ),
        provenance=provenance_for(
            list_snapshots={
                str(item.list_id): item.snapshot_hash for item in designations if item.snapshot_hash
            },
            software_version=software_version,
        ),
    )


def content_for_case(
    service: CaseService,
    source: Vessel360Source,
    *,
    actor: Actor,
    case_id: str,
    as_of_ms: int,
    known_at_ms: int | None = None,
    screener: Screener | None = None,
    derived_from: Sequence[str] = (),
    software_version: str = "",
) -> EvidenceContent:
    """Assemble a pack's content for one case, hull evidence included.

    Reading the case is itself an audited event, so a pack built from a case leaves a trace in the
    trail it packs - which is correct: "who exported this case, and when" is a question an audit
    asks.

    Raises:
        CaseNotFound: if the case is not this actor's tenant's. Packing another tenant's case
            would be the worst possible disclosure, so it goes through the same guard as reading
            one.
    """
    known = as_of_ms if known_at_ms is None else known_at_ms
    view = service.view(actor, case_id)
    hull = content_for_vessel(
        source,
        vessel_key=view.case.vessel_key,
        tenant_id=view.case.tenant_id,
        as_of_ms=as_of_ms,
        known_at_ms=known,
        screener=screener,
        derived_from=derived_from,
        software_version=software_version,
    )
    return EvidenceContent(
        subject_kind=SubjectKind.CASE,
        subject_key=case_id,
        tenant_id=view.case.tenant_id,
        as_of_ms=as_of_ms,
        known_at_ms=known,
        findings=hull.findings,
        score=hull.score,
        screenings=hull.screenings,
        designations=hull.designations,
        case=view,
        derived_from=tuple(derived_from),
        provenance=hull.provenance,
    )
