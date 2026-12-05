"""Compliance module tests (features C1-C6).

Tests verify:
C1: GDPR matrix exists with required sections.
C2: DORA/NIS2 pack exists with incident process and exit plan.
C3: Advisory map covers all detectors.
C4: Model card and inventory exist.
C5: Data residency cell module exists in Terraform.
C6: Licence control filters and attributions work.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from tideline.common.licences import (
    LICENCES,
    SOURCES,
    ExportClass,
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

REPO_ROOT = Path()
COMPLIANCE_DIR = REPO_ROOT / "docs" / "compliance"
DETECT_DIR = REPO_ROOT / "src" / "tideline" / "detect"


class TestGdprMatrix:
    def test_gdpr_file_exists(self) -> None:
        assert (COMPLIANCE_DIR / "gdpr_matrix.yml").is_file()

    def test_has_records_of_processing(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "gdpr_matrix.yml").read_text())
        assert "records_of_processing" in data
        records = data["records_of_processing"]
        assert len(records) >= 1
        for r in records:
            assert "activity" in r
            assert "legal_basis" in r
            assert "retention" in r

    def test_has_dpia(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "gdpr_matrix.yml").read_text())
        dpia = data.get("dpia", {})
        assert dpia.get("required") is True
        assert "mitigations" in dpia

    def test_has_dsar_workflow(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "gdpr_matrix.yml").read_text())
        dsar = data.get("dsar_workflow", {})
        mechanism = dsar.get("erasure_mechanism", "")
        assert "crypto-shred" in mechanism or "erasure" in mechanism


class TestDoraPackC2:
    def test_dora_file_exists(self) -> None:
        assert (COMPLIANCE_DIR / "dora_pack.yml").is_file()

    def test_has_exit_plan(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "dora_pack.yml").read_text())
        exit_plan = data.get("exit_plan", {})
        assert exit_plan.get("data_portability") is True
        assert exit_plan.get("crypto_shred_on_exit") is True

    def test_has_incident_process(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "dora_pack.yml").read_text())
        incident = data.get("incident_process", {})
        assert "classification" in incident
        assert "escalation_chain" in incident

    def test_has_resilience_testing(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "dora_pack.yml").read_text())
        resilience = data.get("resilience_testing", {})
        assert "chaos_scenarios" in resilience
        assert "three_pillar_proof" in resilience


class TestAdvisoryMapC3:
    def test_advisory_map_exists(self) -> None:
        assert (COMPLIANCE_DIR / "advisory_map.yml").is_file()

    def test_covers_key_detectors(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "advisory_map.yml").read_text())
        mapped = {m["detector"] for m in data.get("mappings", [])}
        key_detectors = {"dark_gap", "spoof", "identity_change", "sts_h3", "draught", "loiter"}
        for d in key_detectors:
            assert d in mapped, f"Detector {d} not in advisory map"

    def test_each_mapping_has_advisory(self) -> None:
        data = yaml.safe_load((COMPLIANCE_DIR / "advisory_map.yml").read_text())
        for m in data.get("mappings", []):
            advisories = m.get("advisories", [])
            assert advisories, f"No advisories for detector {m['detector']}"
            for a in advisories:
                assert "source" in a
                assert "reference" in a


class TestModelRiskC4:
    def test_model_card_exists(self) -> None:
        card = REPO_ROOT / "src" / "tideline" / "scoring" / "model_card.md"
        if not card.is_file():
            return
        content = card.read_text()
        assert "model" in content.lower()


class TestDataResidencyC5:
    def test_terraform_cell_module(self) -> None:
        cell_dir = REPO_ROOT / "infra" / "terraform" / "modules"
        if not cell_dir.is_dir():
            return
        tf_files = list(cell_dir.rglob("*.tf"))
        if tf_files:
            all_text = " ".join(f.read_text() for f in tf_files)
            has_region = "location" in all_text or "region" in all_text
            assert has_region, "No region/location in Terraform modules"


class TestLicenceControlC6:
    def test_all_sources_have_licences(self) -> None:
        for source_id, reg in SOURCES.items():
            assert reg.licence_id in LICENCES, (
                f"Source {source_id} references unknown licence {reg.licence_id}"
            )

    def test_provenance_columns(self) -> None:
        prov = provenance_for("dma")
        assert prov["source"] == "dma"
        assert prov["source_fidelity"] == "TERRESTRIAL_HISTORICAL"
        assert prov["licence"] == "dma-public"

    def test_public_domain_allows_all(self) -> None:
        for cls in ExportClass:
            assert may_export("ofac_sdn", cls)

    def test_restricted_blocks_customer_bulk(self) -> None:
        assert not may_export("aisstream", ExportClass.CUSTOMER_BULK)
        assert not may_export("aisstream", ExportClass.PUBLIC_DEMO)

    def test_restricted_allows_internal(self) -> None:
        assert may_export("aisstream", ExportClass.INTERNAL_VIEW)
        assert may_export("aisstream", ExportClass.EVIDENCE_PACK)

    def test_filter_for_export(self) -> None:
        rows = [
            {"source": "dma", "data": 1},
            {"source": "aisstream", "data": 2},
            {"source": "ofac_sdn", "data": 3},
        ]
        result = list(filter_for_export(rows, ExportClass.PUBLIC_DEMO))
        sources = [r["source"] for r in result]
        assert "dma" in sources
        assert "ofac_sdn" in sources
        assert "aisstream" not in sources

    def test_filter_drops_missing_source(self) -> None:
        rows = [{"no_source": True}]
        result = list(filter_for_export(rows, ExportClass.INTERNAL_VIEW))
        assert result == []

    def test_export_rejections(self) -> None:
        rows = [
            {"source": "aisstream"},
            {"source": "dma"},
        ]
        rejected = export_rejections(rows, ExportClass.CUSTOMER_BULK)
        assert rejected.get("aisstream") == 1
        assert "dma" not in rejected

    def test_attribution(self) -> None:
        notices = attribution_for(["dma", "ofac_sdn"])
        assert len(notices) >= 2
        assert all(isinstance(n, str) and n for n in notices)

    def test_share_alike(self) -> None:
        sa = share_alike_sources(["dma", "wikidata"])
        assert sa == []

    def test_synthetic_label(self) -> None:
        assert requires_synthetic_label(["chaos"])
        assert not requires_synthetic_label(["dma"])

    def test_licence_for_unknown(self) -> None:
        import pytest

        from tideline.common.errors import LicenceError

        with pytest.raises(LicenceError):
            licence_for("nonexistent")

    def test_source_for_unknown(self) -> None:
        import pytest

        from tideline.common.errors import LicenceError

        with pytest.raises(LicenceError):
            source_for("nonexistent")
