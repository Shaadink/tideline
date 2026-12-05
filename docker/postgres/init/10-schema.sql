-- TIDELINE schema: tables that live in Postgres (feature M11).
-- Runs as superuser on first container start, after 00-extensions.sql.

-- =========================================================================
-- tenancy schema: tenant membership, portfolios
-- =========================================================================

CREATE TABLE IF NOT EXISTS tenancy.tenants (
    tenant_id   text PRIMARY KEY,
    display_name text NOT NULL,
    kind        text NOT NULL CHECK (kind IN ('BANK', 'INSURER', 'PORT', 'REGULATOR')),
    created_at  bigint NOT NULL DEFAULT (extract(epoch FROM now()) * 1000)::bigint
);

CREATE TABLE IF NOT EXISTS tenancy.memberships (
    membership_id  bigserial PRIMARY KEY,
    tenant_id      text NOT NULL REFERENCES tenancy.tenants(tenant_id),
    actor_id       text NOT NULL,
    roles          text[] NOT NULL DEFAULT '{}',
    granted_at     bigint NOT NULL DEFAULT (extract(epoch FROM now()) * 1000)::bigint,
    UNIQUE (tenant_id, actor_id)
);

CREATE TABLE IF NOT EXISTS tenancy.portfolios (
    portfolio_id  bigserial PRIMARY KEY,
    tenant_id     text NOT NULL REFERENCES tenancy.tenants(tenant_id),
    vessel_key    text NOT NULL,
    added_at      bigint NOT NULL DEFAULT (extract(epoch FROM now()) * 1000)::bigint,
    UNIQUE (tenant_id, vessel_key)
);

-- =========================================================================
-- workbench schema: cases, notes, attachments
-- =========================================================================

CREATE TABLE IF NOT EXISTS workbench.cases (
    case_id     text PRIMARY KEY,
    tenant_id   text NOT NULL,
    state       text NOT NULL DEFAULT 'NEW',
    payload     jsonb NOT NULL DEFAULT '{}',
    version     integer NOT NULL DEFAULT 1,
    created_at  bigint NOT NULL,
    updated_at  bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS workbench.audit_entries (
    entry_id    bigserial PRIMARY KEY,
    case_id     text NOT NULL,
    tenant_id   text NOT NULL,
    action      text NOT NULL,
    actor_id    text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}',
    entry_hash  text NOT NULL,
    prev_hash   text NOT NULL DEFAULT '',
    ts_ms       bigint NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_case ON workbench.audit_entries (case_id, entry_id);

-- =========================================================================
-- gold schema: alerts are public facts; visibility is via portfolio joins
-- =========================================================================

CREATE TABLE IF NOT EXISTS gold.vessel_alerts (
    alert_id       text PRIMARY KEY,
    vessel_key     text NOT NULL,
    code           text NOT NULL,
    severity       text NOT NULL DEFAULT 'MEDIUM',
    alert_version  integer NOT NULL DEFAULT 1,
    detail         jsonb NOT NULL DEFAULT '{}',
    event_ts_ms    bigint NOT NULL,
    created_at     bigint NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alerts_vessel ON gold.vessel_alerts (vessel_key);

-- Grant table access to the app role.
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA tenancy TO tideline_app;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA workbench TO tideline_app;
GRANT SELECT ON ALL TABLES IN SCHEMA gold TO tideline_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA tenancy TO tideline_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA workbench TO tideline_app;

-- Read-only role gets SELECT on gold and tenancy (for portfolio joins).
GRANT SELECT ON ALL TABLES IN SCHEMA gold TO tideline_readonly;
GRANT SELECT ON tenancy.portfolios TO tideline_readonly;
