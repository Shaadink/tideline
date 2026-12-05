-- Unity Catalog row filters for tenant isolation (feature M11).
-- Applied on Day 7 when the Databricks workspace exists.
-- These SQL statements are tested statically (test_uc_filters.py) and applied with
-- databricks.yml on Days 6-7.

-- Row filter on gold.vessel_alerts: a tenant sees only alerts for vessels in its portfolio.
-- This mirrors the Postgres RLS policy but in Unity Catalog's row-filter syntax.
CREATE OR REPLACE FUNCTION tideline.gold.alert_row_filter(vessel_key STRING)
RETURN EXISTS (
    SELECT 1 FROM tideline.tenancy.portfolios p
    WHERE p.tenant_id = current_user_tenant()
      AND p.vessel_key = alert_row_filter.vessel_key
);

ALTER TABLE tideline.gold.vessel_alerts
SET ROW FILTER tideline.gold.alert_row_filter ON (vessel_key);

-- Row filter on workbench.cases: a tenant sees only its own cases.
CREATE OR REPLACE FUNCTION tideline.workbench.case_row_filter(tenant_id STRING)
RETURN tenant_id = current_user_tenant();

ALTER TABLE tideline.workbench.cases
SET ROW FILTER tideline.workbench.case_row_filter ON (tenant_id);
