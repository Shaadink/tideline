"""Module 9: transliteration-aware name screening (feature M5).

Two failure modes, and a test for each in every class: a screening engine that misses "НОРДИК
ЭМБЕР" is useless, and one that matches "NORDIC EMBER" to "NORTHERN AMBER" is worse than useless
because somebody has to clear every hit.

The scoring functions are implemented from their definitions rather than taken from a library, so
they are tested against values computed by hand: if a refactor changes a score, a decision made
last year stops being reproducible, and these numbers are what pins that down.
"""

from __future__ import annotations

import pytest

from tideline.entity.fuzzy import (
    Candidate,
    MatchKind,
    candidates_from_rows,
    jaro,
    jaro_winkler,
    normalise_name,
    score_names,
    screen_name,
    token_set_ratio,
    tokens,
    transliterate,
)

pytestmark = pytest.mark.unit

FLEET = (
    Candidate(name="NORDIC EMBER", subject_key="ofac:90001", aliases=("EMBER STAR",)),
    Candidate(name="SOUTHERN GLOW", subject_key="ofac:90002"),
    Candidate(name="EMBER MARITIME SERVICES LTD", subject_key="ofac:90003"),
)


class TestTransliteration:
    """Getting every script into one alphabet."""

    def test_cyrillic_becomes_latin(self) -> None:
        assert transliterate("НОРДИК") == "NORDIK"
        assert transliterate("Жуков") == "ZHUKOV"

    def test_greek_becomes_latin(self) -> None:
        assert transliterate("ΝΑΥΣ") == "NAYS"

    def test_diacritics_are_stripped(self) -> None:
        assert transliterate("Malmö") == "MALMO"
        assert transliterate("Åland") == "ALAND"
        assert transliterate("Søren") == "SOREN"

    def test_an_unmapped_script_is_left_alone(self) -> None:
        # Degrading into a name that will not match is safe; degrading into a wrong one is not.
        assert transliterate("海洋") == "海洋"

    def test_latin_is_untouched_apart_from_case(self) -> None:
        assert transliterate("Nordic Ember") == "NORDIC EMBER"


class TestNormalisation:
    """What is actually compared."""

    def test_vessel_prefixes_are_dropped(self) -> None:
        assert normalise_name("M/V Nordic Ember") == "NORDIC EMBER"
        assert normalise_name("MT NORDIC EMBER") == "NORDIC EMBER"
        assert normalise_name("MOTOR TANKER NORDIC EMBER") == "NORDIC EMBER"

    def test_corporate_suffixes_are_dropped(self) -> None:
        assert normalise_name("Ember Maritime Services Ltd") == "EMBER SERVICES"
        assert normalise_name("ROSNEFT TRADING S.A.") == "ROSNEFT"

    def test_punctuation_and_spacing_do_not_matter(self) -> None:
        assert normalise_name("NORDIC-EMBER") == normalise_name("nordic   ember")

    def test_a_name_that_is_only_a_prefix_keeps_it(self) -> None:
        # Dropping it to the empty string would make the name match everything.
        assert normalise_name("M/V") == "MV"
        assert tokens("LTD") == ("LTD",)


class TestScoringFunctions:
    """The two comparisons, pinned to hand-computed values."""

    def test_jaro_of_identical_strings_is_one(self) -> None:
        assert jaro("NORDIC", "NORDIC") == 1.0

    def test_jaro_of_nothing_in_common_is_zero(self) -> None:
        assert jaro("ABC", "XYZ") == 0.0
        assert jaro("", "NORDIC") == 0.0

    def test_jaro_handles_a_transposition(self) -> None:
        # MARTHA / MARHTA is the textbook case: 0.944 to three places.
        assert jaro("MARTHA", "MARHTA") == pytest.approx(0.9444, abs=0.0005)

    def test_winkler_rewards_a_shared_opening(self) -> None:
        # Ships are renamed by changing the end far more often than the beginning.
        assert jaro_winkler("MARTHA", "MARHTA") == pytest.approx(0.9611, abs=0.0005)
        assert jaro_winkler("NORDIC EMBER", "NORDIC AMBER") > jaro("NORDIC EMBER", "NORDIC AMBER")

    def test_winkler_of_nothing_in_common_stays_zero(self) -> None:
        assert jaro_winkler("ABC", "XYZ") == 0.0

    def test_the_token_ratio_sees_through_re_ordering(self) -> None:
        assert token_set_ratio("NORDIC EMBER", "EMBER NORDIC") == 1.0

    def test_the_token_ratio_scores_a_contained_name(self) -> None:
        # "ROSNEFT" inside "ROSNEFT TRADING SA" is a hit, not a coincidence.
        assert token_set_ratio("ROSNEFT", "ROSNEFT TRADING SA") == 1.0

    def test_the_token_ratio_of_unrelated_names_is_zero(self) -> None:
        assert token_set_ratio("NORDIC EMBER", "SOUTHERN GLOW") == 0.0


