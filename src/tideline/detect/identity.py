"""Identity change: the same hull reporting itself as someone else (feature M3).

A ship's IMO number is assigned once and never changes. Everything else can: MMSI follows the
flag, names are changed at sale, call signs follow the name, and reflagging is a legitimate
commercial act. So a single change is routine and reporting it as suspicious would be wrong.

What is not routine is several at once, at sea, away from any port - the signature of a hull
being re-papered rather than re-registered. The detector therefore coalesces changes inside a
window and grades on how many attributes moved together, where the hull was when they did, and
whether a watch-listed flag was involved.

Anchored on the IMO. Without one, a hull has no identity to have changed: an MMSI appearing and
disappearing is a different question, and `clone.py` asks it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Final

from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.geo import Point
from tideline.reference.ports import PortRegistry, port_registry

#: The attributes an identity change is measured over, in report order.
TRACKED_ATTRIBUTES: Final[tuple[str, ...]] = (
    "mmsi",
    "vessel_name",
    "call_sign",
    "flag",
    "ship_type",
)


@dataclass(frozen=True, slots=True)
class IdentityObservation:
    """What a hull called itself at one moment."""

    event_id: str
    event_ts_ms: int
    imo: int | None
    mmsi: int | None = None
    vessel_name: str | None = None
    call_sign: str | None = None
    flag: str | None = None
    ship_type: int | None = None
    lat: float | None = None
    lon: float | None = None

    @property
    def point(self) -> Point | None:
        """The reported position, when there was one."""
        if self.lat is None or self.lon is None:
            return None
        return Point(self.lat, self.lon)

    def attributes(self) -> dict[str, object]:
        """The tracked attributes, normalised for comparison.

        Names and call signs are compared case-insensitively with surrounding space removed,
        because "MAERSK EDMONTON" and "Maersk Edmonton " are the same ship, and a detector that
        says otherwise produces nothing but noise.
        """
        return {
            "mmsi": self.mmsi,
            "vessel_name": _normalise_text(self.vessel_name),
            "call_sign": _normalise_text(self.call_sign),
            "flag": _normalise_text(self.flag),
            "ship_type": self.ship_type,
        }


def _normalise_text(value: str | None) -> str | None:
    """Upper-case and strip a reported string, or None."""
    if value is None:
        return None
    text = " ".join(value.split()).upper()
    return text or None


@dataclass(frozen=True, slots=True)
class AttributeChange:
    """One attribute that changed between two observations."""

    attribute: str
    before: object
    after: object

    def render(self) -> str:
        """One line a human can read."""
        return f"{self.attribute}: {self.before!r} -> {self.after!r}"


def changes_between(
    before: IdentityObservation, after: IdentityObservation
) -> tuple[AttributeChange, ...]:
    """Return the tracked attributes that differ between two observations.

    A value that was reported and is now absent is *not* a change. AIS static messages are sent
    every six minutes and routinely arrive incomplete, so treating a missing field as a renaming
    would make every feed hiccup look like evasion.
    """
    old = before.attributes()
    new = after.attributes()
    return tuple(
        AttributeChange(attribute=name, before=old[name], after=new[name])
        for name in TRACKED_ATTRIBUTES
        if new[name] is not None and old[name] is not None and new[name] != old[name]
    )


class IdentityDetector:
    """Finds hulls that changed what they call themselves."""

    code = DetectionCode.IDENTITY_CHANGE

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
        observations: Sequence[IdentityObservation],
        *,
        rules: RuleSet | None = None,
        vessel_key: str = "",
        **_: Any,
    ) -> tuple[Finding, ...]:
        """Return the identity changes in a hull's observation history.

        Changes closer together than the coalesce window are reported as one finding: a hull that
        changes name, call sign and MMSI in the same hour has done one thing, not three.
        """
        ruleset = self._rules if rules is None else rules
        ordered = sorted(observations, key=lambda item: item.event_ts_ms)
        if len(ordered) < 2:
            return ()

        episodes: list[list[tuple[IdentityObservation, AttributeChange]]] = []
        for before, after in pairwise(ordered):
            found = changes_between(before, after)
            if not found:
                continue
            pairs = [(after, change) for change in found]
            started_ms = episodes[-1][0][0].event_ts_ms if episodes else None
            if started_ms is not None and after.event_ts_ms - started_ms <= (
                ruleset.identity.coalesce_ms
            ):
                episodes[-1].extend(pairs)
                continue
            episodes.append(pairs)

        return tuple(
            finding
            for episode in episodes
            if (finding := self._finding(episode, ruleset, vessel_key)) is not None
        )

    def _finding(
        self,
        episode: Sequence[tuple[IdentityObservation, AttributeChange]],
        rules: RuleSet,
        vessel_key: str,
    ) -> Finding | None:
        """Turn one coalesced episode into a finding, or None when it is below threshold."""
        attributes = {change.attribute for _, change in episode}
        if len(attributes) < rules.identity.min_attributes:
            return None
        first = episode[0][0]
        last = episode[-1][0]

        at_sea = False
        distance_km: float | None = None
        point = last.point
        if point is not None:
            nearest = self._ports.nearest(point, limit=1)
            if nearest:
                distance_km = nearest[0].distance_km
                at_sea = distance_km > rules.identity.at_sea_distance_km

        flags = {
            str(change.after)
            for _, change in episode
            if change.attribute == "flag" and change.after is not None
        } | {
            str(change.before)
            for _, change in episode
            if change.attribute == "flag" and change.before is not None
        }
        watched = sorted(flags & set(rules.identity.watch_flags))

        factors = [
            Factor(
                name="attributes_changed",
                observed=len(attributes),
                threshold=rules.identity.min_attributes,
                detail=", ".join(change.render() for _, change in episode),
            ),
            Factor(
                name="imo",
                observed=last.imo,
                detail="the anchor the change is measured against; it never changes",
            ),
        ]
        if distance_km is not None:
            factors.append(
                Factor(
                    name="distance_to_port",
                    observed=round(distance_km, 1),
                    threshold=rules.identity.at_sea_distance_km,
                    unit=" km",
                    detail="a re-papering at sea is a different act from one in a yard",
                )
            )
        if watched:
            factors.append(
                Factor(
                    name="watch_flag",
                    observed=",".join(watched),
                    detail="a flag on the watch list was involved in the change",
                )
            )

        severity = Severity.LOW
        if len(attributes) >= rules.identity.high_attribute_count or (watched and at_sea):
            severity = Severity.HIGH
        elif watched or at_sea or len(attributes) > 1:
            severity = Severity.MEDIUM

        return Finding(
            code=DetectionCode.IDENTITY_CHANGE,
            vessel_key=vessel_key,
            window_start_ms=first.event_ts_ms,
            window_end_ms=last.event_ts_ms,
            rule_version=rules.rule_version,
            severity=severity,
            mmsi=last.mmsi,
            factors=tuple(factors),
            evidence_event_ids=tuple(
                dict.fromkeys(observation.event_id for observation, _ in episode)
            ),
            context={
                "imo": last.imo,
                "changes": [
                    {
                        "attribute": change.attribute,
                        "before": change.before,
                        "after": change.after,
                        "at_ts_ms": observation.event_ts_ms,
                    }
                    for observation, change in episode
                ],
                "at_sea": at_sea,
                "distance_to_port_km": distance_km,
                "watch_flags": watched,
                "span_hours": round((last.event_ts_ms - first.event_ts_ms) / MS_PER_HOUR, 3),
            },
        )
