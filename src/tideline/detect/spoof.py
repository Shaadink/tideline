"""Spoofed or impossible positions (feature M3).

Two different claims live here, and keeping them apart matters.

A **spoof jump** says the vessel cannot have been in both of those places: the implied speed
between consecutive positions exceeds what the hull can do. That is behaviour, and it is the
classic signature of a manipulated transponder.

A **frozen position** says the feed is repeating itself: the same coordinates to five decimal
places while the clock moves on. That is a data-quality problem - a stuck receiver, a replayed
file, a broken relay - and reporting it as evasion would be a lie. It is raised under
``DATA_QUALITY`` so no risk score ever treats it as evidence against the vessel.

Both are deliberately conservative. A short interval makes any position error imply a huge speed,
so intervals under a minute are skipped rather than reported, and an unidentified hull gets the
looser of the two speed limits: asserting the strict one against missing data would manufacture
findings out of silence.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import Any

from tideline.common.timeutil import MS_PER_SECOND
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.geo import haversine_km, implied_speed_knots
from tideline.streaming.vessel_processor import TrackPoint


def implied_knots(first: TrackPoint, second: TrackPoint) -> float | None:
    """Return the speed implied by two positions, or None when the interval is zero."""
    delta_seconds = (second.event_ts_ms - first.event_ts_ms) / MS_PER_SECOND
    if delta_seconds <= 0:
        return None
    return implied_speed_knots(first.point, second.point, delta_seconds)


class SpoofDetector:
    """Finds position pairs the vessel cannot have travelled between."""

    code = DetectionCode.SPOOF_JUMP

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
        ship_type: int | None = None,
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return every impossible step, and every frozen stretch, in this track."""
        ruleset = self._rules if rules is None else rules
        ordered = sorted(track, key=lambda point: point.event_ts_ms)
        findings = list(self._jumps(ordered, ruleset, vessel_key, mmsi, ship_type))
        findings.extend(self._frozen(ordered, ruleset, vessel_key, mmsi))
        return tuple(findings)

    def _jumps(
        self,
        ordered: Sequence[TrackPoint],
        rules: RuleSet,
        vessel_key: str,
        mmsi: int | None,
        ship_type: int | None,
    ) -> list[Finding]:
        """Return the findings for steps whose implied speed is impossible."""
        limit = rules.spoof.max_knots(ship_type)
        findings: list[Finding] = []
        for first, second in pairwise(ordered):
            interval_ms = second.event_ts_ms - first.event_ts_ms
            if interval_ms < rules.spoof.min_interval_ms:
                continue
            speed = implied_knots(first, second)
            if speed is None:
                continue
            distance_km = haversine_km(first.point, second.point)
            over_speed = speed > limit
            over_step = distance_km > rules.spoof.max_step_km
            if not over_speed and not over_step:
                continue
            factors = [
                Factor(
                    name="implied_speed",
                    observed=round(speed, 2),
                    threshold=limit,
                    unit=" kn",
                    detail="speed needed to travel between two consecutive reported positions",
                ),
                Factor(
                    name="distance",
                    observed=round(distance_km, 2),
                    threshold=rules.spoof.max_step_km if over_step else None,
                    unit=" km",
                ),
                Factor(
                    name="interval",
                    observed=round(interval_ms / MS_PER_SECOND, 1),
                    threshold=rules.spoof.min_interval_seconds,
                    unit=" s",
                    detail="intervals shorter than the threshold are not judged at all",
                ),
            ]
            if ship_type is not None:
                factors.append(
                    Factor(
                        name="ship_type",
                        observed=ship_type,
                        detail="cargo and tanker hulls are held to the stricter speed limit",
                    )
                )
            severity = (
                Severity.HIGH
                if speed >= limit * rules.spoof.severity.high_multiple
                else Severity.MEDIUM
            )
            findings.append(
                Finding(
                    code=DetectionCode.SPOOF_JUMP,
                    vessel_key=vessel_key,
                    window_start_ms=first.event_ts_ms,
                    window_end_ms=second.event_ts_ms,
                    rule_version=rules.rule_version,
                    severity=severity,
                    mmsi=mmsi,
                    factors=tuple(factors),
                    evidence_event_ids=(first.event_id, second.event_id),
                    context={
                        "from": [first.lat, first.lon],
                        "to": [second.lat, second.lon],
                        "implied_speed_knots": speed,
                        "distance_km": distance_km,
                        "limit_knots": limit,
                    },
                )
            )
        return findings

    def _frozen(
        self,
        ordered: Sequence[TrackPoint],
        rules: RuleSet,
        vessel_key: str,
        mmsi: int | None,
    ) -> list[Finding]:
        """Return data-quality findings for stretches where the position never changes."""
        findings: list[Finding] = []
        run: list[TrackPoint] = []

        def flush() -> None:
            if len(run) < rules.spoof.frozen_position_repeats:
                return
            findings.append(
                Finding(
                    code=DetectionCode.DATA_QUALITY,
                    vessel_key=vessel_key,
                    window_start_ms=run[0].event_ts_ms,
                    window_end_ms=run[-1].event_ts_ms,
                    rule_version=rules.rule_version,
                    severity=Severity.INFO,
                    mmsi=mmsi,
                    factors=(
                        Factor(
                            name="frozen_position_reports",
                            observed=len(run),
                            threshold=rules.spoof.frozen_position_repeats,
                            detail="identical coordinates while the clock advanced; a stuck "
                            "receiver or a replayed feed, not vessel behaviour",
                        ),
                        Factor(name="position", observed=f"{run[0].lat},{run[0].lon}"),
                    ),
                    evidence_event_ids=tuple(point.event_id for point in run),
                    context={"reports": len(run), "lat": run[0].lat, "lon": run[0].lon},
                )
            )

        for point in ordered:
            if run and (point.lat, point.lon) == (run[-1].lat, run[-1].lon):
                run.append(point)
                continue
            flush()
            run = [point]
        flush()
        return findings
