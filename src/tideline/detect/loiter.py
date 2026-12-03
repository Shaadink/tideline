"""Loitering: slow, in one place, for a long time, where that is not normal (feature M3).

Loitering is how a vessel waits - for a buyer, for darkness, for a counterpart to arrive - and it
is the behaviour that most often precedes a ship-to-ship transfer. It is also completely normal at
an anchorage, outside a congested port, and in a fishing ground, which is why the rule carries
three conditions rather than one: slow enough, long enough, *and* confined to a small radius.

The radius test is what separates loitering from drifting. A hull carried 40 km by a current while
reporting under two knots is adrift, not waiting, and calling that loitering would fill an
investigator's queue with weather.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.geo import Point, haversine_km
from tideline.streaming.vessel_processor import TrackPoint


def centroid(points: Sequence[TrackPoint]) -> Point:
    """Return the mean position of a run of points.

    A plain mean of latitude and longitude. Over the radius this detector cares about - tens of
    kilometres - the error against a proper spherical centroid is metres, and the alternative
    would make the rule harder to explain than it is worth.
    """
    if not points:
        raise ValueError("centroid of no points")
    return Point(
        sum(point.lat for point in points) / len(points),
        sum(point.lon for point in points) / len(points),
    )


def spread_km(points: Sequence[TrackPoint]) -> float:
    """Return the distance from the centroid to the furthest point."""
    middle = centroid(points)
    return max(haversine_km(middle, point.point) for point in points)


class LoiterDetector:
    """Finds stretches where a hull stayed slow and stayed put."""

    code = DetectionCode.LOITERING

    def __init__(self, *, rules: RuleSet | None = None) -> None:
        """Create the detector with a rule set."""
        self._rules = default_rules() if rules is None else rules

    def detect(
        self,
        track: Sequence[TrackPoint],
        *,
        rules: RuleSet | None = None,
        vessel_key: str = "",
        mmsi: int | None = None,
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return every loitering episode in this track."""
        ruleset = self._rules if rules is None else rules
        ordered = sorted(track, key=lambda point: point.event_ts_ms)
        findings: list[Finding] = []
        run: list[TrackPoint] = []

        for point in ordered:
            if self._eligible(point, ruleset):
                run.append(point)
                continue
            finding = self._episode(run, ruleset, vessel_key, mmsi)
            if finding is not None:
                findings.append(finding)
            run = []
        finding = self._episode(run, ruleset, vessel_key, mmsi)
        if finding is not None:
            findings.append(finding)
        return tuple(findings)

    def _eligible(self, point: TrackPoint, rules: RuleSet) -> bool:
        """True when a position could be part of a loitering episode."""
        if point.sog is None or point.sog > rules.loiter.max_speed_knots:
            return False
        if rules.loiter.exclude_in_anchorage and point.in_anchorage:
            return False
        return not (rules.loiter.exclude_in_port and point.port_locode is not None)

    def _episode(
        self,
        run: Sequence[TrackPoint],
        rules: RuleSet,
        vessel_key: str,
        mmsi: int | None,
    ) -> Finding | None:
        """Return the finding for one run of slow positions, or None."""
        if len(run) < 2:
            return None
        duration_ms = run[-1].event_ts_ms - run[0].event_ts_ms
        if duration_ms < rules.loiter.min_duration_ms:
            return None
        radius_km = spread_km(run)
        if radius_km > rules.loiter.max_radius_km:
            return None
        middle = centroid(run)
        hours = duration_ms / MS_PER_HOUR
        severity = (
            Severity.HIGH if hours >= rules.loiter.severity.high_duration_hours else Severity.MEDIUM
        )
        return Finding(
            code=DetectionCode.LOITERING,
            vessel_key=vessel_key,
            window_start_ms=run[0].event_ts_ms,
            window_end_ms=run[-1].event_ts_ms,
            rule_version=rules.rule_version,
            severity=severity,
            mmsi=mmsi,
            factors=(
                Factor(
                    name="duration",
                    observed=round(hours, 2),
                    threshold=rules.loiter.min_duration_hours,
                    unit=" h",
                ),
                Factor(
                    name="max_speed",
                    observed=round(max(point.sog or 0.0 for point in run), 2),
                    threshold=rules.loiter.max_speed_knots,
                    unit=" kn",
                ),
                Factor(
                    name="radius",
                    observed=round(radius_km, 2),
                    threshold=rules.loiter.max_radius_km,
                    unit=" km",
                    detail="distance from the centre of the episode to its furthest position; "
                    "a wider spread is drifting, not waiting",
                ),
                Factor(name="positions", observed=len(run)),
            ),
            evidence_event_ids=tuple(point.event_id for point in run),
            context={
                "centre": [round(middle.lat, 5), round(middle.lon, 5)],
                "radius_km": radius_km,
                "duration_ms": duration_ms,
                "zone_ids": list(run[-1].zone_ids),
            },
        )
