"""Port calls: arrival, stay and departure (feature M3).

A port call is not itself suspicious. It is the backbone everything else is read against: a
draught change is innocent next to a terminal and interesting a hundred miles from one, a dark
period that starts the hour a hull leaves a sanctioned terminal means something a mid-ocean gap
does not, and a voyage is only a voyage between two calls.

The rule is deliberately dull. The hull is inside a port's radius, it stayed longer than a passage
would take, and it left. Two refinements earn their place: a hull that leaves and returns within
the re-entry grace is one call, not two - shifting berth should not produce three alerts - and an
anchorage is recorded but does not open a call on its own, because waiting outside a port is not
calling at it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.ports import Port, PortRegistry, port_registry
from tideline.streaming.vessel_processor import TrackPoint


@dataclass(frozen=True, slots=True)
class PortVisit:
    """One continuous presence inside one port."""

    locode: str
    name: str
    country: str
    arrived_ts_ms: int
    #: The last position actually inside the port.
    last_seen_ts_ms: int
    #: The first position outside it, when the departure was observed at all.
    departed_ts_ms: int | None
    positions: int
    min_speed_knots: float | None
    event_ids: tuple[str, ...]
    #: How many times the hull left and came back inside the grace period: berth shifts.
    reentries: int = 0

    @property
    def dwell_ms(self) -> int | None:
        """How long the hull was *seen* alongside, or None while it is still there.

        Measured between the first and last positions inside the port. The hull left at some
        moment between its last report inside and its first outside; using the later of the two
        would add a reporting interval to every call in the dataset.
        """
        if self.departed_ts_ms is None:
            return None
        return self.last_seen_ts_ms - self.arrived_ts_ms

    @property
    def is_open(self) -> bool:
        """True when the hull had not left by the end of the evidence."""
        return self.departed_ts_ms is None


def visits(
    track: Sequence[TrackPoint],
    *,
    rules: RuleSet | None = None,
    ports: PortRegistry | None = None,
) -> tuple[PortVisit, ...]:
    """Return the port visits in a track, in event-time order.

    Exposed separately from the detector because a voyage needs the visits themselves, not the
    findings: the leg between two calls is what a voyage risk score is computed over.
    """
    ruleset = default_rules() if rules is None else rules
    registry = port_registry() if ports is None else ports
    ordered = sorted(track, key=lambda point: point.event_ts_ms)

    closed: list[_Builder] = []
    open_visit: _Builder | None = None

    for point in ordered:
        harbour = _harbour_for(point, registry)
        if harbour is None:
            if open_visit is not None:
                open_visit.departed_ts_ms = point.event_ts_ms
                closed.append(open_visit)
                open_visit = None
            continue
        if open_visit is not None:
            if open_visit.port.locode == harbour.locode:
                open_visit.points.append(point)
                continue
            open_visit.departed_ts_ms = point.event_ts_ms
            closed.append(open_visit)
            open_visit = None
        resumed = _resumable(closed, harbour, point, ruleset)
        if resumed is not None:
            # Shifting berth or a short trip to the anchorage and back: one call, not two.
            closed.remove(resumed)
            resumed.departed_ts_ms = None
            resumed.points.append(point)
            resumed.reentries += 1
            open_visit = resumed
            continue
        open_visit = _Builder(port=harbour, points=[point])
    if open_visit is not None:
        closed.append(open_visit)

    closed.sort(key=lambda builder: builder.points[0].event_ts_ms)
    return tuple(builder.build() for builder in closed)


@dataclass(slots=True)
class _Builder:
    """A visit under construction."""

    port: Port
    points: list[TrackPoint]
    departed_ts_ms: int | None = None
    reentries: int = 0

    def build(self) -> PortVisit:
        """Freeze the visit."""
        speeds = [point.sog for point in self.points if point.sog is not None]
        return PortVisit(
            locode=self.port.locode,
            name=self.port.name,
            country=self.port.country,
            arrived_ts_ms=self.points[0].event_ts_ms,
            last_seen_ts_ms=self.points[-1].event_ts_ms,
            departed_ts_ms=self.departed_ts_ms,
            positions=len(self.points),
            min_speed_knots=min(speeds) if speeds else None,
            event_ids=tuple(point.event_id for point in self.points),
            reentries=self.reentries,
        )


def _resumable(
    closed: Sequence[_Builder], harbour: Port, point: TrackPoint, rules: RuleSet
) -> _Builder | None:
    """Return a just-closed visit to the same port that this position continues, or None."""
    for builder in reversed(closed):
        if builder.port.locode != harbour.locode:
            continue
        if builder.departed_ts_ms is None:
            return None
        if point.event_ts_ms - builder.departed_ts_ms <= rules.port_call.reentry_grace_ms:
            return builder
        return None
    return None


def _harbour_for(point: TrackPoint, registry: PortRegistry) -> Port | None:
    """Return the port this position is inside, or None.

    The Silver row's own ``port_locode`` is trusted when it is set, because it was computed by the
    same registry at ingest and re-deriving it here would let the two disagree.
    """
    if point.port_locode is not None:
        return registry.get(point.port_locode)
    return registry.harbour_at(point.point)


class PortCallDetector:
    """Turns port visits into findings."""

    code = DetectionCode.PORT_CALL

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
        """Return a finding for every call long enough to count."""
        ruleset = self._rules if rules is None else rules
        findings: list[Finding] = []
        for visit in visits(track, rules=ruleset, ports=self._ports):
            dwell_ms = visit.dwell_ms
            if dwell_ms is not None and dwell_ms < ruleset.port_call.min_dwell_ms:
                continue
            factors = [
                Factor(name="port", observed=visit.locode, detail=f"{visit.name}, {visit.country}"),
                Factor(
                    name="dwell",
                    observed=None if dwell_ms is None else round(dwell_ms / MS_PER_HOUR, 2),
                    threshold=round(ruleset.port_call.min_dwell_minutes / 60, 2),
                    unit=" h",
                    detail="still alongside at the end of the evidence" if dwell_ms is None else "",
                ),
                Factor(name="positions", observed=visit.positions),
            ]
            if visit.min_speed_knots is not None:
                factors.append(
                    Factor(
                        name="min_speed",
                        observed=round(visit.min_speed_knots, 2),
                        threshold=ruleset.port_call.arrival_speed_knots,
                        unit=" kn",
                    )
                )
            findings.append(
                Finding(
                    code=DetectionCode.PORT_CALL,
                    vessel_key=vessel_key,
                    window_start_ms=visit.arrived_ts_ms,
                    window_end_ms=None if visit.departed_ts_ms is None else visit.last_seen_ts_ms,
                    scope=visit.locode,
                    rule_version=ruleset.rule_version,
                    severity=Severity.INFO,
                    mmsi=mmsi,
                    factors=tuple(factors),
                    evidence_event_ids=visit.event_ids,
                    context={
                        "locode": visit.locode,
                        "port_name": visit.name,
                        "country": visit.country,
                        "dwell_ms": dwell_ms,
                        "departure_observed_ts_ms": visit.departed_ts_ms,
                        "open_ended": visit.is_open,
                    },
                )
            )
        return tuple(findings)
