"""Property tests for the detection engine (feature M3).

The per-detector unit tests pin behaviour on tracks someone wrote down. The claims here are about
*every* track: an alert id that is a function of identity alone, detectors that do not care what
order their evidence arrives in, thresholds that are honoured on both sides, and an engine that
never loses a finding between a detector and its result.

Those four are the ones a customer relies on without ever being told about them. An id that moved
would mean the same behaviour alerting twice; an order-dependent detector would mean a replay
disagreeing with the live run; a lost finding would be indistinguishable from a behaviour that
never happened.

The invariants under test, one per class:

* an alert id depends on the hull, the window start, the scope and the rule version, and on
  nothing else;
* merging is idempotent, order-independent, id-preserving and never downgrades severity;
* a silence is reported exactly when it crosses the threshold that applies where the hull was;
* an impossible step is reported exactly when the implied speed is impossible;
* a loitering episode is reported exactly when it is slow, still and long enough;
* the engine conserves, sorts and explains every finding it publishes, whatever the evidence.
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from tests.factories import T0_MS, track_points
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.detect.base import DetectionCode, Factor, Finding, Severity, merge_findings
from tideline.detect.dark_gap import DarkGapDetector
from tideline.detect.engine import DetectionEngine, VesselEvidence
from tideline.detect.identity import IdentityObservation
from tideline.detect.loiter import LoiterDetector
from tideline.detect.rules import default_rules
from tideline.detect.spoof import SpoofDetector, implied_knots
from tideline.reference.geo import haversine_km
from tideline.streaming.vessel_processor import TrackPoint

pytestmark = pytest.mark.property

RULES = default_rules()
#: Mid-Atlantic: no zone, no port, no anchorage in the bundled reference data, so the open-sea
#: thresholds are the ones that apply and nothing else interferes.
OPEN_SEA_LAT = 30.0
OPEN_SEA_LON = -40.0
#: A tanker, so the stricter spoof limit applies.
TANKER = 80
KM_PER_NAUTICAL_MILE = 1.852

PATIENT = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

vessel_keys = st.sampled_from(["imo:9123453", "imo:9074729", "mmsi:219000001"])
scopes = st.sampled_from(["", "NLRTM", "danish-straits", "imo:9074729"])
severities = st.sampled_from(list(Severity))
codes = st.sampled_from([code for code in DetectionCode if code is not DetectionCode.DARK_SAR])
window_starts = st.integers(min_value=T0_MS, max_value=T0_MS + 30 * 24 * 60 * 60_000)
rule_versions = st.sampled_from(["detect/1", "detect/2", "detect/1-draft"])


def a_finding(
    *,
    code: DetectionCode = DetectionCode.DARK_GAP,
    vessel_key: str = "imo:9123453",
    window_start_ms: int = T0_MS,
    duration_ms: int | None = MS_PER_HOUR,
    rule_version: str = "detect/1",
    severity: Severity = Severity.MEDIUM,
    scope: str = "",
    detail: str = "",
    **context: Any,
) -> Finding:
    """Build a finding with everything but the identity defaulted."""
    return Finding(
        code=code,
        vessel_key=vessel_key,
        window_start_ms=window_start_ms,
        window_end_ms=None if duration_ms is None else window_start_ms + duration_ms,
        rule_version=rule_version,
        severity=severity,
        scope=scope,
        factors=(Factor(name="gap", observed=1.0, threshold=1.0, unit="h", detail=detail),),
        context=context,
    )


@st.composite
def still_tracks(
    draw: st.DrawFn, *, sog: st.SearchStrategy[float], hours: st.SearchStrategy[float]
) -> list[TrackPoint]:
    """A track that stays in one place in open water, at a drawn speed, for a drawn span."""
    span_hours = draw(hours)
    speed = draw(sog)
    count = draw(st.integers(min_value=2, max_value=6))
    step = span_hours * 60 / (count - 1)
    return track_points(
        [
            {
                "minutes": index * step,
                "lat": OPEN_SEA_LAT,
                "lon": OPEN_SEA_LON,
                "sog": speed,
            }
            for index in range(count)
        ]
    )


@st.composite
def identities(draw: st.DrawFn, *, imo: int, mmsi: int) -> tuple[IdentityObservation, ...]:
    """Arbitrary successive self-descriptions of one hull, some of them changes."""
    offsets = sorted(
        draw(
            st.lists(
                st.integers(min_value=0, max_value=3 * 24 * 60), min_size=0, max_size=4, unique=True
            )
        )
    )
    return tuple(
        IdentityObservation(
            event_id=f"id{imo}{offset}",
            event_ts_ms=T0_MS + offset * MS_PER_MINUTE,
            imo=imo,
            mmsi=draw(st.sampled_from([mmsi, mmsi + 1, None])),
            vessel_name=draw(st.sampled_from(["NORDIC STAR", "Nordic Star ", "ALTAIR", None])),
            call_sign=draw(st.sampled_from(["OZAB2", "9HA4512", None])),
            flag=draw(st.sampled_from(["DK", "PA", "KP", "RU", None])),
            lat=OPEN_SEA_LAT,
            lon=OPEN_SEA_LON,
        )
        for offset in offsets
    )


@st.composite
def evidence(draw: st.DrawFn) -> list[VesselEvidence]:
    """Arbitrary evidence for one to three hulls, anywhere in the world's oceans."""
    hulls = draw(st.integers(min_value=1, max_value=3))
    out: list[VesselEvidence] = []
    for index in range(hulls):
        offsets = sorted(
            draw(
                st.lists(
                    st.integers(min_value=0, max_value=3 * 24 * 60),
                    min_size=0,
                    max_size=6,
                    unique=True,
                )
            )
        )
        specs: list[dict[str, Any]] = []
        for offset in offsets:
            specs.append(
                {
                    "minutes": offset,
                    "lat": draw(st.floats(min_value=-70.0, max_value=70.0)),
                    "lon": draw(st.floats(min_value=-179.0, max_value=179.0)),
                    "sog": draw(st.floats(min_value=0.0, max_value=24.0)),
                    "draught": draw(st.floats(min_value=1.0, max_value=20.0)),
                }
            )
        out.append(
            VesselEvidence(
                vessel_key=f"imo:912345{index}",
                track=tuple(track_points(specs, mmsi=219000001 + index)),
                mmsi=219000001 + index,
                ship_type=TANKER,
                identity=draw(identities(imo=9123450 + index, mmsi=219000001 + index)),
            )
        )
    return out


