"""Module 8: the four sanctions list adapters (feature M1).

Each adapter is tested against a hand-written excerpt in its publisher's real shape, kept in
``tests/fixtures/sanctions``. The subjects are invented - the fixtures are labelled SYNTHETIC and
designate nobody - but the element names, the nesting, the prose identifier types and the
publishers' own quirks are copied from the real publications, because those quirks are the whole
difficulty.

What is checked everywhere: the IMO number survives, because it is the only key that joins a
designation to a hull; nothing in the file is silently dropped; and generated data never acquires
an official label.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.reference.sanctions.base import (
    ParseResult,
    SanctionsParseError,
    SanctionsSnapshot,
    parse_date_ms,
    parse_imo,
    parse_mmsi,
)
from tideline.reference.sanctions.eu import EuSanctionsAdapter
from tideline.reference.sanctions.models import ListId, Measure, SubjectType
from tideline.reference.sanctions.ofac import OfacAdapter, flag_code
from tideline.reference.sanctions.snapshot import adapter_for
from tideline.reference.sanctions.uk import UkSanctionsAdapter
from tideline.reference.sanctions.un import UnSanctionsAdapter, imo_in_text

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sanctions"
#: When these fixtures were "fetched": 2026-11-28T04:40:00Z.
FETCHED_MS = 1_795_840_800_000


def snapshot(name: str, *, list_id: ListId) -> SanctionsSnapshot:
    """Load a fixture as a snapshot, honestly labelled."""
    return SanctionsSnapshot.from_path(
        FIXTURES / name,
        list_id=list_id,
        fetched_ts_ms=FETCHED_MS,
        fidelity=SourceFidelity.SYNTHETIC,
    )


class TestOfac:
    """The OFAC sdnList schema."""

    def test_every_entry_reaches_an_outcome(self) -> None:
        result = OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_SDN))
        assert result.seen == 4
        assert result.unaccounted == 0
        assert len(result.assertions) == 3
        assert [item.reason for item in result.rejected] == ["missing_uid"]

    def test_a_designated_vessel_keeps_its_identifiers(self) -> None:
        result = OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_SDN))
        vessel = next(item for item in result.assertions if item.subject_type is SubjectType.VESSEL)
        assert vessel.subject_key == "ofac:90001"
        assert vessel.imo == 9164263
        assert vessel.mmsi == 373100100
        assert vessel.call_sign == "H3ZZ1"
        assert vessel.flag == "PA"
        assert vessel.measure is Measure.VESSEL_BLOCKING
        assert vessel.vessel_keys() == ("imo:9164263", "mmsi:373100100")

    def test_aliases_are_kept_for_screening(self) -> None:
        result = OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_SDN))
        vessel = next(item for item in result.assertions if item.imo == 9164263)
        assert set(vessel.subject_aliases) == {"EMBER STAR", "POLAR EMBER"}

    def test_the_publication_date_is_the_valid_from(self) -> None:
        # OFAC's classic XML publishes no per-entry listing date. Every entry's validity therefore
        # starts at the publication that carried it, and nothing is invented.
        result = OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_SDN))
        published = parse_date_ms("11/28/2026")
        assert published is not None
        assert {item.valid_from_ms for item in result.assertions} == {published}
        assert all(item.valid_to_ms == SENTINEL_END_MS for item in result.assertions)

    def test_a_person_keeps_their_date_of_birth_and_a_vessel_does_not(self) -> None:
        result = OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_SDN))
        person = next(item for item in result.assertions if item.subject_type is SubjectType.PERSON)
        assert person.subject_name == "ALEX SAMPLEPERSON"
        assert person.date_of_birth == "14 Mar 1972"
        vessel = next(item for item in result.assertions if item.imo == 9164263)
        assert vessel.date_of_birth is None

    def test_an_owner_is_carried_as_a_linked_entity(self) -> None:
        result = OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_SDN))
        vessel = next(item for item in result.assertions if item.imo == 9164263)
        assert vessel.linked_entities == ("EMBER MARITIME SERVICES LTD",)

    def test_a_flag_we_cannot_map_stays_null(self) -> None:
        # A wrong flag on a sanctioned hull is worse than a missing one.
        assert flag_code("Panama") == "PA"
        assert flag_code("Republic of Nowhere") is None
        assert flag_code(None) is None

    def test_the_consolidated_list_uses_the_same_parser(self) -> None:
        result = OfacAdapter(list_id=ListId.OFAC_CONS).parse(
            snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_CONS)
        )
        assert {item.list_id for item in result.assertions} == {ListId.OFAC_CONS}
        assert {item.source for item in result.assertions} == {"ofac_cons"}

    def test_a_snapshot_from_another_list_is_refused(self) -> None:
        with pytest.raises(SanctionsParseError, match="different list"):
            OfacAdapter().parse(snapshot("ofac_sdn_sample.xml", list_id=ListId.OFAC_CONS))

    def test_an_adapter_cannot_be_built_for_a_list_it_does_not_read(self) -> None:
        with pytest.raises(ValueError, match="not an OFAC list"):
            OfacAdapter(list_id=ListId.UN_SANCTIONS)


class TestUk:
    """The FCDO UK Sanctions List CSV."""

    FIXTURE = "uk_sanctions_list_sample.csv"

    def parse(self, name: str | None = None) -> ParseResult:
        """Parse one UK fixture."""
        return UkSanctionsAdapter().parse(
            snapshot(name or self.FIXTURE, list_id=ListId.UK_SANCTIONS)
        )

    def test_the_preamble_is_skipped_and_the_header_found(self) -> None:
        result = self.parse()
        # Five designations in the file plus the one row that carries no key: nine rows, six
        # outcomes, because a designation is not a row (D-109).
        assert result.seen == 6
        assert result.unaccounted == 0
        assert len(result.assertions) == 4

    def test_the_rows_of_one_designation_become_one_subject(self) -> None:
        result = self.parse()
        keys = [item.subject_key for item in result.assertions]
        assert keys.count("uk:SYN0001") == 1

    def test_a_ship_keeps_its_imo_and_its_publisher_key(self) -> None:
        result = self.parse()
        ship = next(item for item in result.assertions if item.subject_key == "uk:SYN0001")
        assert ship.subject_type is SubjectType.VESSEL
        assert ship.subject_name == "NORDIC EMBER"
        assert ship.imo == 9164263, "the publisher writes it as 'IMO9164263'"
        assert ship.flag == "PA", "published as 'Panama'"
        assert ship.measure is Measure.VESSEL_BLOCKING
        assert ship.programme == "Synthetic Regime"
        assert ship.valid_from_ms == parse_date_ms("28/11/2026")

    def test_the_identifiers_are_taken_from_whichever_row_states_them(self) -> None:
        # The alias rows leave the vessel columns blank. A parser that read only the row it
        # picked would lose the IMO of nine designated hulls in ten.
        result = self.parse()
        ship = next(item for item in result.assertions if item.subject_key == "uk:SYN0001")
        assert ship.imo == 9164263
        assert ship.remarks == "Synthetic statement of reasons."

    def test_every_other_name_becomes_an_alias(self) -> None:
        # Screening against a list that kept only the primary name screens against a tenth of
        # what the publisher said.
        result = self.parse()
        ship = next(item for item in result.assertions if item.subject_key == "uk:SYN0001")
        assert ship.subject_name == "NORDIC EMBER"
        cyrillic = "\u042d\u041c\u0411\u0415\u0420"  # the non-Latin rendering the row carries
        assert set(ship.subject_aliases) == {"EMBER NORD", "NORDIC AMBER", cyrillic}
        assert "NORDIC EMBER" not in ship.subject_aliases

    def test_the_primary_name_wins_over_a_variation_of_it(self) -> None:
        result = self.parse()
        person = next(item for item in result.assertions if item.subject_key == "uk:SYN0002")
        assert person.subject_name == "SAMPLEPERSON ALEX"
        assert person.subject_aliases == ("SAMPLEPERSON ALEKS",)
        assert person.date_of_birth == "14/03/1972"

    def test_the_unique_id_is_the_key_not_the_ofsi_group_id(self) -> None:
        # OFSI group ids exist only for subjects that were also on the retired consolidated
        # list: they are blank for 3,846 rows of the December 2026 publication.
        result = self.parse()
        keys = {item.subject_key for item in result.assertions}
        assert "uk:SYN0003" in keys
        assert "uk:9001" not in keys

    def test_a_row_with_no_publisher_key_is_rejected_not_invented(self) -> None:
        # Without the publisher's own key there is nothing stable to join tomorrow's
        # publication on.
        result = self.parse()
        assert [item.reason for item in result.rejected] == [
            "missing_group_id",
            "missing_name",
        ]

    def test_a_designation_with_no_name_anywhere_is_rejected(self) -> None:
        result = self.parse()
        rejected = next(item for item in result.rejected if item.reason == "missing_name")
        assert "SYN0005" in rejected.detail

    def test_the_retired_ofsi_shape_still_parses(self) -> None:
        # Columns are matched by meaning, not by name, so the shape OFSI published until
        # January 2026 still reads. This is the test that would have caught the rename.
        result = self.parse("uk_conlist_sample.csv")
        assert result.unaccounted == 0
        ship = next(item for item in result.assertions if item.subject_type is SubjectType.VESSEL)
        assert ship.subject_key == "uk:UK9001"
        assert ship.imo == 9164263
        assert ship.mmsi == 373100100
        assert ship.flag == "PA"

    def test_a_file_with_no_header_is_rejected_whole(self) -> None:
        body = b"nothing,useful\n1,2\n"
        result = UkSanctionsAdapter().parse(
            SanctionsSnapshot(
                list_id=ListId.UK_SANCTIONS,
                body=body,
                fetched_ts_ms=FETCHED_MS,
                fidelity=SourceFidelity.SYNTHETIC,
            )
        )
        assert result.assertions == ()
        assert [item.reason for item in result.rejected] == ["no_header"]
        assert result.unaccounted == 0


class TestEu:
    """The EU FSD XML export."""

    def test_every_entity_reaches_an_outcome(self) -> None:
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        assert result.seen == 7
        assert result.unaccounted == 0
        # One entity with no key, one with a key and no name: both are reported, neither is
        # dropped, because a designation TIDELINE failed to read is indistinguishable from a
        # subject who was never listed.
        assert [item.reason for item in result.rejected] == ["missing_logical_id", "missing_name"]

    def test_the_first_alias_is_the_name_and_the_rest_are_aliases(self) -> None:
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        vessel = next(item for item in result.assertions if item.imo == 9164263)
        assert vessel.subject_name == "NORDIC EMBER"
        assert vessel.subject_aliases == ("EMBER STAR",)
        assert vessel.subject_type is SubjectType.VESSEL
        assert vessel.call_sign == "H3ZZ1"
        assert vessel.flag == "PA"

    def test_entry_into_force_beats_publication_date(self) -> None:
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        vessel = next(item for item in result.assertions if item.imo == 9164263)
        assert vessel.valid_from_ms == parse_date_ms("2026-11-21")

    def test_a_company_imo_number_does_not_become_a_hull(self) -> None:
        # The EU labels an IMO *company* number "IMO (vessel identification)" on records that
        # are plainly shipping companies. A hull join on one files somebody else's sanction
        # against an innocent vessel (D-117).
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        company = next(item for item in result.assertions if item.subject_key == "eu:900005")
        assert company.imo is None
        assert company.subject_type is SubjectType.ENTITY
        assert (company.raw_entry or {})["imo_company_number"] == "5342883", (
            "the publisher said it; it belongs in the evidence, just not in the join key"
        )

    def test_a_ship_the_eu_had_to_publish_as_an_enterprise_is_still_a_ship(self) -> None:
        # The EU schema has no vessel subject type, so a designated hull arrives typed as an
        # enterprise. Where the record describes a ship and the IMO checks out, saying so is
        # what lets the designation join an AIS track.
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        ship = next(item for item in result.assertions if item.subject_key == "eu:900006")
        assert ship.imo == 9164275
        assert ship.subject_type is SubjectType.VESSEL
        assert ship.measure is Measure.VESSEL_BLOCKING

    def test_a_vessel_the_publisher_typed_keeps_its_imo_as_published(self) -> None:
        # A typed vessel record is a statement, not an inference: its IMO is kept whatever the
        # check digit says, because dropping it would lose the entry's only join key over a typo.
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        vessel = next(item for item in result.assertions if item.subject_key == "eu:900001")
        assert vessel.imo == 9164263
        assert vessel.mmsi == 373100100

    def test_a_split_person_name_is_joined(self) -> None:
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        person = next(item for item in result.assertions if item.subject_type is SubjectType.PERSON)
        assert person.subject_name == "ALEX SAMPLEPERSON"
        assert person.country == "GB"
        assert person.date_of_birth == "1972-03-14"

    def test_the_programme_comes_from_the_regulation(self) -> None:
        result = EuSanctionsAdapter().parse(
            snapshot("eu_fsd_sample.xml", list_id=ListId.EU_SANCTIONS)
        )
        assert {item.programme for item in result.assertions} == {"SYN-MAR", "SYN-FIN"}


class TestUn:
    """The UN consolidated list XML."""

    def test_individuals_and_entities_are_both_read(self) -> None:
        result = UnSanctionsAdapter().parse(
            snapshot("un_consolidated_sample.xml", list_id=ListId.UN_SANCTIONS)
        )
        assert result.seen == 4
        assert result.unaccounted == 0
        assert [item.reason for item in result.rejected] == ["missing_dataid"]

    def test_a_vessel_hidden_in_an_entity_comment_is_recognised(self) -> None:
        result = UnSanctionsAdapter().parse(
            snapshot("un_consolidated_sample.xml", list_id=ListId.UN_SANCTIONS)
        )
        vessel = next(item for item in result.assertions if item.imo == 9164263)
        assert vessel.subject_type is SubjectType.VESSEL
        assert vessel.subject_name == "NORDIC EMBER"
        assert vessel.measure is Measure.VESSEL_BLOCKING
        assert vessel.programme == "Synthetica"

    def test_a_company_naming_two_hulls_gets_neither(self) -> None:
        # Two IMO numbers in one comment means the entry describes a fleet. Attaching the
        # designation to either hull would assert something the UN did not publish.
        result = UnSanctionsAdapter().parse(
            snapshot("un_consolidated_sample.xml", list_id=ListId.UN_SANCTIONS)
        )
        company = next(item for item in result.assertions if item.subject_key == "un:900003")
        assert company.imo is None
        assert company.subject_type is SubjectType.ENTITY

    def test_the_imo_pattern_reads_the_forms_the_un_uses(self) -> None:
        assert imo_in_text("Crude oil tanker, IMO 9164263, flag of convenience") == 9164263
        assert imo_in_text("IMO Number: 9164263") == 9164263
        assert imo_in_text("IMO no. 9164263") == 9164263
        assert imo_in_text("vessels IMO 9164263 and IMO 9164264") is None
        assert imo_in_text("no number here") is None

    def test_a_person_keeps_their_listing_date(self) -> None:
        result = UnSanctionsAdapter().parse(
            snapshot("un_consolidated_sample.xml", list_id=ListId.UN_SANCTIONS)
        )
        person = next(item for item in result.assertions if item.subject_key == "un:900001")
        assert person.subject_name == "ALEX SAMPLEPERSON"
        assert person.valid_from_ms == parse_date_ms("2026-10-01")
        assert person.subject_aliases == ("ALEKS SAMPLEPERSON",)


class TestEveryAdapter:
    """What must be true of all four."""

    CASES = (
        (ListId.OFAC_SDN, "ofac_sdn_sample.xml"),
        (ListId.UK_SANCTIONS, "uk_conlist_sample.csv"),
        (ListId.EU_SANCTIONS, "eu_fsd_sample.xml"),
        (ListId.UN_SANCTIONS, "un_consolidated_sample.xml"),
    )

    @pytest.mark.parametrize(("list_id", "name"), CASES)
    def test_generated_data_never_becomes_an_official_register(
        self, list_id: ListId, name: str
    ) -> None:
        # Architecture rule 9. The fidelity comes from the snapshot, not from the list id, so a
        # fixture or a demo file cannot inherit the publisher's authority.
        result = adapter_for(list_id).parse(snapshot(name, list_id=list_id))
        assert result.assertions
        assert all(item.source_fidelity is SourceFidelity.SYNTHETIC for item in result.assertions)
        assert all(item.is_synthetic for item in result.assertions)

    @pytest.mark.parametrize(("list_id", "name"), CASES)
    def test_every_assertion_carries_its_evidence(self, list_id: ListId, name: str) -> None:
        loaded = snapshot(name, list_id=list_id)
        result = adapter_for(list_id).parse(loaded)
        assert result.snapshot_hash == loaded.digest
        assert all(item.snapshot_hash == loaded.digest for item in result.assertions)
        assert all(item.licence for item in result.assertions)

    @pytest.mark.parametrize(("list_id", "name"), CASES)
    def test_parsing_twice_produces_the_same_ids(self, list_id: ListId, name: str) -> None:
        first = adapter_for(list_id).parse(snapshot(name, list_id=list_id))
        second = adapter_for(list_id).parse(snapshot(name, list_id=list_id))
        assert [item.assertion_id for item in first.assertions] == [
            item.assertion_id for item in second.assertions
        ]

    @pytest.mark.parametrize(("list_id", "name"), CASES)
    def test_the_system_time_is_when_we_learned_it(self, list_id: ListId, name: str) -> None:
        result = adapter_for(list_id).parse(
            snapshot(name, list_id=list_id), system_ts_ms=FETCHED_MS + 1_000
        )
        assert {item.system_from_ms for item in result.assertions} == {FETCHED_MS + 1_000}
        assert all(item.is_current_belief for item in result.assertions)


class TestFieldHelpers:
    """The shared coercions, which every adapter depends on."""

    def test_an_imo_is_read_out_of_prose_and_validated(self) -> None:
        assert parse_imo("IMO 9164263") == 9164263
        assert parse_imo(" 9164263 ") == 9164263
        assert parse_imo("916426") is None
        assert parse_imo("") is None
        assert parse_imo(None) is None

    def test_an_mmsi_is_read_and_bounded(self) -> None:
        assert parse_mmsi("373100100") == 373100100
        assert parse_mmsi("3731001000") is None
        assert parse_mmsi("abc") is None

    def test_the_date_formats_the_publishers_use_are_all_read(self) -> None:
        expected = parse_date_ms("2026-11-28")
        assert expected is not None
        for form in ("28/11/2026", "28 Nov 2026", "2026/11/28"):
            assert parse_date_ms(form) == expected, form

    def test_an_unreadable_date_is_none_rather_than_a_guess(self) -> None:
        assert parse_date_ms("sometime last winter") is None
        assert parse_date_ms(None) is None