class TestScorePair:
    """One pair of names, scored and explained."""

    def test_the_same_name_written_differently_is_exact(self) -> None:
        match = score_names("M/V Nordic Ember", "NORDIC EMBER")
        assert match.is_exact
        assert match.score == 1.0
        assert match.kind is MatchKind.EXACT

    def test_a_typo_scores_as_an_edit(self) -> None:
        match = score_names("NORDIC EMBER", "NORDIC AMBER")
        assert match.kind is MatchKind.EDIT
        assert 0.9 < match.score < 1.0

    def test_a_re_ordered_name_scores_as_a_token_match(self) -> None:
        match = score_names("NORDIC EMBER", "EMBER NORDIC")
        assert match.kind is MatchKind.TOKEN
        assert match.score == 1.0

    def test_transliteration_is_applied_before_comparing(self) -> None:
        match = score_names("НОРДИК ЭМБЕР", "NORDIK EMBER")
        assert match.score > 0.9

    def test_unrelated_names_score_low(self) -> None:
        assert score_names("NORDIC EMBER", "SOUTHERN GLOW").score < 0.6

    def test_a_match_can_be_checked_by_a_human(self) -> None:
        match = score_names("M/V Nordic Ember", "NORDIC AMBER")
        line = match.explain()
        assert "NORDIC EMBER" in line
        assert "NORDIC AMBER" in line
        row = match.to_row()
        assert row["normalised_query"] == "NORDIC EMBER"
        assert 0.0 <= row["score"] <= 1.0


class TestScreening:
    """Screening a name against a list."""

    def test_an_exact_hull_is_found(self) -> None:
        matches = screen_name("NORDIC EMBER", FLEET)
        assert [match.subject_key for match in matches] == ["ofac:90001"]

    def test_an_alias_finds_its_subject(self) -> None:
        matches = screen_name("Ember Star", FLEET)
        assert matches[0].subject_key == "ofac:90001"
        assert matches[0].candidate == "EMBER STAR"

    def test_a_typo_still_finds_the_hull(self) -> None:
        assert screen_name("NORDIC AMBER", FLEET)[0].subject_key == "ofac:90001"

    def test_an_unrelated_name_finds_nothing(self) -> None:
        assert screen_name("PACIFIC DAWN", FLEET) == ()

    def test_one_match_per_subject_even_with_several_aliases(self) -> None:
        matches = screen_name("EMBER", FLEET, threshold=0.5)
        keys = [match.subject_key for match in matches]
        assert len(keys) == len(set(keys))

    def test_the_best_alias_wins(self) -> None:
        candidates = (
            Candidate(name="NORDIC EMBER", subject_key="ofac:90001", aliases=("NORDIC AMBER",)),
        )
        match = screen_name("NORDIC AMBER", candidates)[0]
        assert match.score == 1.0
        assert match.candidate == "NORDIC AMBER"

    def test_the_order_never_depends_on_input_order(self) -> None:
        forwards = screen_name("EMBER", FLEET, threshold=0.4)
        backwards = screen_name("EMBER", tuple(reversed(FLEET)), threshold=0.4)
        assert [item.to_row() for item in forwards] == [item.to_row() for item in backwards]

    def test_the_threshold_is_the_caller_s_decision(self) -> None:
        assert screen_name("SOUTHERN GLOW", FLEET, threshold=0.99)
        assert screen_name("SOUTHERN GLOWS", FLEET, threshold=1.0) == ()

    def test_the_limit_is_respected(self) -> None:
        assert len(screen_name("EMBER", FLEET, threshold=0.1, limit=1)) == 1

    def test_candidates_can_be_built_from_assertion_rows(self) -> None:
        rows = [
            {
                "subject_key": "ofac:90001",
                "subject_name": "NORDIC EMBER",
                "subject_aliases": ["EMBER STAR"],
            },
            {"subject_key": "", "subject_name": "NO KEY"},
            {"subject_key": "ofac:90004", "subject_name": ""},
        ]
        candidates = candidates_from_rows(rows)
        assert [item.subject_key for item in candidates] == ["ofac:90001"]
        assert candidates[0].names() == ("NORDIC EMBER", "EMBER STAR")
