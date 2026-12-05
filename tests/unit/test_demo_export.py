"""Tests for the public demo exporter (feature M10).

The exporter must:
- Keep only rows whose source permits PUBLIC_DEMO.
- Withhold aishub and aisstream rows with counts.
- Strip query strings from source URLs (they may carry tokens).
- Produce valid DuckDB files.
- Write a manifest with attribution.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.api.demo_export import export_demo


@pytest.fixture()
def output(tmp_path: Path) -> Path:
    """A temporary path for the DuckDB file."""
    return tmp_path / "demo.duckdb"


class TestDemoExport:
    """The exporter filters by licence and writes a manifest."""

    def test_digitraffic_rows_are_kept(self, output: Path) -> None:
        manifest = export_demo(
            findings=[{"source": "digitraffic", "code": "DARK_GAP"}],
            designations=[{"source": "uk_sanctions", "list_id": "uk"}],
            vessels=[{"vessel_key": "imo:1234567"}],
            output=output,
        )
        assert manifest.findings_count == 1
        assert manifest.designations_count == 1
        assert manifest.vessels_count == 1
        assert not manifest.withheld

    def test_aishub_rows_are_withheld(self, output: Path) -> None:
        manifest = export_demo(
            findings=[
                {"source": "digitraffic", "code": "DARK_GAP"},
                {"source": "aishub", "code": "SPOOF"},
            ],
            designations=[],
            vessels=[],
            output=output,
        )
        assert manifest.findings_count == 1
        assert manifest.withheld == {"aishub": 1}

    def test_aisstream_rows_are_withheld(self, output: Path) -> None:
        manifest = export_demo(
            findings=[{"source": "aisstream", "code": "STS"}],
            designations=[],
            vessels=[],
            output=output,
        )
        assert manifest.findings_count == 0
        assert manifest.withheld == {"aisstream": 1}

    def test_query_strings_are_stripped(self, output: Path) -> None:
        import duckdb

        export_demo(
            findings=[{"source": "digitraffic", "source_url": "https://x.fi/data?token=secret"}],
            designations=[],
            vessels=[],
            output=output,
        )
        db = duckdb.connect(str(output), read_only=True)
        try:
            rows = db.execute("SELECT source_url FROM findings").fetchall()
            assert rows[0][0] == "https://x.fi/data"
        finally:
            db.close()

    def test_manifest_file_is_written(self, output: Path) -> None:
        import json

        export_demo(
            findings=[{"source": "digitraffic", "code": "X"}],
            designations=[],
            vessels=[],
            output=output,
        )
        manifest_path = output.with_suffix(".manifest.json")
        assert manifest_path.is_file()
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert data["mode"] == "CAPTURED REPLAY"
        assert isinstance(data["attribution"], list)

    def test_no_aishub_rows_reach_the_output(self, output: Path) -> None:
        """Architecture constraint: no restricted rows in the public demo."""
        import duckdb

        export_demo(
            findings=[
                {"source": "aishub", "code": "X"},
                {"source": "digitraffic", "code": "Y"},
            ],
            designations=[{"source": "aishub", "list_id": "z"}],
            vessels=[],
            output=output,
        )
        db = duckdb.connect(str(output), read_only=True)
        try:
            rows = db.execute("SELECT source FROM findings").fetchall()
            sources = {r[0] for r in rows}
            assert "aishub" not in sources
            drows = db.execute("SELECT source FROM designations").fetchall()
            dsources = {r[0] for r in drows}
            assert "aishub" not in dsources
        finally:
            db.close()

    def test_duckdb_file_is_valid(self, output: Path) -> None:
        import duckdb

        export_demo(
            findings=[{"source": "digitraffic", "code": "DARK_GAP"}],
            designations=[{"source": "uk_sanctions", "list_id": "uk"}],
            vessels=[{"vessel_key": "imo:1234567", "name": "NORDIC EMBER"}],
            output=output,
        )
        db = duckdb.connect(str(output), read_only=True)
        try:
            tables = {r[0] for r in db.execute("SHOW TABLES").fetchall()}
            assert "findings" in tables
            assert "designations" in tables
            assert "vessels" in tables
        finally:
            db.close()

    def test_mode_is_always_captured_replay(self, output: Path) -> None:
        manifest = export_demo(
            findings=[], designations=[], vessels=[], output=output,
        )
        assert manifest.mode == "CAPTURED REPLAY"
