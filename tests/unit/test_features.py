"""Module 13: what a risk score is computed from (feature M6).

The features are where a scoring system tells its first lie, and it is always the same lie:
treating "we do not know" as "nothing happened". A hull nobody inspected has a detention count
of *unknown*, not zero, and a system that cannot tell the difference rewards the fleet that
avoids inspection - which is exactly the fleet this product exists to find.

The other thing tested hard here is time. A feature vector is built *as at* a moment in valid
time and *known at* a moment in system time, and the window is closed on both ends: a finding
from four years ago and a finding dated next week must both stay out of today's answer, or a
score stops being reproducible the moment anything is restated.
"""

from __future__ import annotations

import pytest

from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
)
from tideline.scoring.features import (
    BEHAVIOUR_CODES,
    FEATURE_ORDER,
    VesselObservation,
    build_features,
)

pytestmark = pytest.mark.unit

HULL = "imo:9074729"
NOW_MS = 1_796_000_000_000  # a fixed instant; nothing here reads a clock


def finding(
    *,
    code: DetectionCode = DetectionCode.DARK_GAP,
    days_ago: float = 10.0,
    severity: Severity = Severity.MEDIUM,
    scope: str = "",
) -> Finding:
    """One finding at a stated age."""
    start = NOW_MS - int(days_ago * MS_PER_DAY)
    return Finding(
        code=code,
        vessel_key=HULL,
        window_start_ms=start,
        window_end_ms=start + 3_600_000,
        rule_version="detect/1",
        severity=severity,
        scope=scope,
        factors=(Factor(name="test", observed=1),),
    )


