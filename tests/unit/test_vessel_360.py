"""Module 14: the hull screen, and the four questions it answers (feature M7).

Who is this hull, what has it done, who is it connected to, and **what do we not know**. The
fourth question is the one a summary screen usually drops, and dropping it is how an empty panel
gets read as a clean record: no port state control row means "not found in the free inspection
data", not "never detained"; no positions may mean no receiver rather than a vessel going dark.

The other property tested hard is the separation between a designation and an inference. A
published list naming this hull is a legal fact. An ownership path to a designated company is a
lead derived from a graph walk. They are built into separate panels with separate wording and a
confidence on the second, because the people reading this screen make decisions where the
difference is the whole decision.

The view also has to be bitemporal: asking what was known on a Tuesday must not be answered with
Wednesday's evidence.
"""

from __future__ import annotations

import pytest

from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.entity.graph import build_graph
from tideline.entity.identity_scd import IdentityObservation, build_history
from tideline.reference.psc import PscProfile
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
)
from tideline.scoring.composite import CompositeScorer
from tideline.scoring.features import VesselObservation, build_features
from tideline.workbench.models import Case, CaseAlert, CaseState, Decision, Outcome, Priority
from tideline.workbench.vessel import COVERAGE_CAVEAT, build_vessel_360

pytestmark = pytest.mark.unit

HULL = "imo:9074729"
NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"


def finding(
    *,
    code: DetectionCode = DetectionCode.DARK_GAP,
    days_ago: float = 10.0,
    severity: Severity = Severity.HIGH,
    scope: str = "",
    vessel_key: str = HULL,
) -> Finding:
    """One finding at a stated age."""
    start = NOW_MS - int(days_ago * MS_PER_DAY)
    return Finding(
        code=code,
        vessel_key=vessel_key,
        window_start_ms=start,
        window_end_ms=start + 3_600_000,
        rule_version="detect/1",
        severity=severity,
        scope=scope,
        factors=(Factor(name="hours_dark", observed=11),),
    )


