"""Ship-to-ship rendezvous (feature M3).

Two hulls, alongside, slow, for long enough to move cargo. This is the behaviour the whole
dark-fleet story turns on: the transfer is where sanctioned oil becomes unsanctioned oil, and it
is the one event both parties have an interest in nobody noticing.

Finding it naively means comparing every vessel with every other, which is quadratic in a feed
of tens of thousands of hulls and impossible in a stream. The standard answer, and the one used
here, is a coarse spatial-temporal bucket as a *candidate filter*: an H3 cell at resolution 7
(roughly five kilometres across) and a fifteen-minute time bucket, widened by one ring of
neighbouring cells so a pair straddling a cell boundary is not missed. Only candidate pairs are
measured exactly. The filter can over-produce; it must never under-produce, which is why the
k-ring is there and why the tests check a pair sitting exactly on a boundary.

Both hulls get their own finding for the same meeting, each naming the other as the counterpart.
A compliance team screening one portfolio must not have its answer hidden inside a finding filed
against a vessel it does not watch.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tideline.common.timeutil import MS_PER_MINUTE, bucket_start_ms
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.geo import cell_of, haversine_km, haversine_m, neighbours
from tideline.reference.zones_h3 import ZoneRegistry, zone_registry
from tideline.streaming.vessel_processor import TrackPoint


@dataclass(frozen=True, slots=True)
class Contact:
    """One close, slow encounter between two hulls."""

    first_vessel_key: str
    second_vessel_key: str
    from_ts_ms: int
    to_ts_ms: int
    min_separation_m: float
    max_speed_knots: float
    samples: int
    first_event_ids: tuple[str, ...]
    second_event_ids: tuple[str, ...]

    @property
    def duration_ms(self) -> int:
        """How long the two hulls stayed together."""
        return self.to_ts_ms - self.from_ts_ms

    @property
    def pair(self) -> tuple[str, str]:
        """The two hulls, in a stable order."""
        return (self.first_vessel_key, self.second_vessel_key)


@dataclass(frozen=True, slots=True)
class _Sample:
    """One moment at which two hulls were measured together."""

    bucket_ms: int
    ts_ms: int
    separation_m: float
    speed_knots: float
    first_event_id: str
    second_event_id: str


def _eligible(point: TrackPoint, rules: RuleSet, *, zones: ZoneRegistry | None = None) -> bool:
    """True when a position could be part of a transfer.

    Alongside in a port is ordinary cargo work and is excluded. An anchorage is excluded too -
    vessels sit at anchorages for a dozen innocent reasons - *unless* the anchorage lies inside a
    zone kind the rules except, because several of the best-documented transfer corridors are
    modelled as anchorages and the exclusion would otherwise switch the rule off precisely where
    it matters most.
    """
    if point.sog is None or point.sog > rules.sts.max_speed_knots:
        return False
    if point.in_anchorage:
        # An anchorage carries a LOCODE of its own, so it must be judged by the anchorage rule
        # rather than falling through to the port rule, which would make the exception below
        # unreachable.
        if not rules.sts.exclude_in_anchorage:
            return True
        return _in_excepted_zone(point, rules, zones=zones)
    return not (rules.sts.exclude_in_port and point.port_locode is not None)


def _in_excepted_zone(
    point: TrackPoint, rules: RuleSet, *, zones: ZoneRegistry | None = None
) -> bool:
    """True when this position sits in a zone whose kind overrides the anchorage exclusion."""
    excepted = {kind.upper() for kind in rules.sts.anchorage_exception_zone_kinds}
    if not excepted:
        return False
    registry = zone_registry() if zones is None else zones
    zone_ids = point.zone_ids or registry.zone_ids_at(point.point)
    for zone_id in zone_ids:
        zone = registry.get(zone_id)
        if zone is not None and str(zone.kind).upper() in excepted:
            return True
    return False


def contacts(
    tracks: Mapping[str, Sequence[TrackPoint]],
    *,
    rules: RuleSet | None = None,
    zones: ZoneRegistry | None = None,
) -> tuple[Contact, ...]:
    """Return every close, slow contact between pairs of hulls.

    Args:
        tracks: each hull's positions, keyed by vessel key.
        rules: the rule set; the bundled one by default.
        zones: the zone registry used to apply the anchorage exception; the bundled one by
            default.

    Returns:
        One contact per pair per continuous encounter, in time order.
    """
    ruleset = default_rules() if rules is None else rules
    buckets: dict[tuple[int, str], list[tuple[str, TrackPoint]]] = {}

    for vessel_key, track in tracks.items():
        for point in track:
            if not _eligible(point, ruleset, zones=zones):
                continue
            cell = _cell(point, ruleset)
            bucket = bucket_start_ms(point.event_ts_ms, ruleset.sts.bucket_ms)
            buckets.setdefault((bucket, cell), []).append((vessel_key, point))

    samples: dict[tuple[str, str], list[_Sample]] = {}
    for (bucket, cell), members in buckets.items():
        neighbourhood: list[tuple[str, TrackPoint]] = []
        for ring_cell in neighbours(cell, 1):
            neighbourhood.extend(buckets.get((bucket, ring_cell), ()))
        for vessel_key, point in members:
            for other_key, other_point in neighbourhood:
                if other_key <= vessel_key:
                    continue
                separation_m = haversine_m(point.point, other_point.point)
                if separation_m > ruleset.sts.max_separation_m:
                    continue
                pair = (vessel_key, other_key)
                samples.setdefault(pair, []).append(
                    _Sample(
                        bucket_ms=bucket,
                        ts_ms=max(point.event_ts_ms, other_point.event_ts_ms),
                        separation_m=separation_m,
                        speed_knots=max(point.sog or 0.0, other_point.sog or 0.0),
                        first_event_id=point.event_id,
                        second_event_id=other_point.event_id,
                    )
                )

    found: list[Contact] = []
    for (first_key, second_key), pair_samples in samples.items():
        for run in _runs(sorted(pair_samples, key=lambda item: item.ts_ms), ruleset):
            found.append(
                Contact(
                    first_vessel_key=first_key,
                    second_vessel_key=second_key,
                    from_ts_ms=run[0].ts_ms,
                    to_ts_ms=run[-1].ts_ms,
                    min_separation_m=min(sample.separation_m for sample in run),
                    max_speed_knots=max(sample.speed_knots for sample in run),
                    samples=len(run),
                    first_event_ids=tuple(dict.fromkeys(sample.first_event_id for sample in run)),
                    second_event_ids=tuple(dict.fromkeys(sample.second_event_id for sample in run)),
                )
            )
    found.sort(key=lambda contact: (contact.from_ts_ms, contact.pair))
    return tuple(found)


def _cell(point: TrackPoint, rules: RuleSet) -> str:
    """Return the candidate cell for a position.

    The Silver row already carries a resolution-7 cell, which is the resolution the rule uses;
    anything else is derived here so a rule set that changes the resolution still works.
    """
    if rules.sts.h3_resolution == 7 and point.h3_sts:
        return point.h3_sts
    return cell_of(point.lat, point.lon, rules.sts.h3_resolution)


def _runs(samples: Sequence[_Sample], rules: RuleSet) -> list[list[_Sample]]:
    """Split a pair's samples into continuous encounters long enough to report."""
    runs: list[list[_Sample]] = []
    current: list[_Sample] = []
    for sample in samples:
        if current and sample.bucket_ms - current[-1].bucket_ms > rules.sts.bucket_ms:
            runs.append(current)
            current = []
        current.append(sample)
    if current:
        runs.append(current)
    # A contact measured in one bucket has no duration yet; the rule needs a span, and the span
    # is only known once the pair has been seen in more than one bucket.
    return [run for run in runs if run[-1].ts_ms - run[0].ts_ms >= rules.sts.min_duration_ms]


