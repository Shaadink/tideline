"""Going dark: a hull that stops reporting for longer than its surroundings allow (feature M3).

The streaming processor owns the *live* silence lifecycle, because only it knows what the
watermark has reached: it opens a provisional finding at the threshold, confirms it one allowed
lateness later, and retracts or closes it when the hull comes back. This module is the same rule
expressed over a finished track, and it is used in three places the processor cannot serve: a
historical replay, an evidence pack that has to re-derive a finding from the facts, and the
detector tests that pin the rule itself.

The two must agree. `tests/unit/test_detect_dark_gap.py` checks that they do, over the same
tracks the processor tests use, because a batch answer that differs from the streaming answer
would make the whole platform's "one truth" claim false.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Final

from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.zones_h3 import ZoneRegistry, zone_registry
from tideline.streaming.vessel_processor import TrackPoint

#: Navigational status codes that mean the hull is not under way (AIS 1371 table).
MOORED_STATUSES: Final[frozenset[int]] = frozenset({1, 5})


def threshold_ms_for(
    point: TrackPoint,
    *,
    rules: RuleSet | None = None,
    zones: ZoneRegistry | None = None,
) -> int:
    """Return the dark-gap threshold that applies where this position is.

    A hull in a risk corridor is held to the corridor's threshold even when it reports itself
    moored: a tanker sitting still in a monitored strait with its transmitter off is precisely
    the case the corridor threshold exists for.
    """
    ruleset = default_rules() if rules is None else rules
    registry = zone_registry() if zones is None else zones
    covering = registry.at(point.point)
    strictest = covering[0] if covering else None

    if strictest is not None and strictest.kind.is_elevated_risk:
        # A corridor or a chokepoint: the stricter of what the zone declares and what the rules
        # allow, and being moored is no excuse. A tanker sitting still in a monitored strait with
        # its transmitter off is exactly the case this threshold exists for.
        return int(
            min(strictest.dark_gap_hours, ruleset.dark_gap.risk_corridor_hours) * MS_PER_HOUR
        )
    if point.moored or point.in_anchorage:
        return ruleset.dark_gap.threshold_ms(moored=True)
    if strictest is not None:
        return int(min(strictest.dark_gap_hours, ruleset.dark_gap.open_sea_hours) * MS_PER_HOUR)
    return ruleset.dark_gap.threshold_ms()


def _severity(gap_ms: int, threshold_ms: int, rules: RuleSet) -> Severity:
    """Grade a gap by how far past its threshold it ran."""
    multiple = gap_ms / threshold_ms
    if multiple >= rules.dark_gap.severity.high_multiple:
        return Severity.HIGH
    if multiple >= rules.dark_gap.severity.medium_multiple:
        return Severity.MEDIUM
    return Severity.LOW


@dataclass(frozen=True, slots=True)
class OutageWindow:
    """A period in which the feed itself was down.

    A gap that begins inside one of these is the provider's silence, not the vessel's. Without
    this, the first thing a feed outage produces is a dark-fleet alert for every hull it covered,
    which is the fastest way to teach an investigator to ignore the product.
    """

    source: str
    from_ts_ms: int
    to_ts_ms: int

    def covers(self, timestamp_ms: int, *, grace_ms: int = 0) -> bool:
        """True when a gap starting at *timestamp_ms* should be attributed to the provider."""
        return self.from_ts_ms - grace_ms <= timestamp_ms <= self.to_ts_ms + grace_ms


class DarkGapDetector:
    """Finds silences long enough to matter, over a finished track."""

    code = DetectionCode.DARK_GAP

    def __init__(
        self,
        *,
        rules: RuleSet | None = None,
        zones: ZoneRegistry | None = None,
    ) -> None:
        """Create the detector with a rule set and a zone registry."""
        self._rules = default_rules() if rules is None else rules
        self._zones = zone_registry() if zones is None else zones

    @property
    def rules(self) -> RuleSet:
        """The rule set in force."""
        return self._rules

    def detect(
        self,
        track: Sequence[TrackPoint],
        *,
        rules: RuleSet | None = None,
        vessel_key: str = "",
        mmsi: int | None = None,
        outages: Sequence[OutageWindow] = (),
        until_ms: int | None = None,
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return every reportable silence in this track.

        Args:
            track: the hull's positions, in event-time order.
            rules: override the rule set for this call.
            vessel_key: the hull the track belongs to.
            mmsi: the hull's MMSI, carried on the finding.
            outages: provider outages, so their silence is not blamed on the vessel.
            until_ms: evaluate the trailing gap as if the clock had reached here. A track whose
                last position is old is still dark *now*; without this the final silence would
                never be reported, which is the one that matters most.

        Returns:
            One finding per gap, in event-time order. A trailing gap is open-ended.
        """
        ruleset = self._rules if rules is None else rules
        ordered = sorted(track, key=lambda point: point.event_ts_ms)
        findings: list[Finding] = []
        for previous, following in pairwise(ordered):
            finding = self._gap(
                previous,
                following.event_ts_ms,
                ruleset=ruleset,
                vessel_key=vessel_key,
                mmsi=mmsi,
                outages=outages,
                resumed_event_id=following.event_id,
            )
            if finding is not None:
                findings.append(finding)
        if until_ms is not None and ordered:
            trailing = self._gap(
                ordered[-1],
                until_ms,
                ruleset=ruleset,
                vessel_key=vessel_key,
                mmsi=mmsi,
                outages=outages,
                resumed_event_id=None,
            )
            if trailing is not None:
                findings.append(trailing)
        return tuple(findings)

    def _gap(
        self,
        previous: TrackPoint,
        next_ts_ms: int,
        *,
        ruleset: RuleSet,
        vessel_key: str,
        mmsi: int | None,
        outages: Sequence[OutageWindow],
        resumed_event_id: str | None,
    ) -> Finding | None:
        """Return the finding for one gap, or None when the silence is unremarkable."""
        gap_ms = next_ts_ms - previous.event_ts_ms
        if gap_ms < ruleset.dark_gap.min_reportable_ms:
            return None
        threshold_ms = threshold_ms_for(previous, rules=ruleset, zones=self._zones)
        if gap_ms < threshold_ms:
            return None
        grace = ruleset.dark_gap.provider_outage_grace_ms
        for outage in outages:
            if outage.covers(previous.event_ts_ms, grace_ms=grace):
                return None
        factors = [
            Factor(
                name="gap",
                observed=round(gap_ms / MS_PER_HOUR, 3),
                threshold=round(threshold_ms / MS_PER_HOUR, 3),
                unit="h",
                detail="time between the last position and the next one",
            ),
            Factor(
                name="zone",
                observed=previous.zone_ids[0] if previous.zone_ids else "open_sea",
                detail="the zone whose threshold applied, at the last known position",
            ),
        ]
        if previous.moored or previous.in_anchorage:
            factors.append(
                Factor(
                    name="moored",
                    observed=True,
                    detail="the hull reported itself stationary before going quiet",
                )
            )
        return Finding(
            code=DetectionCode.DARK_GAP,
            vessel_key=vessel_key,
            window_start_ms=previous.event_ts_ms,
            window_end_ms=None if resumed_event_id is None else next_ts_ms,
            rule_version=ruleset.rule_version,
            severity=_severity(gap_ms, threshold_ms, ruleset),
            mmsi=mmsi,
            factors=tuple(factors),
            evidence_event_ids=tuple(
                item for item in (previous.event_id, resumed_event_id) if item is not None
            ),
            context={
                "gap_ms": gap_ms,
                "threshold_ms": threshold_ms,
                "last_position_ts_ms": previous.event_ts_ms,
                "last_lat": previous.lat,
                "last_lon": previous.lon,
                "open_ended": resumed_event_id is None,
            },
        )
