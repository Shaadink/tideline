"""Module 7: ship-to-ship rendezvous (feature M3).

The candidate filter is the part worth testing hardest. It exists to make the search affordable,
and the one thing it must never do is lose a pair: a meeting that straddles an H3 cell boundary
is still a meeting, and a filter that misses it would hide exactly the event the platform is for.
"""

from __future__ import annotations

import pytest

from tests.factories import track_points
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.rules import default_rules
from tideline.detect.sts_h3 import StsDetector, contacts, separation_m

pytestmark = pytest.mark.unit

RULES = default_rules()
# Open water in the Gulf of Oman: no port, no anchorage, so a meeting here is not ordinary
# port business. The Laconian Gulf would be the more famous setting, but the bundled dataset
# models it as an anchorage - and an anchorage is excluded by the rule itself.
MEETING = {"lat": 24.0, "lon": 59.5}

ALPHA = "imo:9123453"
BETA = "imo:9234563"


def pair_tracks(
    *,
    minutes: float,
    separation_deg: float = 0.002,
    sog: float = 0.5,
    samples: int = 7,
    offset_deg: float = 0.0,
) -> dict[str, list]:
    """Two hulls sitting alongside each other for a while."""
    step = minutes / (samples - 1)
    first = track_points(
        [
            {"minutes": index * step, "lat": MEETING["lat"], "lon": MEETING["lon"], "sog": sog}
            for index in range(samples)
        ],
        mmsi=219000001,
    )
    second = track_points(
        [
            {
                "minutes": index * step,
                "lat": MEETING["lat"] + separation_deg + offset_deg,
                "lon": MEETING["lon"],
                "sog": sog,
            }
            for index in range(samples)
        ],
        mmsi=352000001,
    )
    return {ALPHA: first, BETA: second}


class TestContacts:
    """Who was alongside whom, and for how long."""

    def test_two_slow_hulls_alongside_are_a_contact(self) -> None:
        found = contacts(pair_tracks(minutes=90))
        assert len(found) == 1
        contact = found[0]
        assert contact.pair == (ALPHA, BETA)
        assert contact.min_separation_m < RULES.sts.max_separation_m
        assert contact.duration_ms >= RULES.sts.min_duration_ms

    def test_a_brief_contact_is_not_reported(self) -> None:
        assert contacts(pair_tracks(minutes=10, samples=3)) == ()

    def test_hulls_too_far_apart_are_not_a_contact(self) -> None:
        # 0.02 degrees is about 2.2 km, far outside the 500-metre rule.
        assert contacts(pair_tracks(minutes=90, separation_deg=0.02)) == ()

    def test_hulls_moving_too_fast_are_not_transferring(self) -> None:
        assert contacts(pair_tracks(minutes=90, sog=8.0)) == ()

    def test_one_hull_alone_is_never_a_contact(self) -> None:
        tracks = pair_tracks(minutes=90)
        assert contacts({ALPHA: tracks[ALPHA]}) == ()

    def test_a_pair_straddling_a_cell_boundary_is_still_found(self) -> None:
        # The k-ring exists for this case. Walk the second hull across a range of offsets; every
        # one of them is within 500 m, so every one must be found whatever cell it lands in.
        for offset in (0.0, 0.0005, 0.001, 0.0015, 0.002, 0.0025):
            tracks = pair_tracks(minutes=90, separation_deg=0.001, offset_deg=offset)
            gap = separation_m(tracks[ALPHA][0], tracks[BETA][0])
            if gap > RULES.sts.max_separation_m:
                continue
            assert contacts(tracks), f"missed a contact {gap:.0f} m apart at offset {offset}"

    def test_the_pair_order_is_stable(self) -> None:
        tracks = pair_tracks(minutes=90)
        forwards = contacts(tracks)
        backwards = contacts({BETA: tracks[BETA], ALPHA: tracks[ALPHA]})
        assert forwards[0].pair == backwards[0].pair