def shuffled(points: tuple[TrackPoint, ...] | list[TrackPoint], seed: int) -> list[TrackPoint]:
    """Return the same points in a different order."""
    out = list(points)
    random.Random(seed).shuffle(out)
    return out


class TestAlertIdentity:
    """An alert id is a function of identity alone."""

    @given(
        code=codes,
        vessel_key=vessel_keys,
        window_start_ms=window_starts,
        scope=scopes,
        rule_version=rule_versions,
        severity=severities,
        other_severity=severities,
        duration_ms=st.integers(min_value=0, max_value=10 * MS_PER_HOUR),
        other_duration_ms=st.integers(min_value=0, max_value=10 * MS_PER_HOUR),
        detail=st.text(max_size=20),
    )
    @PATIENT
    def test_only_the_identity_moves_the_id(
        self,
        code: DetectionCode,
        vessel_key: str,
        window_start_ms: int,
        scope: str,
        rule_version: str,
        severity: Severity,
        other_severity: Severity,
        duration_ms: int,
        other_duration_ms: int,
        detail: str,
    ) -> None:
        # Severity, the window end, the factors and the context are all restatable: a finding
        # whose grade or evidence changed is the same finding at a new version, and must keep its
        # id or the MERGE in the sink would insert a second alert for one behaviour.
        identity = {
            "code": code,
            "vessel_key": vessel_key,
            "window_start_ms": window_start_ms,
            "scope": scope,
            "rule_version": rule_version,
        }
        first = a_finding(**identity, severity=severity, duration_ms=duration_ms)
        second = a_finding(
            **identity, severity=other_severity, duration_ms=other_duration_ms, detail=detail
        )
        assert first.alert_id == second.alert_id
        assert len(first.alert_id) == 64
        assert int(first.alert_id, 16) >= 0

    @given(
        code=codes,
        vessel_key=vessel_keys,
        first_start_ms=window_starts,
        second_start_ms=window_starts,
        scope=scopes,
        other_scope=scopes,
        rule_version=rule_versions,
        other_rule_version=rule_versions,
    )
    @PATIENT
    def test_every_part_of_the_identity_separates(
        self,
        code: DetectionCode,
        vessel_key: str,
        first_start_ms: int,
        second_start_ms: int,
        scope: str,
        other_scope: str,
        rule_version: str,
        other_rule_version: str,
    ) -> None:
        # Two findings that differ anywhere in their identity must not collide: if they did, one
        # real behaviour would be merged away by the other.
        first = a_finding(
            code=code,
            vessel_key=vessel_key,
            window_start_ms=first_start_ms,
            scope=scope,
            rule_version=rule_version,
        )
        second = a_finding(
            code=code,
            vessel_key=vessel_key,
            window_start_ms=second_start_ms,
            scope=other_scope,
            rule_version=other_rule_version,
        )
        same_identity = (
            first_start_ms == second_start_ms
            and scope == other_scope
            and rule_version == other_rule_version
        )
        assert (first.alert_id == second.alert_id) is same_identity

    @given(code=codes, vessel_key=vessel_keys, window_start_ms=window_starts, scope=scopes)
    @PATIENT
    def test_a_window_that_ends_before_it_starts_is_refused(
        self, code: DetectionCode, vessel_key: str, window_start_ms: int, scope: str
    ) -> None:
        with pytest.raises(ValueError, match="ends before it starts"):
            a_finding(
                code=code,
                vessel_key=vessel_key,
                window_start_ms=window_start_ms,
                scope=scope,
                duration_ms=-1,
            )

    @given(code=codes, vessel_key=vessel_keys, window_start_ms=window_starts)
    @PATIENT
    def test_a_finding_that_explains_nothing_is_refused(
        self, code: DetectionCode, vessel_key: str, window_start_ms: int
    ) -> None:
        # The promise that every alert is explainable is kept at construction, not by convention.
        with pytest.raises(ValueError, match="carries no factors"):
            Finding(
                code=code,
                vessel_key=vessel_key,
                window_start_ms=window_start_ms,
                window_end_ms=None,
                rule_version="detect/1",
            )