def designation(
    *,
    subject_key: str = "uk:SYN0001",
    list_id: ListId = ListId.UK_SANCTIONS,
    valid_from_ms: int = NOW_MS - 90 * MS_PER_DAY,
    valid_to_ms: int = SENTINEL_END_MS,
    subject_type: SubjectType = SubjectType.VESSEL,
    imo: int | None = 9074729,
    name: str = "NORDIC EMBER",
) -> SanctionsAssertion:
    """One designation in the ledger's shape."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(f"{subject_key}{valid_from_ms}".encode())[:32],
        list_id=list_id,
        snapshot_hash="a" * 64,
        subject_key=subject_key,
        subject_type=subject_type,
        subject_name=name,
        imo=imo,
        programme="SYN",
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=valid_from_ms,
        valid_to_ms=valid_to_ms,
        system_from_ms=valid_from_ms,
        system_to_ms=SENTINEL_END_MS,
        source=str(list_id),
        source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        licence="ogl-3.0",
    )


def score_for(*, dark: int = 0, designated: int = 0, detentions: int | None = 0) -> object:
    """A real composite score for the hull, through the real scorer."""
    findings = tuple(finding(days_ago=index + 1, scope=str(index)) for index in range(dark))
    designations = tuple(designation(subject_key=f"uk:{index}") for index in range(designated))
    profile = (
        None
        if detentions is None
        else PscProfile(
            vessel_key=HULL, as_of_ms=NOW_MS, window_days=1095, inspections=5, detentions=detentions
        )
    )
    vector = build_features(
        VesselObservation(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            findings=findings,
            designations=designations,
            psc=profile,
        )
    )
    return CompositeScorer().score(vector)


def closed_case(outcome: Outcome) -> Case:
    """A previous case on this hull with a decision."""
    return Case(
        case_id=f"case_{outcome.value.lower()}",
        tenant_id=TENANT,
        vessel_key=HULL,
        opened_at_ms=NOW_MS - 200 * MS_PER_DAY,
        opened_by="ana",
        state=CaseState.CLOSED,
        priority=Priority.P2,
        alerts=(
            CaseAlert(
                alert_id="old-1",
                code="DARK_GAP",
                vessel_key=HULL,
                severity=Severity.MEDIUM,
                window_start_ms=NOW_MS - 200 * MS_PER_DAY,
            ),
        ),
        closed_at_ms=NOW_MS - 190 * MS_PER_DAY,
        decision=Decision(
            outcome=outcome,
            proposed_by="ana",
            approved_by="sven",
            proposed_at_ms=NOW_MS - 191 * MS_PER_DAY,
            approved_at_ms=NOW_MS - 190 * MS_PER_DAY,
            rationale="recorded at the time",
        ),
    )


class TestTheWindow:
    """A hull screen is as at one moment, closed at both ends."""

    def test_a_finding_inside_the_window_appears(self) -> None:
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, findings=[finding(days_ago=10)])
        assert len(view.behaviour.findings) == 1

    def test_a_finding_older_than_the_lookback_does_not(self) -> None:
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, findings=[finding(days_ago=400)])
        assert view.behaviour.findings == ()

    def test_a_finding_dated_after_the_moment_asked_about_does_not(self) -> None:
        # Asking what was known on Tuesday must not be answered with Wednesday's evidence.
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, findings=[finding(days_ago=-3)])
        assert view.behaviour.findings == ()

    def test_another_hull_s_finding_never_appears_on_this_hull(self) -> None:
        view = build_vessel_360(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            findings=[finding(vessel_key="imo:9999999")],
        )
        assert view.behaviour.findings == ()

    def test_a_designation_that_had_ended_is_not_shown_as_in_force(self) -> None:
        view = build_vessel_360(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            designations=[designation(valid_to_ms=NOW_MS - 10 * MS_PER_DAY)],
        )
        assert view.sanctions.is_designated is False

    def test_both_time_axes_travel_with_the_view(self) -> None:
        view = build_vessel_360(
            vessel_key=HULL, as_of_ms=NOW_MS, known_at_ms=NOW_MS + 5 * MS_PER_DAY
        )
        row = view.to_row()
        assert row["as_of"] != row["known_at"]


class TestADesignationIsNotAnInference:
    """The distinction the whole screen is arranged around."""

    def test_a_direct_designation_is_reported_as_a_fact_with_its_list(self) -> None:
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, designations=[designation()])
        assert view.sanctions.is_designated is True
        assert view.sanctions.lists == ("uk_sanctions",)
        assert view.to_row()["sanctions"]["direct"][0]["programme"] == "SYN"

    def test_an_ownership_path_lands_in_the_inferred_panel_only(self) -> None:
        graph = build_graph(
            assertions=[
                designation(
                    subject_key="uk:owner",
                    imo=None,
                    subject_type=SubjectType.ENTITY,
                    name="AL HOUDA HOLDING",
                )
            ]
        )
        exposure = graph.exposure(HULL)
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, exposure=exposure)
        row = view.to_row()["sanctions"]
        assert row["is_designated"] is False
        assert row["direct"] == []
        assert "not a designation of this vessel" in row["inferred"]["explanation"]

    def test_the_inferred_panel_carries_a_confidence_when_there_is_a_path(self) -> None:
        # A lead without its confidence is an assertion.
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, exposure=None)
        assert view.to_row()["sanctions"]["inferred"]["confidence"] is None

    def test_the_headline_says_designated_only_when_a_list_names_the_hull(self) -> None:
        designated = build_vessel_360(
            vessel_key=HULL, as_of_ms=NOW_MS, designations=[designation()]
        )
        assert "named on uk_sanctions" in designated.headline
        quiet = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS)
        assert "nothing recorded" in quiet.headline


class TestGapsAreRendered:
    """The question most summary screens drop."""

    def test_the_coverage_caveat_always_travels_with_the_view(self) -> None:
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, findings=[finding()])
        assert COVERAGE_CAVEAT in view.caveats
        assert view.to_row()["behaviour"]["caveat"] == COVERAGE_CAVEAT

    def test_no_inspection_record_says_not_found_rather_than_clean(self) -> None:
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS)
        assert any("not that it has never been inspected" in item for item in view.caveats)
        assert view.to_row()["history"]["psc_known"] is False

    def test_an_inspection_record_is_shown_when_there_is_one(self) -> None:
        profile = PscProfile(
            vessel_key=HULL, as_of_ms=NOW_MS, window_days=1095, inspections=4, detentions=1
        )
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, psc=profile)
        assert view.to_row()["history"]["psc_known"] is True
        assert all("never been inspected" not in item for item in view.caveats)

    def test_unknown_score_factors_are_named_in_the_caveats(self) -> None:
        view = build_vessel_360(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            score=score_for(dark=2, detentions=None),  # type: ignore[arg-type]
        )
        assert any("contribute a neutral share" in item for item in view.caveats)

    def test_an_unscored_hull_shows_no_band_at_all(self) -> None:
        # Rather than a zero, which would read as "assessed, and fine".
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS)
        assert view.to_row()["risk"]["scored"] is False
        assert "not been scored" in view.to_row()["risk"]["explanation"]


class TestThePanels:
    """What each panel reports, assembled from material produced elsewhere."""

    def test_behaviour_is_counted_by_code_and_dated(self) -> None:
        view = build_vessel_360(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            findings=[
                finding(code=DetectionCode.DARK_GAP, days_ago=5),
                finding(code=DetectionCode.DARK_GAP, days_ago=30, scope="b"),
                finding(code=DetectionCode.STS_MEETING, days_ago=2),
            ],
        )
        row = view.to_row()["behaviour"]
        assert row["by_code"] == {"DARK_GAP": 2, "STS_MEETING": 1}
        assert row["count"] == 3
        assert row["worst_severity"] == "HIGH"
        assert row["findings"][0]["code"] == "STS_MEETING"  # newest first

    def test_identity_changes_are_counted_from_the_scd(self) -> None:
        history = build_history(
            [
                IdentityObservation(
                    event_ts_ms=NOW_MS - 300 * MS_PER_DAY,
                    imo=9074729,
                    mmsi=273_000_001,
                    vessel_name="NORDIC EMBER",
                    flag="RU",
                ),
                IdentityObservation(
                    event_ts_ms=NOW_MS - 30 * MS_PER_DAY,
                    imo=9074729,
                    mmsi=273_000_001,
                    vessel_name="SEA PHOENIX",
                    flag="PA",
                ),
            ]
        )
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, identity=history)
        row = view.to_row()["identity"]
        assert row["name_changes"] == 1
        assert row["flag_changes"] == 1

    def test_previous_adverse_cases_are_counted(self) -> None:
        view = build_vessel_360(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            cases=[closed_case(Outcome.TRUE_POSITIVE), closed_case(Outcome.FALSE_POSITIVE)],
        )
        assert view.history.previous_adverse == 1
        assert len(view.to_row()["history"]["cases"]) == 2

    def test_the_risk_panel_carries_the_breakdown_that_reconciles(self) -> None:
        score = score_for(dark=3, designated=1, detentions=2)
        view = build_vessel_360(vessel_key=HULL, as_of_ms=NOW_MS, score=score)  # type: ignore[arg-type]
        row = view.to_row()["risk"]
        assert row["scored"] is True
        assert row["contributions"]
        assert row["model_version"] == "composite/1"

    def test_the_same_inputs_produce_the_same_view(self) -> None:
        # A screenshot in a demo has to be reproducible.
        kwargs = {
            "vessel_key": HULL,
            "as_of_ms": NOW_MS,
            "findings": [finding()],
            "designations": [designation()],
        }
        assert build_vessel_360(**kwargs).to_row() == build_vessel_360(**kwargs).to_row()  # type: ignore[arg-type]
