"""Module 9: IMO numbers and MMSI identifiers (feature M5).

The check digit is the cheapest fraud signal in maritime data, and the thing most easily got
wrong in code: a module that *rejects* a bad IMO number loses the evidence that a bad one was
transmitted. What is tested here is that a bad number is graded, kept and refused as a join key -
three different outcomes that a naive implementation collapses into one.

The valid numbers below are real IMO numbers in the sense that their checksums are right; they
are not claims about any particular vessel.
"""

from __future__ import annotations

import pytest

from tideline.entity.imo_checksum import (
    ImoGrade,
    flag_for_mmsi,
    grade_imo,
    imo_check_digit,
    is_valid_imo,
    mmsi_is_plausible,
    normalise_imo,
)

pytestmark = pytest.mark.unit

#: Numbers whose check digit is correct.
VALID = (9074729, 9123453, 9164263, 1000019)
#: The same numbers with the last digit changed.
BROKEN = (9074720, 9123454, 9164264)


class TestCheckDigit:
    """The arithmetic itself: digits weighted 7 down to 2, units digit of the sum."""

    @pytest.mark.parametrize("number", VALID)
    def test_the_computed_digit_matches_the_published_one(self, number: int) -> None:
        assert imo_check_digit(number) == number % 10

    def test_the_weights_are_applied_in_order(self) -> None:
        # 9*7 + 0*6 + 7*5 + 4*4 + 7*3 + 2*2 = 139, so the check digit is 9.
        assert imo_check_digit("907472") == 9

    def test_six_digits_are_enough(self) -> None:
        assert imo_check_digit("912345") == 3

    def test_fewer_than_six_digits_cannot_be_checked(self) -> None:
        assert imo_check_digit("91234") is None
        assert imo_check_digit("") is None


class TestGrading:
    """A number is graded, not thrown away."""

    @pytest.mark.parametrize("number", VALID)
    def test_a_good_number_is_valid_and_joinable(self, number: int) -> None:
        assert grade_imo(number) is ImoGrade.VALID
        assert is_valid_imo(number)
        assert grade_imo(number).is_joinable

    @pytest.mark.parametrize("number", BROKEN)
    def test_a_bad_check_digit_is_graded_not_discarded(self, number: int) -> None:
        # The number is still reported and still stored; what it may not do is join.
        grade = grade_imo(number)
        assert grade is ImoGrade.INVALID_CHECKSUM
        assert not grade.is_joinable
        assert not is_valid_imo(number)

    @pytest.mark.parametrize("number", [123, 12345678, "91234AB", 0])
    def test_the_wrong_shape_is_malformed(self, number: object) -> None:
        assert grade_imo(number) is ImoGrade.MALFORMED  # type: ignore[arg-type]

    def test_nothing_reported_is_absent_not_invalid(self) -> None:
        # "We were not told" and "we were told something false" are different facts about a hull.
        assert grade_imo(None) is ImoGrade.ABSENT
        assert grade_imo("") is ImoGrade.ABSENT
        assert grade_imo("   ") is ImoGrade.ABSENT

    def test_only_a_valid_number_is_joinable(self) -> None:
        joinable = [grade for grade in ImoGrade if grade.is_joinable]
        assert joinable == [ImoGrade.VALID]


class TestNormalising:
    """Reading a number out of whatever the source wrote."""

    @pytest.mark.parametrize(
        "written", ["IMO 9164263", "9164263", "imo9164263", " 9164263 ", "IMO: 9164263"]
    )
    def test_the_forms_sources_use_are_all_read(self, written: str) -> None:
        assert normalise_imo(written) == 9164263

    def test_a_number_of_the_wrong_length_is_none(self) -> None:
        assert normalise_imo("916426") is None
        assert normalise_imo("91642631") is None

    def test_normalising_does_not_apply_the_checksum(self) -> None:
        # A caller recording what a source said wants the number as reported; a caller that needs
        # to join asks for the grade as well.
        assert normalise_imo(9164264) == 9164264
        assert grade_imo(9164264) is ImoGrade.INVALID_CHECKSUM

    def test_nothing_in_nothing_out(self) -> None:
        assert normalise_imo(None) is None
        assert normalise_imo("no number") is None


class TestMmsi:
    """The MMSI, whose first three digits are the flag state."""

    @pytest.mark.parametrize(
        ("mmsi", "flag"),
        [
            (219000001, "DK"),
            (273123456, "RU"),
            (445000111, "KP"),
            (422000222, "IR"),
            (351000333, "PA"),
            (636000444, "LR"),
            (563000555, "SG"),
        ],
    )
    def test_the_flag_is_read_from_the_mid(self, mmsi: int, flag: str) -> None:
        assert flag_for_mmsi(mmsi) == flag

    def test_an_unknown_mid_is_none_rather_than_a_guess(self) -> None:
        # A wrong flag on a sanctioned hull is worse than a missing one.
        assert flag_for_mmsi(999000111) is None

    def test_something_that_is_not_an_mmsi_has_no_flag(self) -> None:
        assert flag_for_mmsi(None) is None
        assert flag_for_mmsi("abc") is None
        assert flag_for_mmsi(12345) is None

    def test_a_ship_station_is_plausible_and_other_stations_are_not(self) -> None:
        assert mmsi_is_plausible(219000001)
        assert mmsi_is_plausible(775000001)
        # Coast stations, SAR aircraft and AtoN beacons all sit outside the ship-station range.
        assert not mmsi_is_plausible("002190001")
        assert not mmsi_is_plausible(111219001)
        assert not mmsi_is_plausible(991000001)
        assert not mmsi_is_plausible(21900001)
        assert not mmsi_is_plausible(None)