class TestMerge:
    """Merging findings is idempotent, order-independent and never loses one."""

    @given(
        findings=st.lists(
            st.builds(
                a_finding,
                code=codes,
                vessel_key=vessel_keys,
                window_start_ms=window_starts,
                scope=scopes,
                severity=severities,
                duration_ms=st.one_of(
                    st.none(), st.integers(min_value=0, max_value=10 * MS_PER_HOUR)
                ),
            ),
            max_size=12,
        ),
        seed=st.integers(min_value=0, max_value=10_000),
    )
    @PATIENT
    def test_merge_is_idempotent_and_order_independent(
        self, findings: list[Finding], seed: int
    ) -> None:
        once = merge_findings(findings)
        twice = merge_findings(once)
        assert [item.to_row() for item in twice] == [item.to_row() for item in once]

        rotated = list(findings)
        random.Random(seed).shuffle(rotated)
        # Order independence is not the same claim as idempotence: a shuffled batch can pick a
        # different winner among equals, but it must not pick a different *set* of ids, nor a
        # different grade for any of them.
        assert {item.alert_id for item in merge_findings(rotated)} == {
            item.alert_id for item in once
        }
        grades = {item.alert_id: item.severity for item in merge_findings(rotated)}
        assert grades == {item.alert_id: item.severity for item in once}

    @given(
        findings=st.lists(
            st.builds(
                a_finding,
                code=codes,
                vessel_key=vessel_keys,
                window_start_ms=window_starts,
                scope=scopes,
                severity=severities,
                duration_ms=st.one_of(
                    st.none(), st.integers(min_value=0, max_value=10 * MS_PER_HOUR)
                ),
            ),
            max_size=12,
        )
    )
    @PATIENT
    def test_merge_keeps_every_id_and_the_highest_grade(self, findings: list[Finding]) -> None:
        merged = merge_findings(findings)
        assert {item.alert_id for item in merged} == {item.alert_id for item in findings}
        highest: dict[str, Severity] = {}
        for item in findings:
            highest[item.alert_id] = max(highest.get(item.alert_id, Severity.INFO), item.severity)
        assert {item.alert_id: item.severity for item in merged} == highest

    @given(
        findings=st.lists(
            st.builds(
                a_finding,
                code=codes,
                vessel_key=vessel_keys,
                window_start_ms=window_starts,
                scope=scopes,
                severity=severities,
            ),
            max_size=12,
        )
    )
    @PATIENT
    def test_merge_sorts(self, findings: list[Finding]) -> None:
        merged = merge_findings(findings)
        keys = [
            (item.window_start_ms, item.vessel_key, str(item.code), item.scope) for item in merged
        ]
        assert keys == sorted(keys)


