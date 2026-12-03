"""Module 7: publishing findings to Gold (feature M3).

The detectors are tested elsewhere; what is tested here is the boundary between a finding and a
published alert. Three claims matter and each has a failure mode that would survive every other
test in the suite: re-deriving a window must not version it again, a window that scrolled out of
the retained track must not be withdrawn, and the alert id Gold stores must be the id the finding
computed.
"""

from __future__ import annotations

import json

import pytest

from tests.factories import track_points
from tideline.common.timeutil import MS_PER_HOUR
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.detect.engine import DetectionEngine, VesselEvidence
from tideline.detect.publish import (
    DEFAULT_EXCLUDED_CODES,
    AlertPublisher,
    AlertPublishReceipt,
    alert_effect,
)
from tideline.streaming.late_correction import CorrectionReason, LateCorrector
from tideline.streaming.sinks import InMemoryVersionedSink

pytestmark = pytest.mark.unit

OPEN_SEA = {"lat": 30.0, "lon": -40.0}
STRAIT = {"lat": 55.6761, "lon": 12.5683}
ROTTERDAM = {"lat": 51.92, "lon": 4.48}


def publisher(**kwargs: object) -> AlertPublisher:
    """A publisher over a fresh in-memory sink."""
    return AlertPublisher(LateCorrector(InMemoryVersionedSink()), **kwargs)  # type: ignore[arg-type]


def a_finding(
    *,
    code: DetectionCode = DetectionCode.LOITERING,
    vessel_key: str = "imo:9123453",
    window_start_ms: int = 1_700_000_000_000,
    window_end_ms: int | None = 1_700_000_000_000 + 8 * MS_PER_HOUR,
    severity: Severity = Severity.MEDIUM,
    scope: str = "",
    observed: float = 8.0,
) -> Finding:
    """One finding, with only what the publisher reads filled in."""
    return Finding(
        code=code,
        vessel_key=vessel_key,
        window_start_ms=window_start_ms,
        window_end_ms=window_end_ms,
        rule_version="detect/1",
        severity=severity,
        mmsi=219000001,
        scope=scope,
        factors=(Factor(name="duration", observed=observed, threshold=6.0, unit=" h"),),
        context={"note": "test"},
    )


class TestEffectShape:
    """What a finding becomes."""

    def test_the_identity_is_the_finding_s_own_alert_id(self) -> None:
        finding = a_finding()
        effect = alert_effect(finding)
        assert effect.effect_id == finding.alert_id
        assert effect.code == str(finding.code)
        assert effect.subject_key == finding.vessel_key
        # Keyed on the window start, exactly as the finding is: an alert whose row moved when the
        # window closed would be a second alert about one behaviour.
        assert effect.event_ts_ms == finding.window_start_ms

    def test_the_payload_carries_the_explanation(self) -> None:
        effect = alert_effect(a_finding())
        assert effect.payload["severity"] == "MEDIUM"
        assert effect.payload["rule_version"] == "detect/1"
        assert effect.payload["factors"][0]["name"] == "duration"
        # The id is the key, not payload: carrying it twice invites the two copies to disagree.
        assert "alert_id" not in effect.payload
        json.dumps(effect.to_row())


