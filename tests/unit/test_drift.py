"""Module 13: noticing that the world moved under a score (feature M6).

Two failures are worth separating here, and a single "has the data drifted" number conflates
them. The first is that values moved: the fleet in the feed genuinely behaves differently. The
second is that values *stopped arriving* - a receiver went down, a reference list stopped being
fetched - and every score drifted towards the neutral unknown contribution without a single
value changing. Only the first is a reason to re-read the weights; the second is a reason to go
and look at a feed, and reporting it as behaviour would send an analyst to the wrong place.

The other property tested is that drift is inert. It reports; it never touches a score.
"""

from __future__ import annotations

import pytest

from tests.unit.test_explain import vector  # the same builder, so the vectors are the real shape
from tideline.reference.psc import PscProfile
from tideline.scoring.composite import CompositeScorer
from tideline.scoring.drift import (
    BAND_SHIFT,
    PSI_SHIFTED,
    PSI_STABLE,
    BandDrift,
    DriftError,
    band_drift,
    build_report,
    feature_drift,
)
from tideline.scoring.features import FeatureVector, VesselObservation, build_features

pytestmark = pytest.mark.unit

HULL = "imo:9074729"
NOW_MS = 1_796_000_000_000


def plain(*, detentions: int | None = 0, inspections: int = 5) -> FeatureVector:
    """A hull with no findings and a stated inspection history."""
    profile = (
        None
        if detentions is None
        else PscProfile(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            window_days=1095,
            inspections=inspections,
            detentions=detentions,
        )
    )
    return build_features(
        VesselObservation(vessel_key=HULL, as_of_ms=NOW_MS, known_at_ms=NOW_MS, psc=profile)
    )


class TestFeatureDrift:
    """PSI over the reference sample's own bins."""

    def test_the_same_population_twice_has_not_drifted(self) -> None:
        population = [vector(dark=index % 4, designated=0, detentions=1) for index in range(40)]
        report = feature_drift(population, list(population))
        assert all(item.psi < PSI_STABLE for item in report)
        assert all(item.verdict == "stable" for item in report)

    def test_a_population_that_moved_is_reported_as_shifted(self) -> None:
        before = [vector(dark=0, designated=0, detentions=0) for _ in range(40)]
        after = [vector(dark=6, designated=0, detentions=0) for _ in range(40)]
        moved = {item.name: item for item in feature_drift(before, after)}
        assert moved["count_dark_gap"].psi >= PSI_SHIFTED
        assert moved["count_dark_gap"].verdict == "shifted"

    def test_an_unseen_bin_does_not_send_psi_to_infinity(self) -> None:
        before = [vector(dark=index % 3, designated=0, detentions=0) for index in range(30)]
        after = [vector(dark=9, designated=0, detentions=0) for _ in range(30)]
        for item in feature_drift(before, after):
            assert item.psi == item.psi  # not NaN
            assert item.psi < float("inf")

    def test_an_empty_population_is_refused_rather_than_scored(self) -> None:
        with pytest.raises(DriftError, match="reference population"):
            feature_drift([], [plain()])
        with pytest.raises(DriftError, match="reference population"):
            feature_drift([plain()], [])

    def test_the_reference_is_the_reference(self) -> None:
        # Scoring the same current sample against a different baseline is a different question
        # and must not quietly be the same number.
        current = [vector(dark=3, designated=0, detentions=0) for _ in range(30)]
        quiet = [vector(dark=0, designated=0, detentions=0) for _ in range(30)]
        busy = [vector(dark=3, designated=0, detentions=0) for _ in range(30)]
        against_quiet = {item.name: item.psi for item in feature_drift(quiet, current)}
        against_busy = {item.name: item.psi for item in feature_drift(busy, current)}
        assert against_quiet["count_dark_gap"] > against_busy["count_dark_gap"]


class TestCoverageLossIsNotBehaviour:
    """The failure a PSI over known values cannot see."""

    def test_a_feature_that_stopped_arriving_is_reported_as_coverage(self) -> None:
        before = [plain(detentions=index % 3) for index in range(30)]
        after = [plain(detentions=None) for _ in range(30)]
        moved = {item.name: item for item in feature_drift(before, after)}
        detentions = moved["psc_detentions"]
        assert detentions.current_unknown_share == 1.0
        assert detentions.reference_unknown_share == 0.0
        assert detentions.coverage_lost is True
        assert detentions.is_notable is True

    def test_holding_its_distribution_while_losing_coverage_is_still_raised(self) -> None:
        # Values unchanged, half the hulls now silent: PSI alone would call this stable.
        before = [plain(detentions=1) for _ in range(40)]
        after = [
            plain(detentions=1) if index % 2 else plain(detentions=None) for index in range(40)
        ]
        detentions = {item.name: item for item in feature_drift(before, after)}["psc_detentions"]
        assert detentions.psi < PSI_STABLE
        assert detentions.coverage_lost is True

    def test_a_steady_unknown_rate_is_not_a_loss(self) -> None:
        before = [plain(detentions=None) for _ in range(20)]
        after = [plain(detentions=None) for _ in range(20)]
        detentions = {item.name: item for item in feature_drift(before, after)}["psc_detentions"]
        assert detentions.coverage_lost is False
        assert detentions.unknown_shift == 0.0


