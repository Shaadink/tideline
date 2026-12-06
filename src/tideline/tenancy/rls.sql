-- TIDELINE row-level security policies (feature M11).
-- Canonical source: docker/postgres/init/20-rls.sql
-- This file mirrors the policies for reference; Postgres executes the docker/init version.
--
-- Architecture rule 7: gold facts are computed once; tenants are bound only by governance.
-- Therefore gold.vessel_alerts has NO tenant_id column. A tenant sees an alert when its
-- portfolio contains the alert's vessel_key.

-- The app sets the tenant per transaction:
--   SELECT set_config('app.tenant_id', :tid, true);

CREATE OR REPLACE FUNCTION tenancy.current_tenant() RETURNS text
    LANGUAGE sql STABLE PARALLEL SAFE
AS $$
    SELECT NULLIF(current_setting('app.tenant_id', true), '');
$$;

-- tenancy.tenants — tenant sees only own row
ALTER TABLE tenancy.tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenancy.tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenancy.tenants
    USING (tenant_id = tenancy.current_tenant())
    WITH CHECK (tenant_id = tenancy.current_tenant());

-- tenancy.portfolios — tenant sees own portfolios
ALTER TABLE tenancy.portfolios ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenancy.portfolios FORCE ROW LEVEL SECURITY;
CREATE POLICY portfolio_isolation ON tenancy.portfolios
    USING (tenant_id = tenancy.current_tenant());

-- gold.vessel_alerts — tenant sees alerts for vessels in their portfolio
ALTER TABLE gold.vessel_alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE gold.vessel_alerts FORCE ROW LEVEL SECURITY;
CREATE POLICY alert_portfolio_filter ON gold.vessel_alerts
    USING (
        vessel_key IN (
            SELECT vessel_key FROM tenancy.portfolios
            WHERE tenant_id = tenancy.current_tenant()
        )
    );

-- gold.cases — tenant sees own cases
ALTER TABLE gold.cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE gold.cases FORCE ROW LEVEL SECURITY;
CREATE POLICY case_isolation ON gold.cases
    USING (tenant_id = tenancy.current_tenant());