class TestPublishing:
    """What reaches Gold."""

    def test_a_finding_becomes_one_live_alert(self) -> None:
        gold = publisher()
        finding = a_finding()
        receipt = gold.publish([finding])
        assert receipt.published == (finding.alert_id,)
        assert receipt.changed == 1
        assert receipt.unaccounted == 0
        live = gold.live_alerts()
        assert len(live) == 1
        assert live[0].effect_id == finding.alert_id
        assert live[0].version == 1
        gold.sink.assert_no_duplicate_effects()

    def test_re_deriving_the_same_finding_publishes_nothing(self) -> None:
        # The detectors run over a retained track, so every micro-batch re-derives every open
        # window. A version per pass would turn one silence into a hundred statements of itself.
        gold = publisher()
        finding = a_finding()
        gold.publish([finding])
        receipt = gold.publish([finding])
        assert receipt.unchanged == (finding.alert_id,)
        assert receipt.changed == 0
        assert gold.live_alerts()[0].version == 1
        assert len(gold.sink.all_rows()) == 1

    def test_a_changed_finding_is_a_new_version_of_the_same_alert(self) -> None:
        gold = publisher()
        first = a_finding()
        gold.publish([first])
        longer = a_finding(
            window_end_ms=first.window_start_ms + 30 * MS_PER_HOUR,
            severity=Severity.HIGH,
            observed=30.0,
        )
        receipt = gold.publish([longer])
        assert receipt.revised == (longer.alert_id,)
        assert longer.alert_id == first.alert_id
        live = gold.live_alerts()
        assert len(live) == 1
        assert live[0].version == 2
        assert live[0].payload["severity"] == "HIGH"
        gold.sink.assert_no_duplicate_effects()

    def test_two_findings_in_one_window_stay_apart(self) -> None:
        # Different scopes, same hull, same instant: two zones, two alerts.
        gold = publisher()
        first = a_finding(code=DetectionCode.ZONE_ENTRY, scope="danish-straits")
        second = a_finding(code=DetectionCode.ZONE_ENTRY, scope="baltic-proper")
        receipt = gold.publish([first, second])
        assert len(receipt.published) == 2
        assert len(gold.live_alerts()) == 2

    def test_the_correction_trail_records_why(self) -> None:
        gold = publisher()
        gold.publish([a_finding()], reason=CorrectionReason.RULE_CHANGE, detail={"run": "r1"})
        correction = gold.corrector.log.corrections()[0]
        assert correction.reason is CorrectionReason.RULE_CHANGE
        assert correction.detail["run"] == "r1"
        assert gold.verify() == 1

    def test_the_receipt_accounts_for_every_finding(self) -> None:
        gold = publisher()
        findings = [a_finding(), a_finding(code=DetectionCode.DARK_GAP)]
        receipt = gold.publish(findings)
        assert receipt.offered == 2
        assert receipt.accounted == 2
        assert receipt.unaccounted == 0
        assert receipt.to_row()["excluded"] == 1

    def test_a_receipt_that_does_not_add_up_is_refused(self) -> None:
        from tideline.common.errors import ProofFailure

        with pytest.raises(ProofFailure, match="did not account"):
            AlertPublishReceipt(offered=3, published=("a",)).assert_conserved()


class TestSilenceIsSomeoneElses:
    """Dark gaps belong to the streaming lifecycle."""

    def test_dark_gaps_are_excluded_by_default(self) -> None:
        gold = publisher()
        finding = a_finding(code=DetectionCode.DARK_GAP)
        receipt = gold.publish([finding])
        assert receipt.excluded == (finding.alert_id,)
        assert gold.live_alerts() == ()
        assert DetectionCode.DARK_GAP in DEFAULT_EXCLUDED_CODES

    def test_a_replay_can_take_them_back(self) -> None:
        # A backfill with no live processor behind it has to publish silence itself, or the
        # replayed day would have no dark windows at all.
        gold = publisher(excluded_codes=frozenset())
        finding = a_finding(code=DetectionCode.DARK_GAP)
        receipt = gold.publish([finding])
        assert receipt.published == (finding.alert_id,)
        assert gold.codes_published() == ("DARK_GAP",)


class TestWithdrawal:
    """Taking an alert back."""

    def test_a_withdrawn_alert_stops_being_asserted(self) -> None:
        gold = publisher()
        finding = a_finding()
        gold.publish([finding])
        receipt = gold.withdraw(finding, detail={"why": "late position filled the hole"})
        assert receipt.revised == (finding.alert_id,)
        assert gold.live_alerts() == ()
        # Withdrawn, not deleted: the row stays, marked, because an alert a customer already
        # acted on must remain answerable for.
        assert len(gold.sink.all_rows()) == 2
        assert gold.sink.current(finding.alert_id, str(finding.code)) is not None

    def test_withdrawing_twice_says_nothing_new(self) -> None:
        gold = publisher()
        finding = a_finding()
        gold.publish([finding])
        gold.withdraw(finding)
        receipt = gold.withdraw(finding)
        assert receipt.unchanged == (finding.alert_id,)
        assert len(gold.sink.all_rows()) == 2

    def test_withdrawing_what_was_never_published_is_not_an_error(self) -> None:
        gold = publisher()
        receipt = gold.withdraw(a_finding())
        assert receipt.changed == 0
        assert gold.live_alerts() == ()

    def test_absence_from_a_later_run_withdraws_nothing(self) -> None:
        # The retained track moves on. A window that is no longer re-derived has not been
        # disproved, and inferring a retraction from silence would delete true findings.
        gold = publisher()
        finding = a_finding()
        gold.publish([finding])
        receipt = gold.publish([])
        assert receipt.offered == 0
        assert len(gold.live_alerts()) == 1