class TestBandDrift:
    """The output side of the same question."""

    def test_a_stable_band_mix_is_not_notable(self) -> None:
        scorer = CompositeScorer()
        scores = [scorer.score(vector(dark=0, designated=0, detentions=0)) for _ in range(20)]
        for item in band_drift(scores, list(scores)):
            assert item.is_notable is False

    def test_a_population_that_moved_up_is_notable(self) -> None:
        scorer = CompositeScorer()
        quiet = [scorer.score(vector(dark=0, designated=0, detentions=0)) for _ in range(20)]
        loud = [scorer.score(vector(dark=6, designated=2, detentions=3)) for _ in range(20)]
        notable = [item for item in band_drift(quiet, loud) if item.is_notable]
        assert notable

    def test_the_threshold_is_the_one_declared(self) -> None:
        assert BandDrift(
            band="high", reference_share=0.1, current_share=0.1 + BAND_SHIFT
        ).is_notable
        under = BandDrift(band="high", reference_share=0.1, current_share=0.1 + BAND_SHIFT / 2)
        assert under.is_notable is False

    def test_scores_are_needed_on_both_sides(self) -> None:
        scorer = CompositeScorer()
        scores = [scorer.score(plain())]
        with pytest.raises(DriftError, match="both sides"):
            band_drift(scores, [])


class TestTheReport:
    """What reaches a person, and what it is allowed to do."""

    def test_a_quiet_report_says_so_and_needs_nobody(self) -> None:
        population = [vector(dark=index % 3, designated=0, detentions=1) for index in range(30)]
        report = build_report(
            population,
            list(population),
            model_version="composite/1",
            as_of_ms=NOW_MS,
        )
        assert report.needs_attention is False
        assert "nothing has moved enough to act on" in report.render()

    def test_a_shifted_feature_reaches_the_summary_and_the_text(self) -> None:
        before = [vector(dark=0, designated=0, detentions=0) for _ in range(30)]
        after = [vector(dark=6, designated=0, detentions=0) for _ in range(30)]
        report = build_report(before, after, model_version="composite/1", as_of_ms=NOW_MS)
        assert report.needs_attention is True
        assert any(item.name == "count_dark_gap" for item in report.shifted)
        assert "shifted" in report.render()

    def test_coverage_loss_carries_a_note_pointing_at_the_feed(self) -> None:
        before = [plain(detentions=index % 3) for index in range(30)]
        after = [plain(detentions=None) for _ in range(30)]
        report = build_report(before, after, model_version="composite/1", as_of_ms=NOW_MS)
        assert any("check the feed" in note for note in report.notes)
        assert any(item.name == "psc_detentions" for item in report.coverage_losses)

    def test_a_missing_band_comparison_is_stated_not_assumed(self) -> None:
        population = [plain() for _ in range(20)]
        report = build_report(
            population, list(population), model_version="composite/1", as_of_ms=NOW_MS
        )
        assert report.bands == ()
        assert any("band mix was not compared" in note for note in report.notes)

    def test_the_row_form_carries_only_what_moved(self) -> None:
        before = [vector(dark=0, designated=0, detentions=0) for _ in range(30)]
        after = [vector(dark=6, designated=0, detentions=0) for _ in range(30)]
        row = build_report(before, after, model_version="composite/1", as_of_ms=NOW_MS).to_row()
        assert row["model_version"] == "composite/1"
        assert row["reference_rows"] == 30
        assert row["as_of"].startswith("20")
        names = {item["feature"] for item in row["features"]}
        assert "count_dark_gap" in names
        assert all(item["psi"] >= PSI_STABLE or item["coverage_lost"] for item in row["features"])

    def test_building_a_report_leaves_every_score_untouched(self) -> None:
        # Drift reports. It never scores.
        scorer = CompositeScorer()
        subject = vector(dark=3, designated=1, detentions=2)
        score = scorer.score(subject)
        before_row = score.to_row()
        build_report(
            [subject],
            [vector(dark=0, designated=0, detentions=0)],
            model_version="composite/1",
            as_of_ms=NOW_MS,
            reference_scores=[score],
            current_scores=[scorer.score(vector(dark=0, designated=0, detentions=0))],
        )
        assert score.to_row() == before_row
        assert scorer.score(subject).to_row() == before_row
