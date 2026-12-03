"""Zone rules: being somewhere is itself the finding (feature M3).

Most detectors ask what a vessel did. This one asks where it was. Entry into an embargoed or
sanctioned area is a reportable event on its own, whatever the hull was doing, and for a bank
screening a voyage it is often the only question that matters.

Presence is reported per zone and per visit: a hull that crosses a corridor, leaves and comes
back produces two findings, because they are two voyages through it. Overlapping zones each
produce their own finding - the Singapore Strait sits inside the Malacca approaches, and a
compliance team that subscribes to one must not have its answer hidden inside the other.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.zones_h3 import Zone, ZoneRegistry, zone_registry
from tideline.streaming.vessel_processor import TrackPoint


@dataclass(frozen=True, slots=True)
class ZoneVisit:
    """One continuous presence in one zone."""

    zone_id: str
    name: str
    kind: str
    entered_ts_ms: int
    #: The last position actually inside the zone.
    last_seen_ts_ms: int
    #: The first position outside it, when the departure was observed at all.
    left_ts_ms: int | None
    positions: int
    event_ids: tuple[str, ...]

    @property
    def dwell_ms(self) -> int | None:
        """How long the hull was *seen* inside, or None while it is still there.

        Measured between the first and last positions inside the zone, not to the first position
        outside it: the hull left at some unknown moment in between, and claiming the later time
        would overstate presence by one reporting interval on every visit.
        """
        if self.left_ts_ms is None:
            return None
        return self.last_seen_ts_ms - self.entered_ts_ms


def zone_visits(
    track: Sequence[TrackPoint],
    *,
    zones: ZoneRegistry | None = None,
) -> tuple[ZoneVisit, ...]:
    """Return every continuous presence in every zone the track passes through."""
    registry = zone_registry() if zones is None else zones
    ordered = sorted(track, key=lambda point: point.event_ts_ms)

    open_runs: dict[str, list[TrackPoint]] = {}
    found: list[ZoneVisit] = []

    def close(zone_id: str, left_ts_ms: int | None) -> None:
        run = open_runs.pop(zone_id, None)
        if not run:
            return
        zone = registry.get(zone_id)
        found.append(
            ZoneVisit(
                zone_id=zone_id,
                name=zone.name if zone is not None else zone_id,
                kind=str(zone.kind) if zone is not None else "unknown",
                entered_ts_ms=run[0].event_ts_ms,
                last_seen_ts_ms=run[-1].event_ts_ms,
                left_ts_ms=left_ts_ms,
                positions=len(run),
                event_ids=tuple(point.event_id for point in run),
            )
        )

    for point in ordered:
        inside = set(_zone_ids(point, registry))
        for zone_id in sorted(set(open_runs) - inside):
            close(zone_id, point.event_ts_ms)
        for zone_id in sorted(inside):
            open_runs.setdefault(zone_id, []).append(point)
    for zone_id in sorted(open_runs):
        close(zone_id, None)

    found.sort(key=lambda visit: (visit.entered_ts_ms, visit.zone_id))
    return tuple(found)


def _zone_ids(point: TrackPoint, registry: ZoneRegistry) -> Iterable[str]:
    """Return the zones a position lies in.

    The Silver row's own ``zone_ids`` are trusted when present: they were computed by this same
    registry at ingest, and re-deriving them here would let the two drift apart.
    """
    if point.zone_ids:
        return point.zone_ids
    return registry.zone_ids_at(point.point)


class ZoneDetector:
    """Reports presence in zones that carry policy weight."""

    code = DetectionCode.ZONE_ENTRY

    def __init__(
        self,
        *,
        rules: RuleSet | None = None,
        zones: ZoneRegistry | None = None,
    ) -> None:
        """Create the detector with a rule set and a zone registry."""
        self._rules = default_rules() if rules is None else rules
        self._zones = zone_registry() if zones is None else zones

    def detect(
        self,
        track: Sequence[TrackPoint],
        *,
        rules: RuleSet | None = None,
        vessel_key: str = "",
        mmsi: int | None = None,
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return a finding for each reportable zone presence."""
        ruleset = self._rules if rules is None else rules
        findings: list[Finding] = []
        for visit in zone_visits(track, zones=self._zones):
            zone = self._zones.get(visit.zone_id)
            always = visit.kind in ruleset.zone.always_report_kinds
            dwell_ms = visit.dwell_ms
            if not always and dwell_ms is not None and dwell_ms < ruleset.zone.min_dwell_ms:
                continue
            findings.append(
                Finding(
                    code=DetectionCode.ZONE_ENTRY,
                    vessel_key=vessel_key,
                    window_start_ms=visit.entered_ts_ms,
                    window_end_ms=None if visit.left_ts_ms is None else visit.last_seen_ts_ms,
                    scope=visit.zone_id,
                    rule_version=ruleset.rule_version,
                    severity=self._severity(zone, always),
                    mmsi=mmsi,
                    factors=(
                        Factor(name="zone", observed=visit.zone_id, detail=visit.name),
                        Factor(
                            name="kind",
                            observed=visit.kind,
                            detail="entry into these kinds is always reported"
                            if always
                            else "reported once the dwell threshold is passed",
                        ),
                        Factor(
                            name="dwell",
                            observed=None if dwell_ms is None else round(dwell_ms / MS_PER_HOUR, 3),
                            threshold=round(ruleset.zone.min_dwell_minutes / 60, 3),
                            unit=" h",
                            detail="still inside at the end of the evidence"
                            if dwell_ms is None
                            else "",
                        ),
                    ),
                    evidence_event_ids=visit.event_ids,
                    context={
                        "zone_id": visit.zone_id,
                        "zone_name": visit.name,
                        "zone_kind": visit.kind,
                        "dark_gap_hours": None if zone is None else zone.dark_gap_hours,
                        "dwell_ms": dwell_ms,
                        "departure_observed_ts_ms": visit.left_ts_ms,
                        "open_ended": visit.left_ts_ms is None,
                    },
                )
            )
        return tuple(findings)

    def _severity(self, zone: Zone | None, always: bool) -> Severity:
        """Grade a zone presence.

        A zone that is reportable on entry is at least medium; a corridor strict enough to carry
        a two-hour dark-gap threshold is being watched for a reason, and presence in it is worth
        more than an informational note.
        """
        if always:
            return Severity.HIGH
        if zone is not None and zone.dark_gap_hours <= self._rules.dark_gap.risk_corridor_hours:
            return Severity.MEDIUM
        return Severity.INFO