def designation(
    *,
    subject_key: str = "uk:SYN0001",
    list_id: ListId = ListId.UK_SANCTIONS,
    programme: str = "SYN",
    measure: Measure = Measure.VESSEL_BLOCKING,
    valid_from_ms: int = NOW_MS - 90 * MS_PER_DAY,
    valid_to_ms: int = SENTINEL_END_MS,
) -> SanctionsAssertion:
    """One designation in the ledger's shape."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(f"{subject_key}{programme}{valid_from_ms}".encode())[:32],
        list_id=list_id,
        snapshot_hash="a" * 64,
        subject_key=subject_key,
        subject_type=SubjectType.VESSEL,
        subject_name="NORDIC EMBER",
        imo=9074729,
        programme=programme,
        measure=measure,
        valid_from_ms=valid_from_ms,
        valid_to_ms=valid_to_ms,
        system_from_ms=valid_from_ms,
        system_to_ms=SENTINEL_END_MS,
        source=str(list_id),
        source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        licence="ogl-3.0",
    )


def observation(**overrides: object) -> VesselObservation:
    """An observation with sensible defaults."""
    base: dict[str, object] = {
        "vessel_key": HULL,
        "as_of_ms": NOW_MS,
        "known_at_ms": NOW_MS,
    }
    base.update(overrides)
    return VesselObservation(**base)  # type: ignore[arg-type]


class TestUnknownIsNotZero:
    """The first lie a scoring system tells, and the test that stops it."""

    def test_a_hull_never_inspected_has_unknown_detentions_not_none_detentions(self) -> None:
        vector = build_features(observation())
        detentions = vector.get("psc_detentions")
        assert detentions is not None
        assert detentions.value is None
        assert detentions.is_known is False
        assert "psc_detentions" in vector.unknown_names

    def test_a_hull_inspected_and_clean_has_zero_detentions(self) -> None:
        profile = PscProfile(
            vessel_key=HULL, as_of_ms=NOW_MS, window_days=1095, inspections=4, detentions=0
        )
        vector = build_features(observation(psc=profile))
        detentions = vector.get("psc_detentions")
        assert detentions is not None
        assert detentions.value == 0.0
        assert detentions.is_known is True

    def test_the_two_are_different_vectors(self) -> None:
        # The whole point: a system that cannot tell these apart rewards hulls that avoid
        # inspection.
        never = build_features(observation())
        clean = build_features(
            observation(
                psc=PscProfile(
                    vessel_key=HULL,
                    as_of_ms=NOW_MS,
                    window_days=1095,
                    inspections=4,
                    detentions=0,
                )
            )
        )
        assert never.as_mapping() != clean.as_mapping()

    def test_asking_for_an_unknown_value_returns_the_caller_s_default(self) -> None:
        vector = build_features(observation())
        assert vector.value("psc_detentions", default=0.0) == 0.0
        assert vector.value("psc_detentions", default=1.5) == 1.5
        assert vector.value("no_such_feature", default=7.0) == 7.0


class TestTheWindow:
    """A score is as at a stated moment, and the window is closed at both ends."""

    def test_a_finding_inside_the_window_counts(self) -> None:
        vector = build_features(observation(findings=(finding(days_ago=10),)))
        assert vector.value("count_dark_gap") == 1.0

    def test_a_finding_older_than_the_window_does_not(self) -> None:
        vector = build_features(observation(findings=(finding(days_ago=400),)))
        assert vector.value("count_dark_gap") == 0.0
        assert vector.get("days_since_dark_gap").value is None

    def test_a_finding_dated_after_the_moment_asked_about_does_not(self) -> None:
        # Asking "what did we think on Tuesday" must not be answered with Wednesday's evidence.
        vector = build_features(observation(findings=(finding(days_ago=-5),)))
        assert vector.value("count_dark_gap") == 0.0

    def test_the_window_can_be_narrowed(self) -> None:
        narrow = build_features(observation(findings=(finding(days_ago=100),), window_days=30))
        wide = build_features(observation(findings=(finding(days_ago=100),), window_days=365))
        assert narrow.value("count_dark_gap") == 0.0
        assert wide.value("count_dark_gap") == 1.0

    def test_the_age_of_the_most_recent_finding_is_carried(self) -> None:
        vector = build_features(
            observation(findings=(finding(days_ago=40), finding(days_ago=9, scope="b")))
        )
        assert vector.value("count_dark_gap") == 2.0
        assert vector.get("days_since_dark_gap").value == pytest.approx(9.0, abs=0.01)

    def test_both_time_axes_are_recorded_on_the_vector(self) -> None:
        vector = build_features(observation(as_of_ms=NOW_MS, known_at_ms=NOW_MS + 5 * MS_PER_DAY))
        assert vector.as_of_ms == NOW_MS
        assert vector.known_at_ms == NOW_MS + 5 * MS_PER_DAY
        row = vector.to_row()
        assert row["as_of"].startswith("20")
        assert row["known_at"] != row["as_of"]


class TestBehaviour:
    """One count and one recency per code, and the totals that span them."""

    def test_every_behavioural_code_has_a_count(self) -> None:
        vector = build_features(observation())
        for code in BEHAVIOUR_CODES:
            assert vector.get(f"count_{str(code).casefold()}") is not None

    def test_data_quality_is_not_a_behaviour(self) -> None:
        # A broken AIS encoder is a reason to distrust a reading, never a reason to call a
        # vessel suspicious.
        assert DetectionCode.DATA_QUALITY not in BEHAVIOUR_CODES
        vector = build_features(observation(findings=(finding(code=DetectionCode.DATA_QUALITY),)))
        assert vector.get("count_data_quality") is None
        assert vector.value("behaviour_weighted_total") == 0.0

    def test_severity_is_weighted_rather_than_counted(self) -> None:
        low = build_features(observation(findings=(finding(severity=Severity.LOW),)))
        high = build_features(observation(findings=(finding(severity=Severity.HIGH),)))
        assert high.value("behaviour_weighted_total") > low.value("behaviour_weighted_total")
        assert high.value("count_high_severity") == 1.0
        assert low.value("count_high_severity") == 0.0

    def test_variety_is_counted_separately_from_volume(self) -> None:
        # Three kinds of evasion once each is a stronger signal than one kind three times.
        same = build_features(
            observation(
                findings=(
                    finding(days_ago=1, scope="a"),
                    finding(days_ago=2, scope="b"),
                    finding(days_ago=3, scope="c"),
                )
            )
        )
        varied = build_features(
            observation(
                findings=(
                    finding(code=DetectionCode.DARK_GAP, days_ago=1),
                    finding(code=DetectionCode.SPOOF_JUMP, days_ago=2),
                    finding(code=DetectionCode.STS_MEETING, days_ago=3),
                )
            )
        )
        assert same.value("distinct_behaviours") == 1.0
        assert varied.value("distinct_behaviours") == 3.0

    def test_the_finding_ids_are_carried_as_evidence(self) -> None:
        subject = finding()
        vector = build_features(observation(findings=(subject,)))
        assert subject.alert_id in vector.get("count_dark_gap").evidence


class TestSanctions:
    """Direct designations and inferred ones, kept strictly apart."""

    def test_a_designation_in_force_counts(self) -> None:
        vector = build_features(observation(designations=(designation(),)))
        assert vector.value("designations_direct") == 1.0
        assert vector.value("vessel_specific_measures") == 1.0

    def test_a_designation_that_had_ended_by_then_does_not(self) -> None:
        ended = designation(valid_to_ms=NOW_MS - 10 * MS_PER_DAY)
        vector = build_features(observation(designations=(ended,)))
        assert vector.value("designations_direct") == 0.0

    def test_a_designation_not_yet_in_force_does_not(self) -> None:
        future = designation(valid_from_ms=NOW_MS + 10 * MS_PER_DAY)
        vector = build_features(observation(designations=(future,)))
        assert vector.value("designations_direct") == 0.0

    def test_two_authorities_agreeing_is_counted_as_corroboration(self) -> None:
        vector = build_features(
            observation(
                designations=(
                    designation(list_id=ListId.UK_SANCTIONS, subject_key="uk:1"),
                    designation(list_id=ListId.OFAC_SDN, subject_key="ofac:1"),
                )
            )
        )
        assert vector.value("designation_lists") == 2.0

    def test_an_asset_freeze_is_not_a_vessel_measure(self) -> None:
        vector = build_features(
            observation(designations=(designation(measure=Measure.ASSET_FREEZE),))
        )
        assert vector.value("designations_direct") == 1.0
        assert vector.value("vessel_specific_measures") == 0.0

    def test_an_inferred_link_never_lands_in_the_direct_count(self) -> None:
        # An ownership path is a lead. Counting it as a designation would turn a graph walk into
        # a legal fact.
        vector = build_features(observation(linked_designations=((designation(), 0.6),)))
        assert vector.value("designations_direct") == 0.0
        assert vector.value("linked_designations") == 1.0
        assert vector.value("linked_confidence") == pytest.approx(0.6)

    def test_the_strongest_path_is_the_one_reported(self) -> None:
        vector = build_features(
            observation(
                linked_designations=(
                    (designation(subject_key="a"), 0.4),
                    (designation(subject_key="b"), 0.8),
                )
            )
        )
        assert vector.value("linked_confidence") == pytest.approx(0.8)


class TestTheVectorItself:
    """Properties anything downstream depends on."""

    def test_the_order_is_fixed(self) -> None:
        # A model trained on one ordering and fed another produces numbers that look plausible
        # and are not.
        first = build_features(observation())
        second = build_features(observation(findings=(finding(),)))
        assert first.order == second.order == FEATURE_ORDER
        assert list(first.as_mapping()) == list(second.as_mapping())

    def test_no_two_features_share_a_name(self) -> None:
        vector = build_features(observation())
        names = [item.name for item in vector.features]
        assert len(names) == len(set(names))

    def test_building_twice_produces_the_same_vector(self) -> None:
        subject = observation(findings=(finding(),), designations=(designation(),))
        assert build_features(subject).to_row() == build_features(subject).to_row()

    def test_the_row_form_says_what_was_unknown(self) -> None:
        row = build_features(observation()).to_row()
        assert "psc_detentions" in row["unknown"]
        assert any(item["known"] is False for item in row["features"])
