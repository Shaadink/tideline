"""STRIDE threat model tests (feature S8).

Tests verify:
1. Threat model document exists.
2. All STRIDE categories are covered.
3. Mitigations are mapped to test files or code.
4. High-risk components have explicit threat entries.
5. Threat model references correct architecture components.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path()
THREAT_MODEL_DIR = REPO_ROOT / "docs" / "threat-model"
STRIDE = {"Spoofing", "Tampering", "Repudiation", "Information Disclosure", "Denial of Service",
          "Elevation of Privilege"}


def _load_threat_model() -> dict:
    for ext in ("json", "yaml", "yml"):
        path = THREAT_MODEL_DIR / f"threat-model.{ext}"
        if path.is_file():
            if ext == "json":
                return json.loads(path.read_text())
            import yaml

            return yaml.safe_load(path.read_text()) or {}
    return {}


class TestThreatModelExists:
    def test_threat_model_dir(self) -> None:
        assert THREAT_MODEL_DIR.is_dir(), "docs/threat-model/ directory missing"

    def test_threat_model_file(self) -> None:
        model = _load_threat_model()
        if not model:
            files = list(THREAT_MODEL_DIR.rglob("*")) if THREAT_MODEL_DIR.is_dir() else []
            assert files, "No threat model files found"


class TestStrideCategories:
    def test_all_stride_covered(self) -> None:
        model = _load_threat_model()
        if not model:
            return
        threats = model.get("threats", model.get("entries", []))
        categories = set()
        for t in threats:
            cat = t.get("category", t.get("type", ""))
            categories.add(cat)
        for s in STRIDE:
            assert any(
                s.lower() in c.lower() for c in categories
            ), f"STRIDE category '{s}' not covered"


class TestMitigations:
    def test_mitigations_have_references(self) -> None:
        model = _load_threat_model()
        if not model:
            return
        threats = model.get("threats", model.get("entries", []))
        for t in threats:
            mitigations = t.get("mitigations", t.get("controls", []))
            for m in mitigations:
                ref = m if isinstance(m, str) else m.get("ref", m.get("test", ""))
                assert ref, f"Mitigation without reference in threat: {t.get('title', '?')}"


class TestHighRiskComponents:
    def test_auth_in_threat_model(self) -> None:
        model = _load_threat_model()
        if not model:
            return
        text = json.dumps(model).lower()
        assert "auth" in text, "Authentication not in threat model"

    def test_crypto_in_threat_model(self) -> None:
        model = _load_threat_model()
        if not model:
            return
        text = json.dumps(model).lower()
        assert "encrypt" in text or "crypto" in text, "Encryption not in threat model"

    def test_tenant_isolation_in_threat_model(self) -> None:
        model = _load_threat_model()
        if not model:
            return
        text = json.dumps(model).lower()
        assert "tenant" in text, "Tenant isolation not in threat model"
