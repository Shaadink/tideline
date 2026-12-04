"""Module 9: port state control inspections and detentions (feature M5).

Two claims are being tested, and the second is the one that could get somebody sued:

* every row of an export reaches exactly one outcome, and the counts prove it;
* a detention is attached to a hull only through a valid IMO number, never through a name.

The rest is arithmetic over a window, and it is tested as of a fixed moment, because "two
detentions" with no window and no as-of date is not a fact anybody can check.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tideline.common.errors import ProofFailure
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY
from tideline.entity.imo_checksum import ImoGrade
from tideline.reference.psc import (
    DEFAULT_WINDOW_DAYS,
    HIGH_RISK_DETENTIONS,
    PscAuthority,
    PscInspection,
    PscParseResult,
    PscRegistry,
    bundled_registry,
    bundled_result,
    load_json,
    parse_csv,
    parse_date_ms,
    parse_deficiencies,
    parse_flag,
    parse_rows,
    registry_from_csv,
)

pytestmark = pytest.mark.unit

#: 2026-01-01T00:00:00Z.
BASE_MS = 1_767_225_600_000

HULL = 9164263
OTHER_HULL = 9074729

#: A Paris MoU export, with the column spellings the authority itself uses.
PARIS_HEADER = ",".join(
    (
        "Ship Name",
        "IMO Number",
        "Flag",
        "Date of inspection",
        "Place of inspection",
        "Country of inspection",
        "Deficiency codes",
        "Detention",
        "Duration of detention",
        "Banned",
        "Company",
    )
)
PARIS_ROWS = (
    'NORDIC EMBER,9164263,RU,14-03-2024,ROTTERDAM,NL,"01220,07110",Y,6,N,EMBER MARITIME LTD',
    "BALTIC WARDEN,9074729,DK,19-02-2025,AARHUS,DK,11104,N,,N,WARDEN LINE",
    "GULF LANTERN,,CM,08-05-2025,PIRAEUS,GR,04110,Y,23,Y,",
)
PARIS_CSV = "\n".join((PARIS_HEADER, *PARIS_ROWS)) + "\n"


def inspection(
    *,
    imo: int | None = HULL,
    name: str = "NORDIC EMBER",
    days_before: int = 0,
    detained: bool = True,
    banned: bool = False,
    authority: PscAuthority = PscAuthority.PARIS_MOU,
    port: str = "ROTTERDAM",
    deficiencies: tuple[str, ...] = ("01220",),
) -> PscInspection:
    """One inspection, *days_before* the base date."""
    return PscInspection(
        authority=authority,
        inspected_ms=BASE_MS - days_before * MS_PER_DAY,
        vessel_name=name,
        imo=imo,
        flag="RU",
        port=port,
        country="NL",
        deficiencies=deficiencies,
        detained=detained,
        banned=banned,
        source_fidelity=SourceFidelity.SYNTHETIC,
        licence="tideline-synthetic",
    )


class TestInspection:
    """One record, before any registry touches it."""

    def test_a_valid_imo_makes_the_record_joinable(self) -> None:
        record = inspection()
        assert record.is_joinable
        assert record.vessel_key == f"imo:{HULL}"
        assert record.imo_grade is ImoGrade.VALID

    def test_a_record_with_no_imo_is_kept_and_never_joined(self) -> None:
        # Attaching one ship's detention record to another hull would be defamatory, not
        # approximate: no IMO means no join, and the record still exists.
        record = inspection(imo=None, name="GULF LANTERN")
        assert record.vessel_key is None
        assert not record.is_joinable
        assert record.to_row()["vessel_name"] == "GULF LANTERN"

    def test_a_broken_checksum_is_never_joined_either(self) -> None:
        record = inspection(imo=9164264)
        assert record.imo_grade is ImoGrade.INVALID_CHECKSUM
        assert record.vessel_key is None

    def test_the_record_id_is_the_same_for_the_same_inspection(self) -> None:
        assert inspection().record_id == inspection().record_id
        assert inspection().record_id != inspection(port="ALGECIRAS").record_id

    def test_a_row_carries_its_provenance(self) -> None:
        row = inspection().to_row()
        assert row["source"] == "psc_paris"
        assert row["source_fidelity"] == "SYNTHETIC"
        assert row["licence"] == "tideline-synthetic"
        assert row["deficiency_count"] == 1

    def test_every_authority_maps_to_a_registered_source(self) -> None:
        from tideline.common.licences import source_for

        for authority in PscAuthority:
            assert source_for(authority.source_id).licence is not None


class TestParsing:
    """Reading what an authority published."""

    def test_a_csv_export_becomes_records_and_conserves_every_row(self) -> None:
        result = parse_csv(PARIS_CSV, authority=PscAuthority.PARIS_MOU)
        result.assert_conserved()
        assert result.counts() == {
            "rows_in": 3,
            "accepted": 3,
            "rejected": 0,
            "duplicates": 0,
            "unjoinable": 1,
        }

    def test_a_real_export_is_an_official_register_unless_told_otherwise(self) -> None:
        official = parse_csv(PARIS_CSV, authority=PscAuthority.PARIS_MOU).records[0]
        assert official.source_fidelity is SourceFidelity.OFFICIAL_REGISTER
        assert official.licence == "cc-by-4.0"
        fixture = parse_csv(
            PARIS_CSV, authority=PscAuthority.PARIS_MOU, fidelity=SourceFidelity.SYNTHETIC
        ).records[0]
        assert fixture.source_fidelity is SourceFidelity.SYNTHETIC

    def test_a_row_with_no_date_is_rejected_with_a_reason(self) -> None:
        result = parse_rows(
            [{"ship name": "NORDIC EMBER", "imo number": "9164263"}],
            authority=PscAuthority.PARIS_MOU,
        )
        result.assert_conserved()
        assert [row.reason for row in result.rejected] == ["missing_inspection_date"]

    def test_a_row_with_no_ship_name_is_rejected(self) -> None:
        result = parse_rows(
            [{"imo number": "9164263", "date of inspection": "2025-01-01"}],
            authority=PscAuthority.PARIS_MOU,
        )
        result.assert_conserved()
        assert [row.reason for row in result.rejected] == ["missing_vessel_name"]

    def test_the_same_inspection_published_twice_is_one_record(self) -> None:
        rows = [
            {
                "ship name": "NORDIC EMBER",
                "imo number": "9164263",
                "date of inspection": "2025-03-14",
                "place of inspection": "ROTTERDAM",
                "detention": "Y",
            }
        ] * 2
        result = parse_rows(rows, authority=PscAuthority.PARIS_MOU)
        result.assert_conserved()
        assert result.counts()["accepted"] == 1
        assert result.counts()["duplicates"] == 1

    def test_a_count_of_deficiencies_stays_a_count(self) -> None:
        # Tokyo MoU publishes a number, Paris MoU publishes codes. Inventing codes to make the
        # shapes match would put numbers in a column that holds findings.
        assert parse_deficiencies("3") == (
            "UNSPECIFIED-1",
            "UNSPECIFIED-2",
            "UNSPECIFIED-3",
        )
        assert parse_deficiencies("01220, 07110") == ("01220", "07110")
        assert parse_deficiencies("01220;07110") == ("01220", "07110")
        assert parse_deficiencies(None) == ()
        assert parse_deficiencies("") == ()

    @pytest.mark.parametrize(
        ("written", "expected"),
        [
            ("Y", True),
            ("yes", True),
            ("TRUE", True),
            ("1", True),
            ("N", False),
            ("", False),
            ("-", False),
        ],
    )
    def test_published_yes_no_fields_are_read(self, written: str, expected: bool) -> None:
        assert parse_flag(written) is expected

    def test_an_unrecognisable_yes_no_field_is_not_guessed(self) -> None:
        assert parse_flag("probably") is None

    @pytest.mark.parametrize(
        "written", ["2025-03-14", "14-03-2025", "14/03/2025", "14.03.2025", "2025-03-14 09:00"]
    )
    def test_the_date_forms_authorities_publish_are_all_read(self, written: str) -> None:
        assert parse_date_ms(written) == 1_741_910_400_000

    def test_a_date_that_is_not_a_date_is_none_rather_than_today(self) -> None:
        assert parse_date_ms("soon") is None
        assert parse_date_ms("") is None
        assert parse_date_ms(None) is None

    def test_a_lost_row_is_a_proof_failure(self) -> None:
        # The conservation check is the thing that makes the counts worth printing.
        broken = PscParseResult(records=(), rejected=(), duplicates=0, rows_in=4)
        with pytest.raises(ProofFailure):
            broken.assert_conserved()

    def test_a_column_spelled_differently_is_still_found(self) -> None:
        result = parse_rows(
            [
                {
                    "Vessel Name": "PACIFIC DAWN",
                    "IMO No.": "9123453",
                    "Inspection Date": "2025-09-23",
                    "Port": "SINGAPORE",
                    "Number of deficiencies": "4",
                    "Ship detained": "yes",
                }
            ],
            authority=PscAuthority.TOKYO_MOU,
        )
        result.assert_conserved()
        record = result.records[0]
        assert record.vessel_key == "imo:9123453"
        assert record.detained
        assert record.deficiency_count == 4


class TestRegistry:
    """Indexing inspections by hull."""

    def test_a_hull_s_inspections_come_back_oldest_first(self) -> None:
        registry = PscRegistry(
            [
                inspection(days_before=10, port="ALGECIRAS"),
                inspection(days_before=400, port="ROTTERDAM"),
            ]
        )
        records = registry.records_for(f"imo:{HULL}")
        assert [record.port for record in records] == ["ROTTERDAM", "ALGECIRAS"]

    def test_the_same_record_added_twice_is_held_once(self) -> None:
        registry = PscRegistry([inspection()])
        assert registry.add(inspection()) is False
        assert len(registry) == 1

    def test_an_unjoinable_record_is_kept_apart_and_counted(self) -> None:
        registry = PscRegistry([inspection(), inspection(imo=None, name="GULF LANTERN")])
        assert registry.vessel_keys() == (f"imo:{HULL}",)
        assert [record.vessel_name for record in registry.unjoinable] == ["GULF LANTERN"]

    def test_detentions_are_a_subset_of_inspections(self) -> None:
        registry = PscRegistry(
            [inspection(days_before=5), inspection(days_before=50, detained=False, port="OSLO")]
        )
        assert len(registry.records_for(f"imo:{HULL}")) == 2
        assert len(registry.detentions_for(f"imo:{HULL}")) == 1

    def test_rows_come_out_in_a_deterministic_order(self) -> None:
        records = [inspection(days_before=day, port=f"PORT {day}") for day in (5, 100, 50)]
        assert PscRegistry(records).to_rows() == PscRegistry(reversed(records)).to_rows()


class TestProfile:
    """The numbers the risk score reads."""

    def test_a_hull_never_inspected_is_unknown_not_clean(self) -> None:
        # Rewarding a hull for avoiding inspection would invert the signal.
        profile = PscRegistry().profile(f"imo:{HULL}", as_of_ms=BASE_MS)
        assert profile.is_unknown
        assert profile.detention_rate is None
        assert profile.days_since_detention is None
        assert not profile.is_high_risk

    def test_an_inspected_clean_hull_is_known_and_not_high_risk(self) -> None:
        registry = PscRegistry([inspection(days_before=30, detained=False)])
        profile = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS)
        assert not profile.is_unknown
        assert profile.inspections == 1
        assert profile.detentions == 0
        assert profile.detention_rate == 0.0
        assert not profile.is_high_risk

    def test_two_detentions_in_the_window_is_high_risk(self) -> None:
        registry = PscRegistry(
            [inspection(days_before=20, port="A"), inspection(days_before=300, port="B")]
        )
        profile = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS)
        assert profile.detentions == HIGH_RISK_DETENTIONS
        assert profile.is_high_risk
        assert profile.detention_rate == 1.0

    def test_a_ban_is_high_risk_on_its_own(self) -> None:
        registry = PscRegistry([inspection(days_before=20, detained=False, banned=True)])
        assert registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS).is_high_risk

    def test_an_inspection_outside_the_window_is_not_counted(self) -> None:
        registry = PscRegistry([inspection(days_before=DEFAULT_WINDOW_DAYS + 10)])
        profile = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS)
        assert profile.inspections == 0
        assert profile.is_unknown

    def test_a_profile_never_looks_at_what_happened_after_the_moment_asked_about(self) -> None:
        # A number quoted in an evidence pack has to be recomputable from the same as-of date.
        registry = PscRegistry([inspection(days_before=0, port="LATER")])
        earlier = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS - 10 * MS_PER_DAY)
        assert earlier.inspections == 0
        assert registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS).inspections == 1

    def test_the_profile_says_which_authorities_saw_the_hull(self) -> None:
        registry = PscRegistry(
            [
                inspection(days_before=5),
                inspection(days_before=60, authority=PscAuthority.TOKYO_MOU, port="BUSAN"),
            ]
        )
        profile = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS)
        assert profile.authorities == ("PARIS_MOU", "TOKYO_MOU")

    def test_days_since_the_last_detention_is_measured_from_the_as_of_date(self) -> None:
        registry = PscRegistry([inspection(days_before=40)])
        profile = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS)
        assert profile.days_since_detention == pytest.approx(40.0)

    def test_a_profile_row_is_self_describing(self) -> None:
        registry = PscRegistry([inspection(days_before=40)])
        row = registry.profile(f"imo:{HULL}", as_of_ms=BASE_MS).to_row()
        assert row["window_days"] == DEFAULT_WINDOW_DAYS
        assert row["as_of"].startswith("2026-01-01T")
        assert row["detentions"] == 1
        assert row["unknown"] is False

    def test_every_hull_held_gets_a_profile(self) -> None:
        registry = PscRegistry(
            [inspection(), inspection(imo=OTHER_HULL, name="BALTIC WARDEN", detained=False)]
        )
        profiles = registry.profiles(as_of_ms=BASE_MS)
        assert set(profiles) == {f"imo:{HULL}", f"imo:{OTHER_HULL}"}


class TestBundledDataset:
    """The dataset that ships with the package."""

    def test_it_loads_and_conserves_every_row(self) -> None:
        result = bundled_result()
        result.assert_conserved()
        assert result.counts()["accepted"] == result.counts()["rows_in"]

    def test_every_bundled_record_is_labelled_synthetic(self) -> None:
        # Architecture rule 9: generated data must never be mistaken for an observation.
        assert all(
            record.source_fidelity is SourceFidelity.SYNTHETIC
            for record in bundled_result().records
        )

    def test_the_file_itself_says_it_is_synthetic(self) -> None:
        text = Path("src/tideline/reference/data/psc_detentions.json").read_text(encoding="utf-8")
        payload = json.loads(text)
        assert payload["fidelity"] == "SYNTHETIC"
        assert "SYNTHETIC" in payload["notice"]

    def test_the_registry_it_builds_answers_a_profile(self) -> None:
        registry = bundled_registry()
        profile = registry.profile(f"imo:{HULL}", as_of_ms=1_800_000_000_000)
        assert profile.inspections == 3
        assert profile.detentions == 2
        assert profile.is_high_risk

    def test_the_banned_vessel_in_the_fixture_cannot_be_joined(self) -> None:
        assert [record.vessel_name for record in bundled_registry().unjoinable] == ["GULF LANTERN"]

    def test_it_can_be_loaded_from_a_path_as_well(self) -> None:
        result = load_json(Path("src/tideline/reference/data/psc_detentions.json"))
        assert result.counts() == bundled_result().counts()

    def test_a_csv_can_be_turned_into_a_registry_with_its_counts(self) -> None:
        registry, result = registry_from_csv(PARIS_CSV, authority=PscAuthority.PARIS_MOU)
        assert len(registry) == 3
        assert result.counts()["unjoinable"] == 1
