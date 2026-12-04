"""IMO numbers, and whether to believe one (feature M5).

An IMO number is seven digits assigned to a hull for its life. The first six identify the ship;
the seventh is a check digit, the units digit of the sum of each of the first six multiplied by
its position weight, 7 down to 2. That one digit is the cheapest fraud signal in maritime data:
a vessel broadcasting an IMO that fails it is either mis-keyed or made up, and both matter.

What this module deliberately does **not** do is reject the number. A sanctions list that
published a bad IMO has still published it, and an AIS transmission carrying one is still
evidence of what was transmitted. The checksum produces a *grade* - valid, invalid, absent - and
the layers above decide what a grade is worth: the entity graph will not join on an invalid one,
the detector reports it as a data-quality finding, and the evidence pack says which it was.

The other identifier here is the MMSI, whose first three digits are the Maritime Identification
Digits of the flag state. The mapping covers the flags that appear on designated and dark-fleet
hulls rather than all of them: an unknown MID returns None, because a guessed flag on a sanctioned
vessel is worse than no flag at all.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Final

#: Position weights for the six significant digits, as IMO Resolution A.600(15) defines them.
IMO_WEIGHTS: Final[tuple[int, ...]] = (7, 6, 5, 4, 3, 2)
#: The inclusive range a seven-digit IMO number can occupy.
IMO_MIN: Final[int] = 1_000_000
IMO_MAX: Final[int] = 9_999_999

#: Maritime Identification Digits, for the flags that matter to this product. Partial on purpose;
#: see the module docstring.
MID_FLAGS: Final[Mapping[str, str]] = {
    "201": "AL",
    "205": "BE",
    "209": "CY",
    "210": "CY",
    "212": "CY",
    "219": "DK",
    "220": "DK",
    "224": "ES",
    "226": "FR",
    "227": "FR",
    "228": "FR",
    "232": "GB",
    "233": "GB",
    "234": "GB",
    "235": "GB",
    "236": "GI",
    "237": "GR",
    "238": "HR",
    "239": "GR",
    "240": "GR",
    "241": "GR",
    "244": "NL",
    "245": "NL",
    "246": "NL",
    "247": "IT",
    "248": "MT",
    "249": "MT",
    "256": "MT",
    "257": "NO",
    "258": "NO",
    "259": "NO",
    "261": "PL",
    "263": "PT",
    "265": "SE",
    "266": "SE",
    "271": "TR",
    "272": "UA",
    "273": "RU",
    "304": "AG",
    "305": "AG",
    "306": "CW",
    "308": "BS",
    "309": "BS",
    "311": "BS",
    "312": "BZ",
    "314": "BB",
    "319": "KY",
    "321": "CR",
    "323": "CU",
    "341": "KN",
    "351": "PA",
    "352": "PA",
    "353": "PA",
    "354": "PA",
    "355": "PA",
    "356": "PA",
    "357": "PA",
    "370": "PA",
    "371": "PA",
    "372": "PA",
    "373": "PA",
    "374": "PA",
    "375": "VC",
    "376": "VC",
    "377": "VC",
    "378": "VG",
    "403": "SA",
    "412": "CN",
    "413": "CN",
    "414": "CN",
    "416": "TW",
    "419": "IN",
    "422": "IR",
    "431": "JP",
    "432": "JP",
    "440": "KR",
    "441": "KR",
    "445": "KP",
    "457": "MN",
    "463": "PK",
    "468": "SY",
    "470": "AE",
    "471": "AE",
    "477": "HK",
    "515": "KH",
    "525": "ID",
    "533": "MY",
    "538": "MH",
    "548": "PH",
    "563": "SG",
    "564": "SG",
    "565": "SG",
    "566": "SG",
    "567": "TH",
    "574": "VN",
    "576": "VU",
    "577": "VU",
    "616": "KM",
    "620": "KM",
    "621": "DJ",
    "626": "GA",
    "636": "LR",
    "637": "LR",
    "642": "LY",
    "664": "SC",
    "667": "SL",
    "671": "TG",
    "674": "TZ",
    "677": "TZ",
    "725": "CL",
    "775": "VE",
}


class ImoGrade(StrEnum):
    """How much an IMO number can be relied on."""

    #: Seven digits, in range, check digit correct.
    VALID = "VALID"
    #: Seven digits but the check digit does not match: mis-keyed or invented.
    INVALID_CHECKSUM = "INVALID_CHECKSUM"
    #: Not seven digits, or outside the assignable range.
    MALFORMED = "MALFORMED"
    #: Nothing was reported.
    ABSENT = "ABSENT"

    @property
    def is_joinable(self) -> bool:
        """True when this number may be used as a join key.

        Only a valid one. Joining on a number that fails its own checksum would attach a
        designation, an ownership edge or an alert to a hull nobody can show it belongs to.
        """
        return self is ImoGrade.VALID


def imo_check_digit(number: int | str) -> int | None:
    """Return the check digit the first six digits of *number* imply, or None if there are not six.

    Args:
        number: an IMO number, with or without its final digit.
    """
    digits = _digits(number)
    if len(digits) < 6:
        return None
    total = sum(weight * int(digit) for weight, digit in zip(IMO_WEIGHTS, digits, strict=False))
    return total % 10


def is_valid_imo(number: int | str | None) -> bool:
    """True when *number* is a well-formed IMO number whose check digit is right."""
    return grade_imo(number) is ImoGrade.VALID


def grade_imo(number: int | str | None) -> ImoGrade:
    """Grade an IMO number without throwing it away.

    A number that fails is still reported and still stored; the grade says what may be done with
    it. See the module docstring for why that distinction is the whole design.
    """
    if number is None:
        return ImoGrade.ABSENT
    digits = _digits(number)
    if not digits:
        return ImoGrade.ABSENT
    if len(digits) != 7:
        return ImoGrade.MALFORMED
    value = int(digits)
    if not IMO_MIN <= value <= IMO_MAX:
        return ImoGrade.MALFORMED
    expected = imo_check_digit(digits)
    if expected is None or expected != int(digits[6]):
        return ImoGrade.INVALID_CHECKSUM
    return ImoGrade.VALID


def normalise_imo(value: int | str | None) -> int | None:
    """Return a seven-digit IMO number read out of whatever the source wrote, or None.

    Accepts "IMO 9164263", "9164263" and "imo9164263". Does *not* apply the checksum: callers that
    need a joinable number ask :func:`grade_imo` as well, and callers recording what a source said
    want the number as reported.
    """
    if value is None:
        return None
    digits = _digits(value)
    if len(digits) != 7:
        return None
    number = int(digits)
    return number if IMO_MIN <= number <= IMO_MAX else None


def flag_for_mmsi(mmsi: int | str | None) -> str | None:
    """Return the flag state implied by an MMSI's first three digits, or None when unknown.

    None covers both "this MID is not in the table" and "this is not an MMSI". A wrong flag on a
    sanctioned hull is worse than a missing one, so nothing is inferred from a partial match.
    """
    digits = _digits(mmsi)
    if len(digits) != 9:
        return None
    return MID_FLAGS.get(digits[:3])


def mmsi_is_plausible(mmsi: int | str | None) -> bool:
    """True when an MMSI could have been assigned to a ship station.

    Ship stations are nine digits whose MID is in the 200-775 range. Everything else - coast
    stations, SAR aircraft, AtoN beacons, group calls - starts outside it, and a track that claims
    to be a vessel while transmitting one of those identifiers is reporting something other than a
    hull.
    """
    digits = _digits(mmsi)
    if len(digits) != 9:
        return False
    mid = int(digits[:3])
    return 200 <= mid <= 775


def _digits(value: int | str | None) -> str:
    """Return just the digits of a reported identifier."""
    if value is None:
        return ""
    return "".join(character for character in str(value) if character.isdigit())
