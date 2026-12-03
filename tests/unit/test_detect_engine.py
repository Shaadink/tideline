"""Module 7: the detection engine and its rule set (feature M3).

The engine holds no rules, so these tests are about the three things it *is* responsible for:
every finding a detector returns is accounted for, the output is deterministic down to the alert
ids, and the rule version that produced a finding is stamped on it and on its identity.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.factories import T0_MS, track_points
from tideline.common.errors import ConfigError, ProofFailure
from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import (
    DetectionCode,
    Factor,
    Finding,
    Severity,
    merge_findings,
)
from tideline.detect.engine import DetectionEngine, DetectionReceipt, VesselEvidence
from tideline.detect.identity import IdentityObservation
from tideline.detect.rules import (
    RULES_PATH,
    RuleSet,
    clear_rules_cache,
    default_rules,
    parse_rules,
    read_rules,
    register_version,
)

pytestmark = pytest.mark.unit

STRAIT = {"lat": 55.6761, "lon": 12.5683}
OFFSHORE = {"lat": 24.0, "lon": 59.5}
RULES = default_rules()

ALPHA = "imo:9123453"
BETA = "imo:9234563"


def finding(**overrides: object) -> Finding:
    """A minimal valid finding."""
    base: dict[str, object] = {
        "code": DetectionCode.DARK_GAP,
        "vessel_key": ALPHA,
        "window_start_ms": T0_MS,
        "window_end_ms": T0_MS + MS_PER_HOUR,
        "rule_version": "detect/1",
        "factors": (Factor(name="gap", observed=3.0, threshold=2.0, unit="h"),),
    }
    base.update(overrides)
    return Finding(**base)  # type: ignore[arg-type]


class TestRuleSet:
    """Rules are data, validated at the boundary like any other input."""

    def test_the_bundled_file_parses(self) -> None:
        assert RULES.rule_version == "detect/1"
        assert RULES.version_number == 1
        assert RULES.description

    def test_the_bundled_file_is_the_one_on_disk(self) -> None:
        assert read_rules(RULES_PATH).digest() == RULES.digest()

    def test_the_digest_covers_every_threshold(self) -> None:
        changed = RULES.model_copy(
            update={"dark_gap": RULES.dark_gap.model_copy(update={"open_sea_hours": 5.0})}
        )
        assert changed.digest() != RULES.digest()

    def test_a_misspelt_threshold_is_refused(self) -> None:
        # Silently ignoring it would leave the detector on its default while the file says
        # otherwise, and the only symptom would be alerts nobody can explain.
        document = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8"))
        document["dark_gap"]["open_see_hours"] = 5.0
        with pytest.raises(ConfigError, match="invalid detection rules"):
            parse_rules(document)

    def test_thresholds_that_contradict_each_other_are_refused(self) -> None:
        document = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8"))
        document["dark_gap"]["risk_corridor_hours"] = 9.0
        with pytest.raises(ConfigError):
            parse_rules(document)

    def test_a_version_that_is_not_ordered_is_refused(self) -> None:
        document = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8"))
        document["rule_version"] = "experimental"
        with pytest.raises(ConfigError):
            parse_rules(document)

    def test_a_missing_file_names_itself(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="unreadable"):
            read_rules(tmp_path / "nope.yaml")

    def test_two_rule_sets_cannot_share_one_version(self) -> None:
        # An alert id is derived from the rule version, so two meanings for one version would
        # make two different judgements indistinguishable for ever.
        clear_rules_cache()
        try:
            register_version(RULES)
            impostor = RULES.model_copy(
                update={"loiter": RULES.loiter.model_copy(update={"max_speed_knots": 9.0})}
            )
            with pytest.raises(ConfigError, match="same rule_version"):
                register_version(impostor)
        finally:
            clear_rules_cache()

    def test_registering_the_same_rules_twice_is_fine(self) -> None:
        clear_rules_cache()
        try:
            register_version(RULES)
            register_version(RULES.model_copy())
        finally:
            clear_rules_cache()

    def test_derived_values_are_in_milliseconds(self) -> None:
        assert RULES.dark_gap.min_reportable_ms == RULES.dark_gap.min_reportable_minutes * 60_000
        assert RULES.sts.min_duration_ms == RULES.sts.min_duration_minutes * 60_000
        assert RULES.sts.max_separation_km == pytest.approx(RULES.sts.max_separation_m / 1000)

    def test_the_row_form_carries_the_version_and_the_digest(self) -> None:
        row = RULES.to_row()
        assert row["rule_version"] == "detect/1"
        assert row["rules_digest"] == RULES.digest()


class TestFindingIdentity:
    """What makes two findings the same finding."""

    def test_the_id_is_the_hull_the_window_start_and_the_version(self) -> None:
        first = finding()
        extended = finding(window_end_ms=T0_MS + 9 * MS_PER_HOUR)
        assert first.alert_id == extended.alert_id

    def test_a_different_start_is_a_different_finding(self) -> None:
        assert finding().alert_id != finding(window_start_ms=T0_MS + 1).alert_id

    def test_a_different_rule_version_is_a_different_finding(self) -> None:
        # Re-running under new rules must create a new finding rather than silently restating
        # an old one.
        assert finding().alert_id != finding(rule_version="detect/2").alert_id

    def test_a_different_code_is_a_different_finding(self) -> None:
        assert finding().alert_id != finding(code=DetectionCode.LOITERING).alert_id

    def test_a_finding_must_explain_itself(self) -> None:
        with pytest.raises(ValueError, match="explain"):
            finding(factors=())

    def test_a_window_cannot_end_before_it_starts(self) -> None:
        with pytest.raises(ValueError, match="ends before"):
            finding(window_end_ms=T0_MS - 1)

    def test_severity_can_be_raised_without_changing_identity(self) -> None:
        raised = finding().with_severity(Severity.HIGH)
        assert raised.alert_id == finding().alert_id
        assert raised.severity is Severity.HIGH

    def test_the_row_form_is_complete_enough_to_act_on(self) -> None:
        row = finding().to_row()
        assert row["alert_id"] == finding().alert_id
        assert row["window_start"].endswith("Z")
        assert row["factors"][0]["name"] == "gap"
        assert row["severity"] == "MEDIUM"


class TestMerge:
    """Combining what several detectors said."""

    def test_the_same_finding_twice_is_one_finding(self) -> None:
        assert len(merge_findings([finding(), finding()])) == 1

    def test_the_view_with_more_evidence_wins(self) -> None:
        short = finding(window_end_ms=T0_MS + MS_PER_HOUR)
        long = finding(window_end_ms=T0_MS + 5 * MS_PER_HOUR)
        assert merge_findings([short, long])[0].window_end_ms == long.window_end_ms
        assert merge_findings([long, short])[0].window_end_ms == long.window_end_ms

    def test_a_closed_window_beats_an_open_one(self) -> None:
        # An open window says the behaviour had not finished when the evidence ran out: that is
        # the least evidence, not the most.
        closed = finding()
        open_ended = finding(window_end_ms=None)
        assert merge_findings([open_ended, closed])[0].window_end_ms is not None

    def test_severity_never_falls_on_merge(self) -> None:
        high = finding(severity=Severity.HIGH, window_end_ms=T0_MS + MS_PER_HOUR)
        low = finding(severity=Severity.LOW, window_end_ms=T0_MS + 5 * MS_PER_HOUR)
        merged = merge_findings([high, low])[0]
        assert merged.severity is Severity.HIGH
        assert merged.window_end_ms == low.window_end_ms

    def test_the_order_is_never_incidental(self) -> None:
        later = finding(window_start_ms=T0_MS + MS_PER_HOUR)
        other = finding(vessel_key=BETA)
        assert [item.alert_id for item in merge_findings([later, other, finding()])] == [
            item.alert_id for item in merge_findings([finding(), later, other])
        ]


class TestEngine:
    """Running every detector over a batch."""

    def dark_hull(self) -> VesselEvidence:
        """A hull that went quiet in a monitored strait."""
        return VesselEvidence(
            vessel_key=ALPHA,
            track=tuple(track_points([{"minutes": 0, **STRAIT}, {"minutes": 200, **STRAIT}])),
            mmsi=219000001,
            ship_type=80,
        )

    def test_it_finds_what_the_detectors_find(self) -> None:
        result = DetectionEngine().evaluate([self.dark_hull()])
        assert result.of_code(DetectionCode.DARK_GAP)
        assert result.receipt.by_code["DARK_GAP"] == 1

    def test_every_finding_is_accounted_for(self) -> None:
        result = DetectionEngine().evaluate([self.dark_hull()])
        result.receipt.assert_conserved()
        assert result.receipt.unaccounted == 0
        assert result.receipt.published == len(result.findings)

    def test_two_runs_agree_exactly(self) -> None:
        hull = self.dark_hull()
        first = DetectionEngine().evaluate([hull])
        second = DetectionEngine().evaluate([hull])
        assert [item.alert_id for item in first.findings] == [
            item.alert_id for item in second.findings
        ]
        assert first.to_rows() == second.to_rows()

    def test_every_finding_carries_the_rule_version(self) -> None:
        result = DetectionEngine().evaluate([self.dark_hull()])
        assert result.findings
        assert {item.rule_version for item in result.findings} == {RULES.rule_version}

    def test_a_minimum_severity_suppresses_rather_than_loses(self) -> None:
        # Suppression is a recorded outcome, not a silent drop: the counts still add up.
        engine = DetectionEngine(min_severity=Severity.HIGH)
        result = engine.evaluate([self.dark_hull()])
        result.receipt.assert_conserved()
        assert result.receipt.suppressed > 0
        assert all(item.severity >= Severity.HIGH for item in result.findings)

    def test_the_pairwise_detector_runs_across_hulls(self) -> None:
        alongside = [
            VesselEvidence(
                vessel_key=key,
                track=tuple(
                    track_points(
                        [
                            {
                                "minutes": index * 15,
                                "lat": OFFSHORE["lat"] + offset,
                                "lon": OFFSHORE["lon"],
                                "sog": 0.5,
                            }
                            for index in range(7)
                        ],
                        mmsi=mmsi,
                    )
                ),
                mmsi=mmsi,
            )
            for key, offset, mmsi in ((ALPHA, 0.0, 219000001), (BETA, 0.002, 352000001))
        ]
        result = DetectionEngine().evaluate(alongside)
        meetings = result.of_code(DetectionCode.STS_MEETING)
        assert len(meetings) == 2
        assert {item.vessel_key for item in meetings} == {ALPHA, BETA}

    def test_one_hull_alone_never_produces_a_meeting(self) -> None:
        result = DetectionEngine().evaluate([self.dark_hull()])
        assert result.of_code(DetectionCode.STS_MEETING) == ()

    def test_identity_evidence_is_used_when_supplied(self) -> None:
        hull = VesselEvidence(
            vessel_key=ALPHA,
            track=(),
            identity=(
                IdentityObservation(
                    event_id="a",
                    event_ts_ms=T0_MS,
                    imo=9123453,
                    vessel_name="NORDIC DAWN",
                    mmsi=219000001,
                    flag="DK",
                    call_sign="OZSV",
                    lat=24.0,
                    lon=59.5,
                ),
                IdentityObservation(
                    event_id="b",
                    event_ts_ms=T0_MS + 2 * MS_PER_HOUR,
                    imo=9123453,
                    vessel_name="SEA PHOENIX",
                    mmsi=352000001,
                    flag="PA",
                    call_sign="3EXX9",
                    lat=24.0,
                    lon=59.5,
                ),
            ),
        )
        result = DetectionEngine().evaluate([hull])
        assert result.of_code(DetectionCode.IDENTITY_CHANGE)

    def test_an_empty_batch_is_quiet_and_still_conserves(self) -> None:
        result = DetectionEngine().evaluate([])
        assert result.findings == ()
        result.receipt.assert_conserved()

    def test_a_hull_with_nothing_to_judge_is_skipped(self) -> None:
        result = DetectionEngine().evaluate([VesselEvidence(vessel_key=ALPHA, track=())])
        assert result.findings == ()

    def test_findings_can_be_filtered_by_hull_and_by_code(self) -> None:
        result = DetectionEngine().evaluate([self.dark_hull()])
        assert result.for_vessel(ALPHA) == result.findings
        assert result.for_vessel(BETA) == ()

    def test_the_engine_declares_every_code_it_can_raise(self) -> None:
        codes = DetectionEngine().codes
        assert DetectionCode.DARK_GAP in codes
        assert DetectionCode.DATA_QUALITY in codes
        assert len(set(codes)) == len(codes)


class TestReceipt:
    """Accounting for findings, the way the ingest boundary accounts for rows."""

    def test_a_lost_finding_is_a_proof_failure(self) -> None:
        with pytest.raises(ProofFailure, match="lost a finding"):
            DetectionReceipt(produced=3, published=1).assert_conserved()

    def test_receipts_add_up(self) -> None:
        total = DetectionReceipt(produced=2, published=2, by_code={"DARK_GAP": 2}) + (
            DetectionReceipt(produced=1, suppressed=1, by_code={"LOITERING": 1})
        )
        assert total.produced == 3
        assert total.accounted == 3
        assert total.by_code == {"DARK_GAP": 2, "LOITERING": 1}
        total.assert_conserved()


class TestRuleOverrides:
    """A different rule set gives a different answer, and says so."""

    def test_a_stricter_threshold_finds_more(self) -> None:
        document = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8"))
        document["rule_version"] = "detect/99"
        document["dark_gap"]["risk_corridor_hours"] = 1.0
        strict: RuleSet = parse_rules(document)
        track = tuple(track_points([{"minutes": 0, **STRAIT}, {"minutes": 90, **STRAIT}]))
        hull = VesselEvidence(vessel_key=ALPHA, track=track, mmsi=219000001)
        assert DetectionEngine().evaluate([hull]).of_code(DetectionCode.DARK_GAP) == ()
        strict_result = DetectionEngine(rules=strict).evaluate([hull])
        assert strict_result.of_code(DetectionCode.DARK_GAP)
        assert strict_result.findings[0].rule_version == "detect/99"
