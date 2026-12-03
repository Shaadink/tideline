"""Identity cloning: one MMSI transmitting from two places (feature M3).

Spoofing asks whether one track is possible. Cloning asks whether two tracks can be the same
hull. A vessel under sanctions borrows the MMSI of a legitimate ship - usually a small one,
somewhere quiet - and both transmit at once. Each track on its own looks ordinary; only together
do they contradict each other.

The test is deliberately two-sided. Positions close in time that are far apart cannot be one
hull, and positions whose implied speed between them is absurd cannot be either. Both are needed:
two reports 400 km apart one hour apart imply a plausible-looking speed only if you ignore that
no vessel does 200 knots, and two reports 60 km apart in the same minute imply nothing at all
unless you measure the time between them.

What this detector does *not* do is decide which track is the impostor. That needs ownership,
history and sometimes a phone call, and asserting it from geometry alone would put a real
operator's ship on a sanctions list.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tideline.common.timeutil import MS_PER_SECOND
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.geo import haversine_km
from tideline.streaming.vessel_processor import TrackPoint


@dataclass(frozen=True, slots=True)
class Contradiction:
    """Two reports that cannot both describe the same hull."""

    first: TrackPoint
    second: TrackPoint
    separation_km: float
    interval_ms: int
    implied_knots: float | None

    @property
    def reason(self) -> str:
        """Which test the pair failed."""
        return "separation" if self.implied_knots is None else "implied_speed"


def contradictions(
    track: Sequence[TrackPoint], *, rules: RuleSet | None = None
) -> tuple[Contradiction, ...]:
    """Return every pair of near-simultaneous reports that contradict each other."""
    ruleset = default_rules() if rules is None else rules
    ordered = sorted(track, key=lambda point: point.event_ts_ms)
    window_ms = ruleset.clone.simultaneous_window_ms
    found: list[Contradiction] = []

    for index, first in enumerate(ordered):
        for second in ordered[index + 1 :]:
            interval_ms = second.event_ts_ms - first.event_ts_ms
            if interval_ms > window_ms:
                break
            separation_km = haversine_km(first.point, second.point)
            if separation_km > ruleset.clone.max_separation_km:
                found.append(
                    Contradiction(
                        first=first,
                        second=second,
                        separation_km=separation_km,
                        interval_ms=interval_ms,
                        implied_knots=None,
                    )
                )
                continue
            if interval_ms <= 0:
                continue
            knots = separation_km / 1.852 / (interval_ms / MS_PER_SECOND / 3600)
            if knots > ruleset.clone.impossible_speed_knots:
                found.append(
                    Contradiction(
                        first=first,
                        second=second,
                        separation_km=separation_km,
                        interval_ms=interval_ms,
                        implied_knots=knots,
                    )
                )
    return tuple(found)


class CloneDetector:
    """Finds MMSIs that are being transmitted from more than one place."""

    code = DetectionCode.IDENTITY_CLONE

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
        """Return one finding per episode of contradictory reporting.

        Consecutive contradictions are gathered into a single episode: a clone that transmits for
        a day produces one finding with a day-long window, not three hundred.
        """
        ruleset = self._rules if rules is None else rules
        pairs = contradictions(track, rules=ruleset)
        if not pairs:
            return ()

        episodes: list[list[Contradiction]] = [[pairs[0]]]
        for pair in pairs[1:]:
            previous = episodes[-1][-1]
            if pair.first.event_ts_ms - previous.second.event_ts_ms <= (
                ruleset.clone.simultaneous_window_ms
            ):
                episodes[-1].append(pair)
            else:
                episodes.append([pair])

        return tuple(self._finding(episode, ruleset, vessel_key, mmsi) for episode in episodes)

    def _finding(
        self,
        episode: Sequence[Contradiction],
        rules: RuleSet,
        vessel_key: str,
        mmsi: int | None,
    ) -> Finding:
        """Turn one episode of contradictions into a finding."""
        worst = max(episode, key=lambda pair: pair.separation_km)
        start_ms = min(pair.first.event_ts_ms for pair in episode)
        end_ms = max(pair.second.event_ts_ms for pair in episode)
        severity = (
            Severity.HIGH
            if worst.separation_km >= rules.clone.severity.high_separation_km
            else Severity.MEDIUM
        )
        factors = [
            Factor(
                name="separation",
                observed=round(worst.separation_km, 2),
                threshold=rules.clone.max_separation_km,
                unit=" km",
                detail="furthest apart two reports were while claiming the same MMSI",
            ),
            Factor(
                name="interval",
                observed=round(worst.interval_ms / MS_PER_SECOND, 1),
                threshold=rules.clone.simultaneous_window_minutes * 60,
                unit=" s",
                detail="time between those two reports",
            ),
            Factor(name="contradictory_pairs", observed=len(episode)),
        ]
        if worst.implied_knots is not None:
            factors.append(
                Factor(
                    name="implied_speed",
                    observed=round(worst.implied_knots, 1),
                    threshold=rules.clone.impossible_speed_knots,
                    unit=" kn",
                    detail="speed one hull would have needed to be in both places",
                )
            )
        return Finding(
            code=DetectionCode.IDENTITY_CLONE,
            vessel_key=vessel_key,
            window_start_ms=start_ms,
            window_end_ms=end_ms,
            rule_version=rules.rule_version,
            severity=severity,
            mmsi=mmsi,
            factors=tuple(factors),
            evidence_event_ids=tuple(
                dict.fromkeys(
                    event_id
                    for pair in episode
                    for event_id in (pair.first.event_id, pair.second.event_id)
                )
            ),
            context={
                "max_separation_km": worst.separation_km,
                "pairs": len(episode),
                "positions": [
                    [worst.first.lat, worst.first.lon],
                    [worst.second.lat, worst.second.lon],
                ],
                "reason": worst.reason,
            },
        )