class TestDarkGapThreshold:
    """A silence is reported exactly when it crosses the threshold where the hull was."""

    @given(gap_minutes=st.integers(min_value=0, max_value=1_440), seed=st.integers(0, 10_000))
    @PATIENT
    def test_the_open_sea_threshold_is_honoured_on_both_sides(
        self, gap_minutes: int, seed: int
    ) -> None:
        threshold_minutes = RULES.dark_gap.open_sea_hours * 60
        assume(abs(gap_minutes - threshold_minutes) > 1)
        track = track_points(
            [
                {"minutes": 0, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
                {"minutes": gap_minutes, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
            ]
        )
        findings = DarkGapDetector().detect(track, vessel_key="imo:9123453")
        if gap_minutes < threshold_minutes:
            assert findings == ()
            return
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.DARK_GAP
        assert finding.window_start_ms == track[0].event_ts_ms
        assert finding.duration_ms == gap_minutes * MS_PER_MINUTE
        assert finding.context["gap_ms"] == gap_minutes * MS_PER_MINUTE
        assert finding.factor("gap") is not None
        # And the order the points were handed over in changes nothing.
        reshuffled = DarkGapDetector().detect(shuffled(track, seed), vessel_key="imo:9123453")
        assert [item.to_row() for item in reshuffled] == [item.to_row() for item in findings]

    @given(
        gaps=st.lists(
            st.integers(min_value=241, max_value=10_000), min_size=2, max_size=6, unique=True
        )
    )
    @PATIENT
    def test_severity_never_falls_as_the_silence_grows(self, gaps: list[int]) -> None:
        detector = DarkGapDetector()
        grades = []
        for gap_minutes in sorted(gaps):
            track = track_points(
                [
                    {"minutes": 0, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
                    {"minutes": gap_minutes, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
                ]
            )
            findings = detector.detect(track, vessel_key="imo:9123453")
            assert len(findings) == 1
            grades.append(findings[0].severity)
        assert grades == sorted(grades)

    @given(gap_minutes=st.integers(min_value=241, max_value=2_000))
    @PATIENT
    def test_a_trailing_silence_is_open_ended(self, gap_minutes: int) -> None:
        track = track_points(
            [
                {"minutes": 0, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
                {"minutes": 1, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
            ]
        )
        until_ms = track[-1].event_ts_ms + gap_minutes * MS_PER_MINUTE
        findings = DarkGapDetector().detect(track, vessel_key="imo:9123453", until_ms=until_ms)
        assert len(findings) == 1
        # A silence that has not ended must never be given an invented end: the window stays open
        # and the identity stays keyed on its start, so confirming it later cannot mint a second
        # alert.
        assert findings[0].is_open_ended
        assert findings[0].window_start_ms == track[-1].event_ts_ms


class TestSpoofThreshold:
    """An impossible step is reported exactly when the implied speed is impossible."""

    @given(
        lat_delta=st.floats(min_value=0.0, max_value=12.0),
        hours=st.floats(min_value=0.1, max_value=8.0),
        seed=st.integers(0, 10_000),
    )
    @PATIENT
    def test_a_step_is_judged_against_the_speed_it_implies(
        self, lat_delta: float, hours: float, seed: int
    ) -> None:
        track = track_points(
            [
                {"minutes": 0, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
                {
                    "minutes": hours * 60,
                    "lat": OPEN_SEA_LAT + lat_delta,
                    "lon": OPEN_SEA_LON,
                    "sog": 9.0,
                },
            ]
        )
        assume(len(track) == 2)
        speed = implied_knots(track[0], track[1])
        assert speed is not None
        limit = RULES.spoof.max_knots(TANKER)
        distance_km = haversine_km(track[0].point, track[1].point)
        # Right at the limit, a float comparison decides, and a test that asserts which way it
        # went is asserting about floating point rather than about the rule.
        assume(abs(speed - limit) > 0.05)
        assume(abs(distance_km - RULES.spoof.max_step_km) > 0.5)

        findings = SpoofDetector().detect(track, vessel_key="imo:9123453", ship_type=TANKER)
        jumps = [item for item in findings if item.code is DetectionCode.SPOOF_JUMP]
        impossible = speed > limit or distance_km > RULES.spoof.max_step_km
        assert bool(jumps) is impossible
        if not impossible:
            return
        jump = jumps[0]
        assert jump.window_start_ms == track[0].event_ts_ms
        assert jump.window_end_ms == track[1].event_ts_ms
        observed = jump.factor("implied_speed")
        assert observed is not None
        assert observed.observed == pytest.approx(speed, abs=0.01)
        reshuffled = SpoofDetector().detect(
            shuffled(track, seed), vessel_key="imo:9123453", ship_type=TANKER
        )
        assert [item.to_row() for item in reshuffled] == [item.to_row() for item in findings]

    @given(
        lat_delta=st.floats(min_value=0.0, max_value=5.0),
        seconds=st.integers(min_value=1, max_value=59),
    )
    @PATIENT
    def test_a_step_shorter_than_the_minimum_interval_is_never_judged(
        self, lat_delta: float, seconds: int
    ) -> None:
        # Under a minute, a position error of a few hundred metres implies a huge speed. Judging
        # those would fill a desk with alerts about GPS noise.
        track = track_points(
            [
                {"minutes": 0, "lat": OPEN_SEA_LAT, "lon": OPEN_SEA_LON, "sog": 9.0},
                {
                    "minutes": seconds / 60,
                    "lat": OPEN_SEA_LAT + lat_delta,
                    "lon": OPEN_SEA_LON,
                    "sog": 9.0,
                },
            ]
        )
        assume(len(track) == 2)
        findings = SpoofDetector().detect(track, vessel_key="imo:9123453", ship_type=TANKER)
        assert [item for item in findings if item.code is DetectionCode.SPOOF_JUMP] == []


class TestLoiterThreshold:
    """A loitering episode is reported exactly when it is slow, still and long enough."""

    @given(
        track=still_tracks(
            sog=st.floats(min_value=0.0, max_value=1.9),
            hours=st.floats(min_value=6.2, max_value=40.0),
        ),
        seed=st.integers(0, 10_000),
    )
    @PATIENT
    def test_slow_and_still_for_long_enough_is_always_loitering(
        self, track: list[TrackPoint], seed: int
    ) -> None:
        findings = LoiterDetector().detect(track, vessel_key="imo:9123453")
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.LOITERING
        assert finding.window_start_ms == track[0].event_ts_ms
        assert finding.window_end_ms == track[-1].event_ts_ms
        duration = finding.factor("duration")
        assert duration is not None
        assert duration.observed is not None
        reshuffled = LoiterDetector().detect(shuffled(track, seed), vessel_key="imo:9123453")
        assert [item.to_row() for item in reshuffled] == [item.to_row() for item in findings]

    @given(
        track=still_tracks(
            sog=st.floats(min_value=2.01, max_value=20.0),
            hours=st.floats(min_value=6.2, max_value=40.0),
        )
    )
    @PATIENT
    def test_a_hull_making_way_is_never_loitering(self, track: list[TrackPoint]) -> None:
        assert LoiterDetector().detect(track, vessel_key="imo:9123453") == ()

    @given(
        track=still_tracks(
            sog=st.floats(min_value=0.0, max_value=1.9),
            hours=st.floats(min_value=0.1, max_value=5.8),
        )
    )
    @PATIENT
    def test_a_short_wait_is_never_loitering(self, track: list[TrackPoint]) -> None:
        assert LoiterDetector().detect(track, vessel_key="imo:9123453") == ()


class TestEngine:
    """Whatever the evidence, the engine conserves, sorts, explains and repeats itself."""

    @given(hulls=evidence(), seed=st.integers(0, 10_000))
    @PATIENT
    def test_nothing_is_lost_and_nothing_is_incidental(
        self, hulls: list[VesselEvidence], seed: int
    ) -> None:
        engine = DetectionEngine()
        result = engine.evaluate(hulls)

        # Pillar 1, at the detection boundary: every finding a detector produced reached a known
        # outcome. `evaluate` asserts this itself; asserting it here too is deliberate, because a
        # future change that quietly widened the suppression rule would still pass its own check.
        assert result.receipt.unaccounted == 0
        assert result.receipt.produced >= result.receipt.published
        assert result.receipt.accounted == result.receipt.produced
        counts: dict[str, int] = {}
        for finding in result.findings:
            counts[str(finding.code)] = counts.get(str(finding.code), 0) + 1
        assert dict(result.receipt.by_code) == counts

        # Determinism: a second engine over the same evidence, in a different order, agrees row
        # for row. A replay that disagreed with the live run would make every evidence pack
        # arguable.
        reordered = [
            VesselEvidence(
                vessel_key=hull.vessel_key,
                track=tuple(shuffled(hull.track, seed)),
                mmsi=hull.mmsi,
                ship_type=hull.ship_type,
                identity=hull.identity,
            )
            for hull in hulls
        ]
        again = DetectionEngine().evaluate(reordered)
        assert again.to_rows() == result.to_rows()

    @given(hulls=evidence())
    @PATIENT
    def test_every_published_finding_is_explained_versioned_and_publishable(
        self, hulls: list[VesselEvidence]
    ) -> None:
        engine = DetectionEngine()
        result = engine.evaluate(hulls)
        keys = []
        for finding in result.findings:
            assert finding.factors, "a finding must say why it exists"
            assert finding.rule_version == engine.rules.rule_version
            assert finding.code in engine.codes
            if finding.window_end_ms is not None:
                assert finding.window_end_ms >= finding.window_start_ms
            assert finding.vessel_key
            row = finding.to_row()
            # Gold is written as JSON-serialisable rows; a value that cannot be serialised would
            # fail in the sink, far from the detector that produced it.
            json.dumps(row)
            assert row["alert_id"] == finding.alert_id
            keys.append(
                (finding.window_start_ms, finding.vessel_key, str(finding.code), finding.scope)
            )
        assert keys == sorted(keys)
        assert len({finding.alert_id for finding in result.findings}) == len(result.findings)

    @given(hulls=evidence())
    @PATIENT
    def test_a_severity_floor_only_ever_removes_findings(self, hulls: list[VesselEvidence]) -> None:
        everything = DetectionEngine().evaluate(hulls)
        serious = DetectionEngine(min_severity=Severity.HIGH).evaluate(hulls)
        assert {finding.alert_id for finding in serious.findings} <= {
            finding.alert_id for finding in everything.findings
        }
        assert all(finding.severity >= Severity.HIGH for finding in serious.findings)
        assert serious.receipt.produced == everything.receipt.produced
        assert serious.receipt.unaccounted == 0

    @given(hulls=evidence())
    @PATIENT
    def test_evidence_with_no_positions_produces_nothing(self, hulls: list[VesselEvidence]) -> None:
        empty = [
            VesselEvidence(vessel_key=hull.vessel_key, track=(), mmsi=hull.mmsi) for hull in hulls
        ]
        result = DetectionEngine().evaluate(empty)
        assert result.findings == ()
        assert result.receipt.produced == 0
