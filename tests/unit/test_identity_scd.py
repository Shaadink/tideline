"""Module 9: IMO-anchored identity history (feature M5).

A hull that changes name, flag and MMSI in the same week is the single strongest dark-fleet
signal in AIS, and it is only visible if identity is stored as a history. The tests here are
built around the three ways the obvious implementation gets it wrong: it treats a field that
stopped being reported as a change, it appends spans so a late observation lands at the end
instead of where it belongs, and it anchors on whatever IMO number was transmitted even when the
checksum says the number cannot be one.
"""

from __future__ import annotations

import random

import pytest

from tideline.common.timeutil import SENTINEL_END_MS
from tideline.entity.identity_scd import (
    IdentityFacts,
    IdentityObservation,
    build_histories,
    build_history,
    identity_rows,
    normalise_text,
)

pytestmark = pytest.mark.unit

#: 2026-01-01T00:00:00Z.
BASE_MS = 1_767_225_600_000
DAY_MS = 86_400_000

#: Checksums are correct on both of these.
HULL = 9164263
OTHER_HULL = 9074729


def day(number: int) -> int:
    """Midnight *number* days after the base date."""
    return BASE_MS + number * DAY_MS


def seen(
    number: int,
    *,
    imo: int | None = HULL,
    mmsi: int | None = 273_123_456,
    name: str | None = "NORDIC EMBER",
    call_sign: str | None = "UABC1",
    flag: str | None = "RU",
    ship_type: int | None = 80,
    event_id: str = "",
) -> IdentityObservation:
    """One static report of *HULL* on day *number*."""
    return IdentityObservation(
        event_ts_ms=day(number),
        imo=imo,
        mmsi=mmsi,
        vessel_name=name,
        call_sign=call_sign,
        flag=flag,
        ship_type=ship_type,
        event_id=event_id or f"e{number:03d}",
        source="digitraffic",
    )


class TestFacts:
    """Comparing two reports of what a hull calls itself."""

    def test_a_reported_value_replaces_the_old_one(self) -> None:
        merged = IdentityFacts(vessel_name="OLD").merge(IdentityFacts(vessel_name="NEW"))
        assert merged.vessel_name == "NEW"

    def test_an_unreported_value_leaves_the_old_one_alone(self) -> None:
        # AIS static messages omit fields constantly; silence is not news.
        merged = IdentityFacts(vessel_name="NORDIC EMBER", call_sign="UABC1").merge(
            IdentityFacts(vessel_name="NORDIC EMBER")
        )
        assert merged.call_sign == "UABC1"

    def test_a_first_report_of_a_field_is_not_a_change(self) -> None:
        before = IdentityFacts(vessel_name="NORDIC EMBER")
        after = IdentityFacts(vessel_name="NORDIC EMBER", flag="RU")
        assert before.differences(after) == ()

    def test_a_field_going_missing_is_not_a_change(self) -> None:
        before = IdentityFacts(vessel_name="NORDIC EMBER", flag="RU")
        after = IdentityFacts(vessel_name="NORDIC EMBER")
        assert before.differences(after) == ()

    def test_a_different_value_is_a_change(self) -> None:
        before = IdentityFacts(vessel_name="NORDIC EMBER", flag="RU")
        after = IdentityFacts(vessel_name="SOUTHERN GLOW", flag="PA")
        assert before.differences(after) == ("vessel_name", "flag")

    def test_changes_are_reported_in_a_fixed_order(self) -> None:
        # The order a change is described in must not depend on dictionary iteration.
        before = IdentityFacts(mmsi=1, vessel_name="A", call_sign="B", flag="C", ship_type=70)
        after = IdentityFacts(mmsi=2, vessel_name="D", call_sign="E", flag="F", ship_type=80)
        assert before.differences(after) == (
            "mmsi",
            "vessel_name",
            "call_sign",
            "flag",
            "ship_type",
        )


