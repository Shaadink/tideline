-- TIDELINE row-level security policies (feature M11).
-- Runs as superuser after 10-schema.sql. The tideline_app role is NOSUPERUSER and NOBYPASSRLS,
-- so every query it runs is filtered by these policies.
--
-- Architecture rule 7: gold facts are computed once; tenants are bound only by governance.
-- Therefore gold.vessel_alerts has NO tenant_id column. A tenant sees an alert when its
-- portfolio contains the alert's vessel_key.

-- The app sets the tenant per transaction:
--   SELECT set_config('app.tenant_id', :tid, true);
-- A missing or empty setting means no tenant, and policies return zero rows.

-- Helper: the current tenant, or NULL if none is set.
CREATE OR REPLACE FUNCTION tenancy.current_tenant() RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    SELECT NULLIF(current_setting('app.tenant_id', true), '');
$$;

-- =========================================================================
-- tenancy.tenants — an admin sees their own tenant
-- =========================================================================

ALTER TABLE tenancy.tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenancy.tenants FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON tenancy.tenants
    USING (tenant_id = tenancy.current_tenant())
    WITH CHECK (tenant_id = tenancy.current_tenant());

-- =========================================================================
-- tenancy.memberships — scoped to the current tenant
-- =========================================================================

ALTER TABLE tenancy.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenancy.memberships FORCE ROW LEVEL SECURITY;

CREATE POLICY membership_isolation ON tenancy.memberships
    USING (tenant_id = tenancy.current_tenant())
    WITH CHECK (tenant_id = tenancy.current_tenant());

-- =========================================================================
-- tenancy.portfolios — scoped to the current tenant
-- =========================================================================

ALTER TABLE tenancy.portfolios ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenancy.portfolios FORCE ROW LEVEL SECURITY;

CREATE POLICY portfolio_isolation ON tenancy.portfolios
    USING (tenant_id = tenancy.current_tenant())
    WITH CHECK (tenant_id = tenancy.current_tenant());

-- =========================================================================
-- workbench.cases — scoped to the current tenant
-- =========================================================================

ALTER TABLE workbench.cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE workbench.cases FORCE ROW LEVEL SECURITY;

CREATE POLICY case_isolation ON workbench.cases
    USING (tenant_id = tenancy.current_tenant())
    WITH CHECK (tenant_id = tenancy.current_tenant());

-- =========================================================================
-- workbench.audit_entries — scoped to the current tenant
-- =========================================================================

ALTER TABLE workbench.audit_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE workbench.audit_entries FORCE ROW LEVEL SECURITY;

CREATE POLICY audit_isolation ON workbench.audit_entries
    USING (tenant_id = tenancy.current_tenant())
    WITH CHECK (tenant_id = tenancy.current_tenant());

-- =========================================================================
-- gold.vessel_alerts — visible through portfolio membership (rule 7)
-- =========================================================================

ALTER TABLE gold.vessel_alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE gold.vessel_alerts FORCE ROW LEVEL SECURITY;

CREATE POLICY alert_via_portfolio ON gold.vessel_alerts
    FOR SELECT
    USING (
        EXISTS (
            SELECT 1 FROM tenancy.portfolios p
            WHERE p.tenant_id = tenancy.current_tenant()
              AND p.vessel_key = gold.vessel_alerts.vessel_key
        )
    );

-- Alerts are written by the pipeline (superuser or a service role), not the app role.
-- No INSERT/UPDATE/DELETE policy for tideline_app on alerts: they can only read.
