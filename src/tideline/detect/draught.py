"""Draught shift: cargo that moved somewhere that is not a terminal (feature M3).

A laden tanker sits deeper than a ballasted one. A reported draught that changes by a metre and a
half, offshore, with no port call in between, says cargo was transferred at sea - and read
together with a rendezvous or a dark period, it is one of the strongest signals in the set.

Two cautions are built in. AIS draught is typed in by the crew, so it is routinely stale, wrong,
or in the wrong units; a change larger than any real hull could undergo is reported as a
data-quality finding rather than as a transfer. And a change recorded near a port is ordinary
cargo work, so the port distance is checked before anything is raised.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import Any

from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.ports import PortRegistry, port_registry
from tideline.streaming.vessel_processor import TrackPoint


class DraughtDetector:
    """Finds draught changes that happened away from a port."""

    code = DetectionCode.DRAUGHT_SHIFT

    def __init__(
        self,
        *,
        rules: RuleSet | None = None,
        ports: PortRegistry | None = None,
    ) -> None:
        """Create the detector with a rule set and a port registry."""
        self._rules = default_rules() if rules is None else rules
        self._ports = port_registry() if ports is None else ports

    def detect(
        self,
        track: Sequence[TrackPoint],
        *,
        rules: RuleSet | None = None,
        vessel_key: str = "",
        mmsi: int | None = None,
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return every offshore draught change in this track."""
        ruleset = self._rules if rules is None else rules
        reported = [
            point
            for point in sorted(track, key=lambda item: item.event_ts_ms)
            if point.draught is not None
        ]
        findings: list[Finding] = []
        for first, second in pairwise(reported):
            finding = self._change(first, second, ruleset, vessel_key, mmsi)
            if finding is not None:
                findings.append(finding)
        return tuple(findings)

    def _change(
        self,
        first: TrackPoint,
        second: TrackPoint,
        rules: RuleSet,
        vessel_key: str,
        mmsi: int | None,
    ) -> Finding | None:
        """Return the finding for one consecutive pair of draught reports, or None."""
        assert first.draught is not None and second.draught is not None  # filtered by caller
        change = second.draught - first.draught
        magnitude = abs(change)
        if magnitude < rules.draught.min_change_m:
            return None
        interval_ms = second.event_ts_ms - first.event_ts_ms
        if interval_ms < rules.draught.min_interval_ms:
            return None

        nearest = self._ports.nearest(second.point, limit=1)
        distance_km = nearest[0].distance_km if nearest else float("inf")
        port_name = nearest[0].port.locode if nearest else None

        if magnitude > rules.draught.implausible_change_m:
            return Finding(
                code=DetectionCode.DATA_QUALITY,
                vessel_key=vessel_key,
                window_start_ms=first.event_ts_ms,
                window_end_ms=second.event_ts_ms,
                rule_version=rules.rule_version,
                severity=Severity.INFO,
                mmsi=mmsi,
                factors=(
                    Factor(
                        name="draught_change",
                        observed=round(change, 2),
                        threshold=rules.draught.implausible_change_m,
                        unit=" m",
                        detail="larger than any real change; AIS draught is entered by hand and "
                        "this is a keying error, not a transfer",
                    ),
                    Factor(name="from", observed=first.draught, unit=" m"),
                    Factor(name="to", observed=second.draught, unit=" m"),
                ),
                evidence_event_ids=(first.event_id, second.event_id),
                context={"from_m": first.draught, "to_m": second.draught},
            )

        if distance_km <= rules.draught.port_distance_km:
            return None

        severity = (
            Severity.HIGH if magnitude >= rules.draught.severity.high_change_m else Severity.MEDIUM
        )
        return Finding(
            code=DetectionCode.DRAUGHT_SHIFT,
            vessel_key=vessel_key,
            window_start_ms=first.event_ts_ms,
            window_end_ms=second.event_ts_ms,
            rule_version=rules.rule_version,
            severity=severity,
            mmsi=mmsi,
            factors=(
                Factor(
                    name="draught_change",
                    observed=round(change, 2),
                    threshold=rules.draught.min_change_m,
                    unit=" m",
                    detail="positive is loading, negative is discharging",
                ),
                Factor(
                    name="distance_to_port",
                    observed=round(distance_km, 1),
                    threshold=rules.draught.port_distance_km,
                    unit=" km",
                    detail=f"nearest: {port_name}" if port_name else "no port in the dataset",
                ),
                Factor(
                    name="interval",
                    observed=round(interval_ms / MS_PER_HOUR, 2),
                    threshold=rules.draught.min_interval_hours,
                    unit=" h",
                ),
            ),
            evidence_event_ids=(first.event_id, second.event_id),
            context={
                "from_m": first.draught,
                "to_m": second.draught,
                "direction": "loaded" if change > 0 else "discharged",
                "nearest_port": port_name,
                "distance_to_port_km": distance_km,
                "position": [second.lat, second.lon],
            },
        )
