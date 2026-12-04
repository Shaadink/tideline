"""Dark-SAR: a radar contact with no AIS behind it (feature M3-SAR).

Every other detector in TIDELINE reasons about what a vessel *reported*. This one reasons about
what it did not: a satellite saw a ship, the AIS picture for that place and minute has nothing
near it, and the gap between the two is the finding.

That makes it the detector with the most ways to be wrong, because a claim about absence fails
quietly. Three disciplines keep it honest:

**It only speaks where the satellite looked.** A detection outside its own scene's footprint is
not evidence of anything; it is a broken input, and it is excluded with a reason rather than
turned into an alert.

**It only speaks where AIS was working.** If the feed was down when the scene was taken, the
absence of an AIS position says nothing about the vessel - the same reasoning the dark-gap
detector applies to provider outages (D-089). A detection in an outage is excluded, not raised.

**It matches against where a vessel *was*, not where it was last seen.** A hull reporting every
three minutes is half a mile from its last ping by the time the next one lands, which is already
most of the 1 km matching radius. Positions are therefore interpolated along the track to the
scene's sensing instant, and a hull whose track does not span that instant is matched on its
nearest report with the time difference recorded as a factor, so a weak match is visibly weak.

Every detection reaches exactly one outcome - matched, dark, or excluded with a reason - and
:class:`SarMatchResult` refuses to add up any other way. This is the ingest boundary's discipline
applied to the only detector whose input is not AIS.

A dark-SAR finding is about a contact, not a hull, because a radar image carries no identity. Its
``vessel_key`` is therefore ``sar:<detection id>``: a stable key for a thing that was there, which
the workbench shows as an unattributed contact and which an investigator - or the entity layer,
later - may or may not join to a vessel. Inventing an MMSI for it would be the one thing this
detector must never do.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, Final

from tideline.common.errors import ProofFailure
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_MINUTE, iso
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.dark_gap import OutageWindow
from tideline.detect.rules import RuleSet, default_rules
from tideline.reference.geo import Point, haversine_km
from tideline.reference.sar import SarDetection, SarScene, nearest_corner_km
from tideline.streaming.vessel_processor import TrackPoint

#: Prefix for the key a dark contact is published under. Not an MMSI, and never confusable with
#: one: every real vessel key in TIDELINE is derived from an identifier the vessel broadcast.
CONTACT_PREFIX: Final[str] = "sar:"

#: How far the nearest AIS position has to be before a dark contact is graded HIGH rather than
#: MEDIUM. Inside this, the nearest hull is close enough that a positional error, a slow update or
#: a second vessel under tow is a live alternative explanation worth an investigator's doubt.
HIGH_SEVERITY_KM: Final[float] = 5.0

#: Why a detection was not judged. Each is a fact about the evidence, never about the vessel.
EXCLUDED_OUTSIDE_SCENE: Final[str] = "outside_scene_footprint"
EXCLUDED_AIS_OUTAGE: Final[str] = "ais_outage"
EXCLUDED_NO_SCENE: Final[str] = "no_scene_for_detection"


def contact_key(detection_id: str) -> str:
    """Return the vessel key a dark contact is published under."""
    return f"{CONTACT_PREFIX}{detection_id}"


@dataclass(frozen=True, slots=True)
class TrackSample:
    """Where one hull was at the scene's instant, and how well that is known."""

    vessel_key: str
    point: Point
    at_ms: int
    distance_km: float
    time_difference_ms: int
    interpolated: bool
    mmsi: int | None = None

    @property
    def time_difference_minutes(self) -> float:
        """The gap between the AIS evidence and the radar acquisition."""
        return self.time_difference_ms / MS_PER_MINUTE

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in a finding's context."""
        return {
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "lat": round(self.point.lat, 5),
            "lon": round(self.point.lon, 5),
            "at_ms": self.at_ms,
            "distance_km": round(self.distance_km, 3),
            "time_difference_minutes": round(self.time_difference_minutes, 2),
            "interpolated": self.interpolated,
        }


