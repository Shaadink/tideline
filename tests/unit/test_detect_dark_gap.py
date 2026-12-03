"""Module 7: the dark-gap detector (feature M3).

The rule that matters most, so the tests pin three separate things: that the threshold follows the
water the vessel is in, that a gap is measured and graded correctly, and - the one that would be
easiest to get quietly wrong - that this batch answer agrees with the streaming processor's live
answer over the same track. Two components that implement one rule twice are two components that
will eventually disagree.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS, envelope, track_points
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.dark_gap import (
    DarkGapDetector,
    OutageWindow,
    threshold_ms_for,
)
from tideline.detect.rules import default_rules
from tideline.streaming.silver import SilverNormaliser
from tideline.streaming.vessel_processor import TrackPoint, VesselEventKind, VesselProcessor

pytestmark = pytest.mark.unit

# A monitored chokepoint: two hours.
STRAIT = {"lat": 55.6761, "lon": 12.5683}
# Open water in the North Sea: four hours.
OPEN_SEA = {"lat": 56.5, "lon": 3.0}

RULES = default_rules()


def gap_track(
    *, gap_minutes: float, where: dict[str, float], **overrides: object
) -> list[TrackPoint]:
    """Two positions with a gap of the requested length between them."""
    return track_points(
        [
            {"minutes": 0, **where, **overrides},
            {"minutes": gap_minutes, **where, **overrides},
        ]
    )


class TestThreshold:
    """Which threshold applies where."""

    def test_a_monitored_strait_is_two_hours(self) -> None:
        point = gap_track(gap_minutes=1, where=STRAIT)[0]
        assert threshold_ms_for(point) == 2 * MS_PER_HOUR
        assert "danish-straits" in point.zone_ids

    def test_open_water_is_four_hours(self) -> None:
        point = gap_track(gap_minutes=1, where=OPEN_SEA)[0]
        assert threshold_ms_for(point) == 4 * MS_PER_HOUR

    def test_a_moored_hull_offshore_gets_the_moored_threshold(self) -> None:
        point = gap_track(gap_minutes=1, where=OPEN_SEA, sog=0.0, nav_status=5)[0]
        assert point.moored
        assert threshold_ms_for(point) == 6 * MS_PER_HOUR

    def test_a_corridor_beats_being_moored(self) -> None:
        # A tanker sitting still in a monitored strait with its transmitter off is exactly what
        # the corridor threshold exists for; the moored allowance must not override it.
        point = gap_track(gap_minutes=1, where=STRAIT, sog=0.0, nav_status=5)[0]
        assert point.moored
        assert threshold_ms_for(point) == 2 * MS_PER_HOUR


class TestDetection:
    """What is reported, and what is not."""

    def test_a_gap_past_the_threshold_is_reported(self) -> None:
        track = gap_track(gap_minutes=150, where=STRAIT)
        findings = DarkGapDetector().detect(track, vessel_key="imo:9123453", mmsi=219000001)
        assert len(findings) == 1
        finding = findings[0]
        assert finding.code is DetectionCode.DARK_GAP
        assert finding.window_start_ms == track[0].event_ts_ms
        assert finding.window_end_ms == track[1].event_ts_ms
        assert finding.duration_ms == 150 * MS_PER_MINUTE
        assert finding.mmsi == 219000001

    def test_a_gap_under_the_threshold_is_not(self) -> None:
        assert DarkGapDetector().detect(gap_track(gap_minutes=110, where=STRAIT)) == ()

    def test_the_same_gap_offshore_is_not_reported(self) -> None:
        # 150 minutes is a finding in a two-hour corridor and unremarkable in open water.
        assert DarkGapDetector().detect(gap_track(gap_minutes=150, where=OPEN_SEA)) == ()

    def test_reporting_jitter_is_never_a_finding(self) -> None:
        assert DarkGapDetector().detect(gap_track(gap_minutes=9, where=STRAIT)) == ()

    def test_the_finding_explains_itself(self) -> None:
        findings = DarkGapDetector().detect(gap_track(gap_minutes=150, where=STRAIT))
        factor = findings[0].factor("gap")
        assert factor is not None
        assert factor.observed == pytest.approx(2.5)
        assert factor.threshold == pytest.approx(2.0)
        assert findings[0].factor("zone") is not None
        assert "DARK_GAP" in findings[0].explain()

    def test_the_last_known_position_is_carried(self) -> None:
        # An investigator's first question is "where was it last seen?", and an evidence pack
        # that cannot answer it from the finding alone is not evidence.
        finding = DarkGapDetector().detect(gap_track(gap_minutes=150, where=STRAIT))[0]
        assert finding.context["last_lat"] == pytest.approx(STRAIT["lat"])
        assert finding.context["last_lon"] == pytest.approx(STRAIT["lon"])
        assert finding.context["threshold_ms"] == 2 * MS_PER_HOUR

    @pytest.mark.parametrize(
        ("gap_minutes", "expected"),
        [(130, Severity.LOW), (200, Severity.MEDIUM), (400, Severity.HIGH)],
    )
    def test_severity_rises_with_the_multiple_of_the_threshold(
        self, gap_minutes: float, expected: Severity
    ) -> None:
        finding = DarkGapDetector().detect(gap_track(gap_minutes=gap_minutes, where=STRAIT))[0]
        assert finding.severity is expected

    def test_several_gaps_in_one_track_are_each_reported(self) -> None:
        track = track_points(
            [
                {"minutes": 0, **STRAIT},
                {"minutes": 200, **STRAIT},
                {"minutes": 210, **STRAIT},
                {"minutes": 500, **STRAIT},
            ]
        )
        findings = DarkGapDetector().detect(track, vessel_key="imo:9123453")
        assert len(findings) == 2
        assert [finding.duration_ms for finding in findings] == [
            200 * MS_PER_MINUTE,
            290 * MS_PER_MINUTE,
        ]

    def test_an_unordered_track_gives_the_same_answer(self) -> None:
        track = gap_track(gap_minutes=150, where=STRAIT)
        forwards = DarkGapDetector().detect(track)
        backwards = DarkGapDetector().detect(list(reversed(track)))
        assert [finding.alert_id for finding in forwards] == [
            finding.alert_id for finding in backwards
        ]


class TestTrailingSilence:
    """The gap that has not ended yet is the one that matters."""

    def test_a_hull_still_dark_is_reported_as_open_ended(self) -> None:
        track = track_points([{"minutes": 0, **STRAIT}])
        findings = DarkGapDetector().detect(
            track, vessel_key="imo:9123453", until_ms=T0_MS + 5 * MS_PER_HOUR
        )
        assert len(findings) == 1
        assert findings[0].is_open_ended
        assert findings[0].window_end_ms is None
        assert findings[0].context["open_ended"] is True

    def test_without_an_until_the_trailing_gap_is_not_invented(self) -> None:
        # The detector must not assume the evidence ends at "now": a replay of last month's data
        # would otherwise report every hull in it as currently dark.
        assert DarkGapDetector().detect(track_points([{"minutes": 0, **STRAIT}])) == ()

    def test_an_open_ended_finding_keeps_its_identity_when_it_closes(self) -> None:
        # The id is keyed on the window start, so confirming or closing the gap later must not
        # mint a second alert for the same silence.
        start = track_points([{"minutes": 0, **STRAIT}])
        opened = DarkGapDetector().detect(
            start, vessel_key="imo:9123453", until_ms=T0_MS + 5 * MS_PER_HOUR
        )[0]
        closed = DarkGapDetector().detect(
            gap_track(gap_minutes=300, where=STRAIT), vessel_key="imo:9123453"
        )[0]
        assert opened.alert_id == closed.alert_id
        assert opened.window_end_ms is None
        assert closed.window_end_ms is not None


class TestProviderOutages:
    """A feed that stopped is not a vessel that went dark."""

    def test_a_gap_inside_an_outage_is_not_the_vessel_s_fault(self) -> None:
        track = gap_track(gap_minutes=300, where=STRAIT)
        outage = OutageWindow(
            source="dma", from_ts_ms=T0_MS - MS_PER_MINUTE, to_ts_ms=T0_MS + 300 * MS_PER_MINUTE
        )
        assert DarkGapDetector().detect(track, outages=[outage]) == ()

    def test_a_gap_outside_every_outage_still_counts(self) -> None:
        track = gap_track(gap_minutes=300, where=STRAIT)
        elsewhere = OutageWindow(
            source="dma",
            from_ts_ms=T0_MS + 20 * MS_PER_HOUR,
            to_ts_ms=T0_MS + 21 * MS_PER_HOUR,
        )
        assert len(DarkGapDetector().detect(track, outages=[elsewhere])) == 1

    def test_the_grace_window_covers_a_gap_that_starts_just_before_the_outage(self) -> None:
        # A feed does not stop cleanly: the last message before an outage arrives minutes before
        # anyone notices, and attributing that gap to the vessel would be the first false alert
        # of every outage.
        track = gap_track(gap_minutes=300, where=STRAIT)
        grace = RULES.dark_gap.provider_outage_grace_ms
        outage = OutageWindow(
            source="dma",
            from_ts_ms=T0_MS + grace - MS_PER_MINUTE,
            to_ts_ms=T0_MS + 300 * MS_PER_MINUTE,
        )
        assert DarkGapDetector().detect(track, outages=[outage]) == ()


class TestAgreementWithTheProcessor:
    """The batch rule and the streaming rule must be one rule."""

    def test_both_find_the_same_gap_over_the_same_track(self) -> None:
        # The processor needs a warm-up: a hull on MMSI probation is not trusted to go dark.
        warmup = [{"minutes": -2, **STRAIT}, {"minutes": -1, **STRAIT}, {"minutes": 0, **STRAIT}]
        normaliser = SilverNormaliser()
        processor = VesselProcessor()
        for spec in warmup:
            processor.handle(
                normaliser.normalise(
                    envelope(
                        event_ts_ms=T0_MS + int(float(spec["minutes"]) * MS_PER_MINUTE),
                        lat=STRAIT["lat"],
                        lon=STRAIT["lon"],
                    )
                )
            )
        # Time passes with nothing arriving: the timers fire and the silence is confirmed.
        timers = processor.advance_watermark(T0_MS + 140 * MS_PER_MINUTE)
        confirmed = [
            event for event in timers.events if event.kind is VesselEventKind.SILENCE_CONFIRMED
        ]
        assert confirmed, "the processor must open and confirm the gap"

        # The same track, judged in batch.
        batch = DarkGapDetector().detect(
            track_points([*warmup, {"minutes": 150, **STRAIT}]),
            vessel_key=confirmed[0].vessel_key,
        )
        assert len(batch) == 1, [finding.explain() for finding in batch]
        assert batch[0].window_start_ms == confirmed[0].context["last_position_ts_ms"]
        assert batch[0].context["threshold_ms"] == confirmed[0].threshold_ms