class TestEndToEnd:
    """The engine's own output, published."""

    def _evidence(self) -> list[VesselEvidence]:
        """Two hulls whose tracks between them exercise most of the detectors."""
        first = track_points(
            [
                {"minutes": 0, **ROTTERDAM, "sog": 0.4, "draught": 7.0},
                {"minutes": 180, **ROTTERDAM, "sog": 0.3, "draught": 7.0},
                {"minutes": 300, **STRAIT, "sog": 11.0, "draught": 7.0},
                {"minutes": 420, **STRAIT, "sog": 10.0, "draught": 7.0},
                {"minutes": 600, **OPEN_SEA, "sog": 0.5, "draught": 7.0},
                {"minutes": 615, **OPEN_SEA, "sog": 0.5, "draught": 7.0},
                {"minutes": 630, **OPEN_SEA, "sog": 0.4, "draught": 7.0},
                {"minutes": 645, **OPEN_SEA, "sog": 0.4, "draught": 7.0},
                {"minutes": 660, **OPEN_SEA, "sog": 0.5, "draught": 7.0},
                {"minutes": 1_000, **OPEN_SEA, "sog": 0.5, "draught": 13.0},
            ],
            mmsi=219000001,
        )
        second = track_points(
            [
                {"minutes": 600, **OPEN_SEA, "sog": 0.5, "draught": 9.0},
                {"minutes": 615, **OPEN_SEA, "sog": 0.4, "draught": 9.0},
                {"minutes": 630, **OPEN_SEA, "sog": 0.5, "draught": 9.0},
                {"minutes": 645, **OPEN_SEA, "sog": 0.4, "draught": 9.0},
                {"minutes": 660, **OPEN_SEA, "sog": 0.6, "draught": 9.0},
                {"minutes": 1_000, **OPEN_SEA, "sog": 0.6, "draught": 9.0},
            ],
            mmsi=219000002,
        )
        return [
            VesselEvidence(
                vessel_key="imo:9123453", track=tuple(first), mmsi=219000001, ship_type=80
            ),
            VesselEvidence(
                vessel_key="imo:9074729", track=tuple(second), mmsi=219000002, ship_type=80
            ),
        ]

    def test_several_alert_types_reach_gold_from_one_evaluation(self) -> None:
        gold = publisher()
        result = DetectionEngine().evaluate(self._evidence())
        receipt = gold.publish(result)
        assert receipt.unaccounted == 0
        assert receipt.changed > 0
        codes = set(gold.codes_published())
        assert {"PORT_CALL", "ZONE_ENTRY", "LOITERING", "STS_MEETING"} <= codes
        assert all(row["payload"]["factors"] for row in gold.alert_rows())
        json.dumps(gold.alert_rows())
        gold.sink.assert_no_duplicate_effects()

    def test_publishing_the_same_evaluation_twice_changes_nothing(self) -> None:
        gold = publisher()
        result = DetectionEngine().evaluate(self._evidence())
        gold.publish(result)
        before = gold.alert_rows()
        receipt = gold.publish(DetectionEngine().evaluate(self._evidence()))
        assert receipt.changed == 0
        assert len(receipt.unchanged) + len(receipt.excluded) == receipt.offered
        assert gold.alert_rows() == before
        gold.sink.assert_no_duplicate_effects()

    def test_every_published_alert_keeps_its_finding_s_id(self) -> None:
        gold = publisher()
        result = DetectionEngine().evaluate(self._evidence())
        gold.publish(result)
        expected = {
            finding.alert_id
            for finding in result.findings
            if finding.code not in DEFAULT_EXCLUDED_CODES
        }
        assert {effect.effect_id for effect in gold.live_alerts()} == expected