class TestFindings:
    """Each hull gets its own view of the meeting."""

    def test_both_hulls_are_filed_against(self) -> None:
        findings = StsDetector().detect(
            pair_tracks(minutes=90), mmsis={ALPHA: 219000001, BETA: 352000001}
        )
        assert len(findings) == 2
        assert {finding.vessel_key for finding in findings} == {ALPHA, BETA}
        for finding in findings:
            assert finding.code is DetectionCode.STS_MEETING
            assert finding.counterpart_vessel_key != finding.vessel_key

    def test_the_two_findings_have_different_identities(self) -> None:
        # A compliance team watching one hull must not have its answer hidden inside an alert
        # filed against a vessel it does not watch.
        findings = StsDetector().detect(pair_tracks(minutes=90))
        assert findings[0].alert_id != findings[1].alert_id

    def test_a_long_transfer_is_graded_high(self) -> None:
        findings = StsDetector().detect(pair_tracks(minutes=240, samples=17))
        assert all(finding.severity is Severity.HIGH for finding in findings)

    def test_a_short_one_is_medium(self) -> None:
        findings = StsDetector().detect(pair_tracks(minutes=45))
        assert all(finding.severity is Severity.MEDIUM for finding in findings)

    def test_the_finding_explains_the_separation_and_the_duration(self) -> None:
        finding = StsDetector().detect(pair_tracks(minutes=90))[0]
        separation = finding.factor("min_separation")
        duration = finding.factor("duration")
        assert separation is not None and separation.threshold == RULES.sts.max_separation_m
        assert duration is not None and duration.threshold == RULES.sts.min_duration_minutes

    def test_the_mmsis_are_carried_when_known(self) -> None:
        findings = StsDetector().detect(
            pair_tracks(minutes=90), mmsis={ALPHA: 219000001, BETA: 352000001}
        )
        assert {finding.mmsi for finding in findings} == {219000001, 352000001}

    def test_evidence_comes_from_each_hull_s_own_track(self) -> None:
        tracks = pair_tracks(minutes=90)
        findings = StsDetector().detect(tracks)
        by_key = {finding.vessel_key: finding for finding in findings}
        alpha_ids = {point.event_id for point in tracks[ALPHA]}
        assert set(by_key[ALPHA].evidence_event_ids) <= alpha_ids


class TestAnchorages:
    """Where sitting still together is ordinary, and where it is the whole point."""

    def alongside(self, lat: float, lon: float) -> dict[str, list]:
        """Two slow hulls a couple of hundred metres apart at a place."""
        first = track_points(
            [{"minutes": index * 15, "lat": lat, "lon": lon, "sog": 0.5} for index in range(7)],
            mmsi=219000001,
        )
        second = track_points(
            [
                {"minutes": index * 15, "lat": lat + 0.002, "lon": lon, "sog": 0.5}
                for index in range(7)
            ],
            mmsi=352000001,
        )
        return {ALPHA: first, BETA: second}

    def test_an_ordinary_anchorage_is_not_a_transfer(self) -> None:
        # Yeosu anchorage, in no risk corridor: ships wait there for ordinary reasons.
        tracks = self.alongside(34.7, 128.0)
        assert tracks[ALPHA][0].in_anchorage
        assert contacts(tracks) == ()

    def test_an_anchorage_inside_a_risk_corridor_is(self) -> None:
        # The Laconian Gulf is the most documented transfer corridor in the Mediterranean, and
        # the reference dataset models it as an anchorage. Letting the anchorage exclusion win
        # there would switch the rule off exactly where it is needed.
        tracks = self.alongside(36.5, 23.0)
        assert tracks[ALPHA][0].in_anchorage
        assert tracks[ALPHA][0].zone_ids == ("laconian-gulf-corridor",)
        found = contacts(tracks)
        assert len(found) == 1

    def test_the_exception_is_a_rule_not_a_special_case_in_the_code(self) -> None:
        # Take the exception out of the rule set and the corridor goes quiet again, which is how
        # anyone reading rules.yaml can tell what the file actually controls.
        narrowed = RULES.model_copy(
            update={"sts": RULES.sts.model_copy(update={"anchorage_exception_zone_kinds": ()})}
        )
        assert contacts(self.alongside(36.5, 23.0), rules=narrowed) == ()