class TestAnchoring:
    """Which hull an observation belongs to."""

    def test_a_valid_imo_anchors_the_hull(self) -> None:
        assert seen(0).vessel_key == f"imo:{HULL}"

    def test_a_broken_checksum_never_anchors_a_hull(self) -> None:
        # Two vessels mis-keying the same number must not be merged into one history (D-071).
        observation = seen(0, imo=9164264)
        assert observation.vessel_key == "mmsi:273123456"
        assert not observation.imo_grade.is_joinable

    def test_an_absent_imo_falls_back_to_the_mmsi(self) -> None:
        assert seen(0, imo=None).vessel_key == "mmsi:273123456"

    def test_a_report_with_no_identifier_at_all_is_unknown(self) -> None:
        assert seen(0, imo=None, mmsi=None).vessel_key == "unknown"

    def test_text_is_normalised_before_comparison(self) -> None:
        facts = seen(0, name="  nordic   ember ").facts()
        assert facts.vessel_name == "NORDIC EMBER"

    def test_blank_text_is_nothing_reported(self) -> None:
        assert normalise_text("   ") is None
        assert seen(0, name="").facts().vessel_name is None


class TestSpans:
    """Building the history."""

    def test_one_observation_opens_one_span(self) -> None:
        history = build_history([seen(0)])
        span = history.current
        assert span is not None
        assert span.valid_from_ms == day(0)
        assert span.is_open
        assert span.valid_to_ms == SENTINEL_END_MS
        assert span.changed == ()
        assert history.change_count == 0

    def test_repeating_the_same_identity_does_not_open_a_span(self) -> None:
        history = build_history([seen(number) for number in range(5)])
        assert len(history.spans) == 1
        assert history.spans[0].observations == 5

    def test_a_rename_closes_one_span_and_opens_the_next(self) -> None:
        history = build_history([seen(0), seen(1), seen(2, name="SOUTHERN GLOW")])
        first, second = history.spans
        assert first.facts.vessel_name == "NORDIC EMBER"
        assert first.valid_to_ms == day(2)
        assert first.duration_ms == 2 * DAY_MS
        assert second.valid_from_ms == day(2)
        assert second.changed == ("vessel_name",)
        assert second.is_open
        assert second.duration_ms is None
        assert history.change_count == 1

    def test_spans_are_half_open_so_the_instant_belongs_to_the_new_one(self) -> None:
        history = build_history([seen(0), seen(2, name="SOUTHERN GLOW")])
        at_change = history.at(day(2))
        assert at_change is not None
        assert at_change.facts.vessel_name == "SOUTHERN GLOW"
        assert history.name_at(day(2) - 1) == "NORDIC EMBER"

    def test_nothing_is_known_before_the_first_observation(self) -> None:
        history = build_history([seen(5)])
        assert history.at(day(4)) is None
        assert history.name_at(day(4)) is None

    def test_a_field_that_stops_being_reported_does_not_split_the_history(self) -> None:
        history = build_history([seen(0), seen(1, call_sign=None, flag=None), seen(2)])
        assert len(history.spans) == 1
        assert history.spans[0].facts.call_sign == "UABC1"

    def test_a_field_reported_for_the_first_time_fills_in_quietly(self) -> None:
        history = build_history([seen(0, flag=None), seen(1, flag="RU")])
        assert len(history.spans) == 1
        assert history.spans[0].facts.flag == "RU"

    def test_several_attributes_changing_at_once_is_one_change(self) -> None:
        # A hull that renames, reflags and re-registers its MMSI in one go is the signal; three
        # separate spans at the same instant would hide it.
        history = build_history(
            [seen(0), seen(3, mmsi=351_000_111, name="SOUTHERN GLOW", flag="PA")]
        )
        assert len(history.spans) == 2
        change = history.changes()[0]
        assert change.changed == ("mmsi", "vessel_name", "flag")
        assert change.count == 3
        assert change.at_ms == day(3)

    def test_a_change_can_be_read_by_a_human(self) -> None:
        history = build_history([seen(0), seen(1, name="SOUTHERN GLOW")])
        change = history.changes()[0]
        line = change.describe()
        assert "NORDIC EMBER" in line
        assert "SOUTHERN GLOW" in line
        row = change.to_row()
        assert row["before"] == {"vessel_name": "NORDIC EMBER"}
        assert row["after"] == {"vessel_name": "SOUTHERN GLOW"}
        assert row["changed"] == ["vessel_name"]

    def test_changes_in_a_window_are_half_open(self) -> None:
        history = build_history(
            [seen(0), seen(2, name="SECOND"), seen(4, name="THIRD"), seen(6, name="FOURTH")]
        )
        window = history.changes_in(from_ms=day(2), to_ms=day(6))
        assert [change.at_ms for change in window] == [day(2), day(4)]

    def test_every_name_and_flag_is_remembered_in_order(self) -> None:
        history = build_history(
            [
                seen(0),
                seen(1, name="SECOND", flag="PA"),
                seen(2, name="NORDIC EMBER", flag="RU"),
            ]
        )
        assert history.names() == ("NORDIC EMBER", "SECOND")
        assert history.flags() == ("RU", "PA")

    def test_no_observations_is_an_empty_history_not_an_error(self) -> None:
        history = build_history([])
        assert history.spans == ()
        assert history.current is None
        assert history.change_count == 0
        assert history.vessel_key == "unknown"


