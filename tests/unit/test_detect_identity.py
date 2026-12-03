"""Module 7: identity change (feature M3).

The hard part of this rule is everything it must *not* report. Reflagging is lawful, names change
at sale, and AIS static messages routinely arrive with fields missing. The tests below are mostly
about those cases, because a detector that cries wolf at every incomplete message is worse than
no detector: it teaches the desk to ignore the real one.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS
from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Severity
from tideline.detect.identity import (
    IdentityDetector,
    IdentityObservation,
    changes_between,
)
from tideline.detect.rules import default_rules

pytestmark = pytest.mark.unit

RULES = default_rules()
# Mid Indian Ocean: far from any port in the bundled dataset.
AT_SEA = {"lat": 10.0, "lon": 65.0}
# Alongside in Rotterdam.
IN_PORT = {"lat": 51.92, "lon": 4.48}


def observation(
    *,
    hours: float = 0.0,
    imo: int | None = 9123453,
    mmsi: int | None = 219000001,
    vessel_name: str | None = "NORDIC DAWN",
    call_sign: str | None = "OZSV",
    flag: str | None = "DK",
    ship_type: int | None = 80,
    where: dict[str, float] | None = None,
) -> IdentityObservation:
    """One static report."""
    place = AT_SEA if where is None else where
    return IdentityObservation(
        event_id=f"e{int(hours * 60):06d}",
        event_ts_ms=T0_MS + int(hours * MS_PER_HOUR),
        imo=imo,
        mmsi=mmsi,
        vessel_name=vessel_name,
        call_sign=call_sign,
        flag=flag,
        ship_type=ship_type,
        lat=place["lat"],
        lon=place["lon"],
    )


class TestComparison:
    """What counts as a change at all."""

    def test_a_renamed_hull_shows_one_change(self) -> None:
        changes = changes_between(observation(), observation(hours=1, vessel_name="SEA PHOENIX"))
        assert [change.attribute for change in changes] == ["vessel_name"]

    def test_case_and_spacing_are_not_changes(self) -> None:
        assert (
            changes_between(observation(), observation(hours=1, vessel_name=" nordic  dawn ")) == ()
        )

    def test_a_field_that_went_missing_is_not_a_change(self) -> None:
        # Static messages arrive incomplete all the time; treating that as a renaming would make
        # every feed hiccup look like evasion.
        assert changes_between(observation(), observation(hours=1, vessel_name=None)) == ()
        assert changes_between(observation(), observation(hours=1, call_sign=None)) == ()

    def test_a_field_that_appeared_is_not_a_change_either(self) -> None:
        assert changes_between(observation(flag=None), observation(hours=1, flag="PA")) == ()

    def test_several_attributes_are_each_listed(self) -> None:
        changes = changes_between(
            observation(),
            observation(hours=1, mmsi=352000001, vessel_name="SEA PHOENIX", flag="PA"),
        )
        assert {change.attribute for change in changes} == {"mmsi", "vessel_name", "flag"}


class TestDetection:
    """What is reported, and how hard."""

    def test_a_single_change_is_reported_but_graded_low(self) -> None:
        findings = IdentityDetector().detect(
            [
                observation(where=IN_PORT),
                observation(hours=1, vessel_name="SEA PHOENIX", where=IN_PORT),
            ],
            vessel_key="imo:9123453",
        )
        assert len(findings) == 1
        assert findings[0].code is DetectionCode.IDENTITY_CHANGE
        assert findings[0].severity is Severity.LOW

    def test_three_changes_at_once_are_graded_high(self) -> None:
        findings = IdentityDetector().detect(
            [
                observation(),
                observation(hours=2, mmsi=352000001, vessel_name="SEA PHOENIX", call_sign="3EXX9"),
            ],
            vessel_key="imo:9123453",
        )
        assert findings[0].severity is Severity.HIGH
        factor = findings[0].factor("attributes_changed")
        assert factor is not None
        assert factor.observed == 3

    def test_a_change_at_sea_is_graded_above_the_same_change_in_port(self) -> None:
        at_sea = IdentityDetector().detect(
            [observation(), observation(hours=2, vessel_name="SEA PHOENIX")]
        )[0]
        in_port = IdentityDetector().detect(
            [
                observation(where=IN_PORT),
                observation(hours=2, vessel_name="SEA PHOENIX", where=IN_PORT),
            ]
        )[0]
        assert at_sea.severity > in_port.severity
        assert at_sea.context["at_sea"] is True
        assert in_port.context["at_sea"] is False

    def test_a_watch_listed_flag_is_called_out(self) -> None:
        findings = IdentityDetector().detect(
            [observation(where=IN_PORT), observation(hours=2, flag="IR", where=IN_PORT)]
        )
        factor = findings[0].factor("watch_flag")
        assert factor is not None
        assert "IR" in str(factor.observed)
        assert findings[0].severity is Severity.MEDIUM

    def test_a_watch_listed_flag_at_sea_is_high(self) -> None:
        findings = IdentityDetector().detect([observation(), observation(hours=2, flag="RU")])
        assert findings[0].severity is Severity.HIGH

    def test_changes_close_together_are_one_finding(self) -> None:
        # A hull that changes its name, then its call sign, then its MMSI over an afternoon has
        # done one thing.
        findings = IdentityDetector().detect(
            [
                observation(),
                observation(hours=1, vessel_name="SEA PHOENIX"),
                observation(hours=2, vessel_name="SEA PHOENIX", call_sign="3EXX9"),
                observation(hours=3, vessel_name="SEA PHOENIX", call_sign="3EXX9", mmsi=352000001),
            ],
            vessel_key="imo:9123453",
        )
        assert len(findings) == 1
        assert len(findings[0].context["changes"]) == 3
        assert findings[0].severity is Severity.HIGH

    def test_changes_far_apart_are_separate_findings(self) -> None:
        later = RULES.identity.coalesce_hours + 10
        findings = IdentityDetector().detect(
            [
                observation(),
                observation(hours=1, vessel_name="SEA PHOENIX"),
                observation(hours=later, vessel_name="SEA PHOENIX", call_sign="3EXX9"),
            ],
            vessel_key="imo:9123453",
        )
        assert len(findings) == 2
        assert {finding.alert_id for finding in findings} == {
            findings[0].alert_id,
            findings[1].alert_id,
        }

    def test_an_unchanged_history_produces_nothing(self) -> None:
        assert IdentityDetector().detect([observation(), observation(hours=5)]) == ()

    def test_a_single_observation_produces_nothing(self) -> None:
        assert IdentityDetector().detect([observation()]) == ()

    def test_the_imo_anchor_is_carried(self) -> None:
        finding = IdentityDetector().detect(
            [observation(), observation(hours=2, vessel_name="SEA PHOENIX")]
        )[0]
        assert finding.context["imo"] == 9123453
        factor = finding.factor("imo")
        assert factor is not None
        assert factor.observed == 9123453

    def test_the_evidence_ids_are_the_observations_that_changed(self) -> None:
        finding = IdentityDetector().detect(
            [observation(), observation(hours=2, vessel_name="SEA PHOENIX")]
        )[0]
        assert finding.evidence_event_ids == ("e000120",)
