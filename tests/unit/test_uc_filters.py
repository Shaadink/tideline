"""Static tests for Unity Catalog row filters and column masks (feature M11).

The SQL in databricks/uc/ is applied on Day 7 when the workspace exists. These tests verify
the SQL files are syntactically present, reference the right schemas and tables, and use the
correct filter patterns.
"""

from __future__ import annotations

from pathlib import Path

UC_DIR = Path("databricks/uc")


class TestRowFiltersSql:
    """The row_filters.sql file exists and uses correct patterns."""

    def test_file_exists(self) -> None:
        assert (UC_DIR / "row_filters.sql").is_file()

    def test_contains_alert_row_filter(self) -> None:
        sql = (UC_DIR / "row_filters.sql").read_text()
        assert "alert_row_filter" in sql

    def test_alert_filter_uses_portfolio_join(self) -> None:
        sql = (UC_DIR / "row_filters.sql").read_text()
        assert "tenancy.portfolios" in sql
        assert "vessel_key" in sql

    def test_case_filter_uses_tenant_id(self) -> None:
        sql = (UC_DIR / "row_filters.sql").read_text()
        assert "case_row_filter" in sql
        assert "tenant_id" in sql

    def test_no_direct_tenant_on_alerts(self) -> None:
        """Alert filter uses portfolio join, not a tenant_id column (rule 7)."""
        sql = (UC_DIR / "row_filters.sql").read_text()
        lines = [line for line in sql.split("\n") if "alert_row_filter" in line.lower()]
        for line in lines:
            assert "tenant_id" not in line or "portfolios" in line or "current_user_tenant" in line


class TestColumnMasksSql:
    """The column_masks.sql file exists and masks PII."""

    def test_file_exists(self) -> None:
        assert (UC_DIR / "column_masks.sql").is_file()

    def test_masks_mmsi(self) -> None:
        sql = (UC_DIR / "column_masks.sql").read_text()
        assert "mask_mmsi" in sql

    def test_masks_vessel_name(self) -> None:
        sql = (UC_DIR / "column_masks.sql").read_text()
        assert "mask_vessel_name" in sql

    def test_observer_gets_masked(self) -> None:
        sql = (UC_DIR / "column_masks.sql").read_text()
        assert "tideline_observers" in sql

    def test_pseudonymised_name(self) -> None:
        """Observer gets a hashed vessel name, not NULL."""
        sql = (UC_DIR / "column_masks.sql").read_text()
        assert "SHA2" in sql or "sha2" in sql
