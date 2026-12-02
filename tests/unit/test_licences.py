"""Module 2: licences, provenance and export control (architecture rule 10, feature C6)."""

from __future__ import annotations

import pytest

from tideline.common.errors import LicenceError
from tideline.common.licences import (
    LICENCES,
    SOURCES,
    ExportClass,
    SourceFidelity,
    attribution_for,
    export_rejections,
    filter_for_export,
    licence_for,
    may_export,
    provenance_for,
    requires_synthetic_label,
    share_alike_sources,
    source_for,
)

pytestmark = pytest.mark.unit


class TestRegistry:
    def test_every_source_points_at_a_known_licence(self) -> None:
        for source in SOURCES.values():
            assert source.licence_id in LICENCES, source.source

    def test_every_source_id_matches_its_key(self) -> None:
        for key, registration in SOURCES.items():
            assert key == registration.source

    def test_an_unknown_licence_is_never_assumed_permissive(self) -> None:
        with pytest.raises(LicenceError, match="unknown licence"):
            licence_for("made-up-licence")

    def test_an_unregistered_source_cannot_be_ingested(self) -> None:
        with pytest.raises(LicenceError, match="unregistered source"):
            source_for("mystery-feed")

    def test_provenance_returns_the_three_required_columns(self) -> None:
        provenance = provenance_for("digitraffic")
        assert provenance == {
            "source": "digitraffic",
            "source_fidelity": "TERRESTRIAL_LIVE",
            "licence": "digitraffic-cc-by-4.0",
        }

    def test_satellite_fidelity_exists_but_is_never_produced(self) -> None:
        """The adapter seam for licensed satellite AIS exists; no source emits it."""
        assert SourceFidelity.SATELLITE_LICENSED
        produced = {registration.fidelity for registration in SOURCES.values()}
        assert SourceFidelity.SATELLITE_LICENSED not in produced


class TestFidelity:
    def test_synthetic_is_not_observed(self) -> None:
        assert SourceFidelity.SYNTHETIC.is_observed is False
        assert SourceFidelity.SYNTHETIC.requires_synthetic_label is True

    def test_real_fidelities_are_observed(self) -> None:
        for fidelity in (
            SourceFidelity.TERRESTRIAL_LIVE,
            SourceFidelity.TERRESTRIAL_HISTORICAL,
            SourceFidelity.OFFICIAL_REGISTER,
            SourceFidelity.SAR_DERIVED,
        ):
            assert fidelity.is_observed is True
            assert fidelity.requires_synthetic_label is False

    def test_generated_sources_are_synthetic(self) -> None:
        for source in ("chaos", "demo"):
            assert SOURCES[source].fidelity is SourceFidelity.SYNTHETIC

    def test_the_synthetic_label_requirement_is_detected(self) -> None:
        assert requires_synthetic_label(["dma", "demo"]) is True
        assert requires_synthetic_label(["dma", "digitraffic"]) is False


class TestExportControl:
    def test_public_domain_data_may_go_anywhere(self) -> None:
        for export_class in ExportClass:
            assert may_export("ofac_sdn", export_class) is True

    def test_community_stream_rows_may_not_be_redistributed(self) -> None:
        """aisstream's terms grant use, not redistribution, so bulk and public are refused."""
        assert may_export("aisstream", ExportClass.INTERNAL_VIEW) is True
        assert may_export("aisstream", ExportClass.EVIDENCE_PACK) is True
        assert may_export("aisstream", ExportClass.CUSTOMER_BULK) is False
        assert may_export("aisstream", ExportClass.PUBLIC_DEMO) is False

    def test_aishub_has_the_same_restriction(self) -> None:
        assert may_export("aishub", ExportClass.CUSTOMER_BULK) is False

    def test_a_bulk_export_drops_rows_it_may_not_redistribute(self) -> None:
        rows = [
            {"source": "dma", "mmsi": 1},
            {"source": "aisstream", "mmsi": 2},
            {"source": "digitraffic", "mmsi": 3},
        ]
        kept = list(filter_for_export(rows, ExportClass.CUSTOMER_BULK))
        assert [row["mmsi"] for row in kept] == [1, 3]

    def test_an_internal_view_keeps_everything_permitted(self) -> None:
        rows = [{"source": "aisstream", "mmsi": 2}]
        assert list(filter_for_export(rows, ExportClass.INTERNAL_VIEW)) == rows

    def test_a_row_without_provenance_has_no_permission(self) -> None:
        rows = [{"mmsi": 1}, {"source": None, "mmsi": 2}]
        assert list(filter_for_export(rows, ExportClass.INTERNAL_VIEW)) == []

    def test_withheld_rows_are_counted_so_the_export_can_explain_itself(self) -> None:
        rows = [
            {"source": "dma"},
            {"source": "aisstream"},
            {"source": "aisstream"},
            {"mmsi": 9},
        ]
        rejections = export_rejections(rows, ExportClass.PUBLIC_DEMO)
        assert rejections == {"aisstream": 2, "<missing-source>": 1}

    def test_nothing_is_withheld_when_everything_is_permitted(self) -> None:
        rows = [{"source": "dma"}, {"source": "ofac_sdn"}]
        assert export_rejections(rows, ExportClass.PUBLIC_DEMO) == {}


class TestAttribution:
    def test_attribution_is_deduplicated_and_sorted_for_reproducible_packs(self) -> None:
        notices = attribution_for(["dma", "digitraffic", "dma"])
        assert notices == sorted(set(notices))
        assert len(notices) == 2

    def test_every_licence_with_attribution_contributes_a_notice(self) -> None:
        notices = attribution_for(["marinecadastre"])
        assert notices == ["Source: U.S. Government (public domain)"]

    def test_share_alike_sources_are_flagged_for_the_export_banner(self) -> None:
        odbl_sources = [source.source for source in SOURCES.values() if source.licence.share_alike]
        assert share_alike_sources(SOURCES.keys()) == sorted(odbl_sources)

    def test_synthetic_attribution_says_it_is_not_a_real_observation(self) -> None:
        assert "SYNTHETIC" in attribution_for(["chaos"])[0]


class TestLicenceTable:
    def test_every_licence_declares_at_least_one_permitted_export(self) -> None:
        for licence in LICENCES.values():
            assert licence.allowed_exports, licence.licence_id

    def test_every_licence_id_matches_its_key(self) -> None:
        for key, licence in LICENCES.items():
            assert key == licence.licence_id

    def test_restricted_licences_explain_themselves(self) -> None:
        """A refusal a user cannot understand is a bug, so restricted licences carry notes."""
        for licence in LICENCES.values():
            if ExportClass.CUSTOMER_BULK not in licence.allowed_exports:
                assert licence.notes, licence.licence_id

    def test_share_alike_licences_explain_the_obligation(self) -> None:
        for licence in LICENCES.values():
            if licence.share_alike:
                assert licence.notes