@dataclass(frozen=True, slots=True)
class SarMatch:
    """A radar contact that is a vessel TIDELINE already knew about."""

    detection: SarDetection
    sample: TrackSample

    def to_row(self) -> dict[str, Any]:
        """Return the row form recorded in the coverage receipt."""
        return {"detection": self.detection.to_row(), "matched": self.sample.to_row()}


@dataclass(frozen=True, slots=True)
class ExcludedDetection:
    """A radar contact that could not be judged, and why not."""

    detection: SarDetection
    reason: str
    detail: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form recorded in the coverage receipt."""
        return {
            "detection_id": self.detection.detection_id,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class SarMatchResult:
    """What one scene's detections produced. Every detection reaches exactly one outcome."""

    scene: SarScene
    seen: int
    matched: tuple[SarMatch, ...] = ()
    findings: tuple[Finding, ...] = ()
    excluded: tuple[ExcludedDetection, ...] = ()
    hulls_considered: int = 0

    @property
    def accounted(self) -> int:
        """How many detections reached an outcome."""
        return len(self.matched) + len(self.findings) + len(self.excluded)

    @property
    def unaccounted(self) -> int:
        """Detections with no outcome. Must always be zero."""
        return self.seen - self.accounted

    @property
    def dark(self) -> int:
        """How many contacts were present and not reporting."""
        return len(self.findings)

    def assert_conserved(self) -> None:
        """Check every detection reached an outcome.

        Raises:
            ProofFailure: if a detection was neither matched, raised nor excluded.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "a SAR match did not account for every detection",
                scene_id=self.scene.scene_id,
                seen=self.seen,
                accounted=self.accounted,
                unaccounted=self.unaccounted,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "scene_id": self.scene.scene_id,
            "sensed_from": iso(self.scene.sensed_from_ms),
            "seen": self.seen,
            "matched": len(self.matched),
            "dark": self.dark,
            "excluded": len(self.excluded),
            "unaccounted": self.unaccounted,
            "hulls_considered": self.hulls_considered,
            "scene_fidelity": str(self.scene.fidelity),
        }


def position_at(track: Sequence[TrackPoint], at_ms: int) -> tuple[Point, int, bool] | None:
    """Return where a track was at *at_ms*, with the evidence gap and whether it was interpolated.

    Three cases, and the difference between them is the honesty of the match:

    * the instant falls between two reports - interpolate along the great circle, gap zero;
    * it falls outside the track - take the nearest report and state the gap;
    * the track is empty - there is nothing to say.

    Interpolation is linear in latitude and longitude, which over the few minutes that matter
    here is indistinguishable from a great-circle step and does not need the trigonometry.
    """
    points = [point for point in track if point is not None]
    if not points:
        return None
    ordered = sorted(points, key=lambda point: point.event_ts_ms)
    if at_ms <= ordered[0].event_ts_ms:
        first = ordered[0]
        return Point(lat=first.lat, lon=first.lon), first.event_ts_ms - at_ms, False
    if at_ms >= ordered[-1].event_ts_ms:
        last = ordered[-1]
        return Point(lat=last.lat, lon=last.lon), at_ms - last.event_ts_ms, False
    for earlier, later in pairwise(ordered):
        if earlier.event_ts_ms <= at_ms <= later.event_ts_ms:
            span = later.event_ts_ms - earlier.event_ts_ms
            if span <= 0:
                return Point(lat=earlier.lat, lon=earlier.lon), 0, False
            share = (at_ms - earlier.event_ts_ms) / span
            lat = earlier.lat + (later.lat - earlier.lat) * share
            lon = _interpolate_longitude(earlier.lon, later.lon, share)
            return Point(lat=lat, lon=lon), 0, True
    return None  # pragma: no cover - the loop above is exhaustive for an ordered track


def _interpolate_longitude(first: float, second: float, share: float) -> float:
    """Interpolate longitude the short way round, so a step across 180 does not cross the globe."""
    delta = second - first
    if delta > 180.0:
        delta -= 360.0
    elif delta < -180.0:
        delta += 360.0
    value = first + delta * share
    if value > 180.0:
        value -= 360.0
    elif value < -180.0:
        value += 360.0
    return value


def in_outage(ts_ms: int, outages: Sequence[OutageWindow]) -> OutageWindow | None:
    """Return the provider outage covering *ts_ms*, or None."""
    for outage in outages:
        if outage.from_ts_ms <= ts_ms <= outage.to_ts_ms:
            return outage
    return None


class SarMatcher:
    """Matches radar detections against the AIS picture, and raises what is left over."""

    code = DetectionCode.DARK_SAR

    def __init__(self, *, rules: RuleSet | None = None) -> None:
        """Create the matcher, using the default rule set unless one is given."""
        self._rules = default_rules() if rules is None else rules

    @property
    def rules(self) -> RuleSet:
        """The rule set this matcher judges by."""
        return self._rules

    def match(
        self,
        scene: SarScene,
        detections: Sequence[SarDetection],
        tracks: Mapping[str, Sequence[TrackPoint]],
        *,
        rules: RuleSet | None = None,
        mmsis: Mapping[str, int | None] | None = None,
        outages: Sequence[OutageWindow] = (),
    ) -> SarMatchResult:
        """Match one scene's detections against the tracks, and raise the unmatched ones.

        Args:
            scene: where the satellite looked, and when.
            detections: the radar contacts in that scene.
            tracks: the retained AIS track of every hull worth considering, by vessel key.
            rules: overrides the rule set given to the constructor.
            mmsis: each hull's MMSI, for the explanation only.
            outages: provider outages, so a quiet feed is never read as a quiet vessel.

        Returns:
            A result that accounts for every detection.
        """
        active = self._rules if rules is None else rules
        limit_km = active.sar_match.max_distance_km
        window_ms = active.sar_match.max_time_difference_ms
        keys = mmsis or {}

        matched: list[SarMatch] = []
        findings: list[Finding] = []
        excluded: list[ExcludedDetection] = []

        for detection in sorted(detections, key=lambda item: item.detection_id):
            if detection.scene_id != scene.scene_id:
                excluded.append(
                    ExcludedDetection(
                        detection=detection,
                        reason=EXCLUDED_NO_SCENE,
                        detail=f"detection belongs to scene {detection.scene_id!r}",
                    )
                )
                continue
            if not scene.covers(detection.point):
                excluded.append(
                    ExcludedDetection(
                        detection=detection,
                        reason=EXCLUDED_OUTSIDE_SCENE,
                        detail=(
                            f"{nearest_corner_km(scene, detection.point):.1f} km from the "
                            "nearest corner of the footprint"
                        ),
                    )
                )
                continue
            outage = in_outage(detection.ts_ms, outages)
            if outage is not None:
                excluded.append(
                    ExcludedDetection(
                        detection=detection,
                        reason=EXCLUDED_AIS_OUTAGE,
                        detail=(
                            f"{outage.source} was down from {iso(outage.from_ts_ms)} to "
                            f"{iso(outage.to_ts_ms)}; absence of AIS proves nothing here"
                        ),
                    )
                )
                continue

            samples = self._samples(detection, tracks, keys, window_ms=window_ms)
            nearest = samples[0] if samples else None
            if nearest is not None and nearest.distance_km <= limit_km:
                matched.append(SarMatch(detection=detection, sample=nearest))
                continue
            findings.append(
                self._finding(
                    detection=detection,
                    scene=scene,
                    nearest=nearest,
                    others=samples[1:4],
                    rules=active,
                )
            )

        result = SarMatchResult(
            scene=scene,
            seen=len(detections),
            matched=tuple(matched),
            findings=tuple(findings),
            excluded=tuple(excluded),
            hulls_considered=len(tracks),
        )
        result.assert_conserved()
        return result

    def _samples(
        self,
        detection: SarDetection,
        tracks: Mapping[str, Sequence[TrackPoint]],
        mmsis: Mapping[str, int | None],
        *,
        window_ms: int,
    ) -> list[TrackSample]:
        """Return every hull's position at the detection's instant, nearest first.

        A hull whose nearest report is further from the acquisition than the matching window is
        not a candidate at all: its position then is unknown, not merely imprecise, and letting
        it match would turn "we have no idea where it was" into "it was here".
        """
        samples: list[TrackSample] = []
        for vessel_key, track in tracks.items():
            placed = position_at(track, detection.ts_ms)
            if placed is None:
                continue
            point, gap_ms, interpolated = placed
            if gap_ms > window_ms:
                continue
            samples.append(
                TrackSample(
                    vessel_key=vessel_key,
                    point=point,
                    at_ms=detection.ts_ms if interpolated else detection.ts_ms + gap_ms,
                    distance_km=haversine_km(detection.point, point),
                    time_difference_ms=gap_ms,
                    interpolated=interpolated,
                    mmsi=mmsis.get(vessel_key),
                )
            )
        samples.sort(key=lambda sample: (sample.distance_km, sample.vessel_key))
        return samples

    def _finding(
        self,
        *,
        detection: SarDetection,
        scene: SarScene,
        nearest: TrackSample | None,
        others: Sequence[TrackSample],
        rules: RuleSet,
    ) -> Finding:
        """Build the finding for one contact that nothing on AIS accounts for."""
        limit_km = rules.sar_match.max_distance_km
        factors = [
            Factor(
                name="nearest_ais_km",
                observed=None if nearest is None else round(nearest.distance_km, 3),
                threshold=limit_km,
                unit="km",
                detail=(
                    "no AIS position anywhere near this contact within the matching window"
                    if nearest is None
                    else f"nearest reporting hull is {nearest.vessel_key}"
                ),
            ),
            Factor(
                name="match_window_minutes",
                observed=rules.sar_match.max_time_difference_minutes,
                threshold=rules.sar_match.max_time_difference_minutes,
                unit="min",
                detail="how far from the acquisition an AIS position may be and still match",
            ),
            Factor(
                name="scene_coverage",
                observed=scene.scene_id,
                detail=(
                    f"{scene.platform} {scene.mode} {scene.product_type} acquired "
                    f"{iso(scene.sensed_from_ms)}; the contact is inside its footprint"
                ),
            ),
        ]
        if detection.length_m is not None:
            factors.append(
                Factor(
                    name="radar_length_m",
                    observed=round(detection.length_m, 1),
                    unit="m",
                    detail="apparent length of the contact in the radar image",
                )
            )
        if nearest is not None:
            factors.append(
                Factor(
                    name="nearest_ais_age_minutes",
                    observed=round(nearest.time_difference_minutes, 2),
                    threshold=rules.sar_match.max_time_difference_minutes,
                    unit="min",
                    detail=(
                        "position interpolated to the acquisition instant"
                        if nearest.interpolated
                        else "nearest report, not interpolated: the track does not span the scene"
                    ),
                )
            )
        severity = (
            Severity.HIGH
            if nearest is None or nearest.distance_km > HIGH_SEVERITY_KM
            else Severity.MEDIUM
        )
        return Finding(
            code=DetectionCode.DARK_SAR,
            vessel_key=contact_key(detection.detection_id),
            window_start_ms=scene.sensed_from_ms,
            window_end_ms=scene.sensed_to_ms,
            rule_version=rules.rule_version,
            severity=severity,
            mmsi=None,
            factors=tuple(factors),
            scope=scene.scene_id,
            context={
                "detection": detection.to_row(),
                "scene": scene.to_row(),
                "candidates": [sample.to_row() for sample in ([nearest] if nearest else [])]
                + [sample.to_row() for sample in others],
                "synthetic_detection": detection.fidelity is SourceFidelity.SYNTHETIC,
            },
        )


@dataclass(frozen=True, slots=True)
class SarSweep:
    """One scene and the detections made in it: the unit the engine evaluates."""

    scene: SarScene
    detections: tuple[SarDetection, ...] = field(default_factory=tuple)

    @property
    def is_empty(self) -> bool:
        """True when the scene produced no contacts at all."""
        return not self.detections