class StsDetector:
    """Turns contacts into findings, one per hull per meeting."""

    code = DetectionCode.STS_MEETING

    def __init__(self, *, rules: RuleSet | None = None, zones: ZoneRegistry | None = None) -> None:
        """Create the detector with a rule set and a zone registry."""
        self._rules = default_rules() if rules is None else rules
        self._zones = zone_registry() if zones is None else zones

    def detect(
        self,
        tracks: Mapping[str, Sequence[TrackPoint]],
        *,
        rules: RuleSet | None = None,
        mmsis: Mapping[str, int] | None = None,
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return two findings per meeting: one filed against each hull."""
        ruleset = self._rules if rules is None else rules
        known = dict(mmsis or {})
        findings: list[Finding] = []
        for contact in contacts(tracks, rules=ruleset, zones=self._zones):
            findings.append(self._finding(contact, ruleset, known, side=0))
            findings.append(self._finding(contact, ruleset, known, side=1))
        return tuple(findings)

    def _finding(
        self,
        contact: Contact,
        rules: RuleSet,
        mmsis: Mapping[str, int],
        *,
        side: int,
    ) -> Finding:
        """Build one hull's view of a meeting."""
        subject = contact.pair[side]
        counterpart = contact.pair[1 - side]
        event_ids = contact.first_event_ids if side == 0 else contact.second_event_ids
        minutes = contact.duration_ms / MS_PER_MINUTE
        severity = (
            Severity.HIGH
            if minutes >= rules.sts.severity.high_duration_minutes
            else Severity.MEDIUM
        )
        return Finding(
            code=DetectionCode.STS_MEETING,
            vessel_key=subject,
            window_start_ms=contact.from_ts_ms,
            window_end_ms=contact.to_ts_ms,
            rule_version=rules.rule_version,
            severity=severity,
            mmsi=mmsis.get(subject),
            counterpart_vessel_key=counterpart,
            scope=counterpart,
            factors=(
                Factor(
                    name="counterpart",
                    observed=counterpart,
                    detail="the other hull in the meeting",
                ),
                Factor(
                    name="min_separation",
                    observed=round(contact.min_separation_m, 1),
                    threshold=rules.sts.max_separation_m,
                    unit=" m",
                ),
                Factor(
                    name="duration",
                    observed=round(minutes, 1),
                    threshold=rules.sts.min_duration_minutes,
                    unit=" min",
                ),
                Factor(
                    name="max_speed",
                    observed=round(contact.max_speed_knots, 2),
                    threshold=rules.sts.max_speed_knots,
                    unit=" kn",
                    detail="the faster of the two hulls while alongside",
                ),
                Factor(name="samples", observed=contact.samples),
            ),
            evidence_event_ids=event_ids,
            context={
                "counterpart_vessel_key": counterpart,
                "min_separation_m": contact.min_separation_m,
                "duration_ms": contact.duration_ms,
                "h3_resolution": rules.sts.h3_resolution,
            },
        )


def separation_m(first: TrackPoint, second: TrackPoint) -> float:
    """Return the distance between two positions in metres."""
    return haversine_m(first.point, second.point)


def separation_km(first: TrackPoint, second: TrackPoint) -> float:
    """Return the distance between two positions in kilometres."""
    return haversine_km(first.point, second.point)