class TestLateData:
    """An observation that arrives after the ones that follow it."""

    def test_the_history_is_the_same_whatever_order_it_is_built_in(self) -> None:
        reports = [
            seen(0),
            seen(1),
            seen(4, name="SECOND"),
            seen(5),
            seen(9, name="THIRD", flag="PA"),
        ]
        expected = build_history(reports).to_rows()
        generator = random.Random(20261204)
        for _ in range(10):
            shuffled = list(reports)
            generator.shuffle(shuffled)
            assert build_history(shuffled).to_rows() == expected

    def test_a_backfilled_observation_lands_where_it_belongs(self) -> None:
        # Built without day 2, then again with it: the rename must move, not append.
        without = build_history([seen(0), seen(4, name="SECOND")])
        with_late = build_history([seen(0), seen(4, name="SECOND"), seen(2, name="SECOND")])
        assert without.spans[1].valid_from_ms == day(4)
        assert with_late.spans[1].valid_from_ms == day(2)
        assert len(with_late.spans) == 2

    def test_an_observation_of_another_hull_is_rejected_not_absorbed(self) -> None:
        history = build_history(
            [seen(0), seen(1, imo=OTHER_HULL, name="SOMEONE ELSE")],
            vessel_key=f"imo:{HULL}",
        )
        assert history.rejected == 1
        assert history.names() == ("NORDIC EMBER",)
        assert len(history.spans) == 1


class TestStorageForm:
    """What is written to Delta and Postgres."""

    def test_a_row_says_whether_it_is_the_current_identity(self) -> None:
        history = build_history([seen(0), seen(1, name="SECOND")])
        closed, open_ = history.to_rows()
        assert closed["is_current"] is False
        assert closed["valid_to"] is not None
        assert open_["is_current"] is True
        assert open_["valid_to"] is None
        assert open_["valid_to_ms"] == SENTINEL_END_MS

    def test_a_row_carries_the_tracked_attributes_and_readable_times(self) -> None:
        row = build_history([seen(0)]).to_rows()[0]
        assert row["vessel_key"] == f"imo:{HULL}"
        assert row["vessel_name"] == "NORDIC EMBER"
        assert row["flag"] == "RU"
        assert row["valid_from"].startswith("2026-01-01T")
        assert row["observations"] == 1

    def test_a_mixed_batch_is_split_by_hull(self) -> None:
        histories = build_histories(
            [
                seen(0),
                seen(1, name="SECOND"),
                seen(0, imo=OTHER_HULL, mmsi=351_000_111, name="SOUTHERN GLOW"),
                seen(2, imo=None, mmsi=444_000_222, name="UNKNOWN HULL"),
            ]
        )
        assert set(histories) == {
            f"imo:{HULL}",
            f"imo:{OTHER_HULL}",
            "mmsi:444000222",
        }
        assert histories[f"imo:{HULL}"].change_count == 1
        assert all(history.rejected == 0 for history in histories.values())

    def test_rows_come_out_in_the_same_order_every_time(self) -> None:
        reports = [
            seen(0),
            seen(0, imo=OTHER_HULL, mmsi=351_000_111, name="SOUTHERN GLOW"),
            seen(1, name="SECOND"),
        ]
        first = identity_rows(build_histories(reports))
        second = identity_rows(build_histories(list(reversed(reports))))
        assert first == second
        assert [row["vessel_key"] for row in first] == [
            f"imo:{OTHER_HULL}",
            f"imo:{HULL}",
            f"imo:{HULL}",
        ]
