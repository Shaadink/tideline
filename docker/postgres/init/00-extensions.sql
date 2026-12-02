-- TIDELINE postgres bootstrap, part 1: extensions, schemas and the application role.
-- Row-level security policies and tables live in 10-schema.sql / 20-rls.sql (module 11).
-- This file runs once, as superuser, on first container start.

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS citext;

-- Schemas: public facts are computed once and bound by governance only (architecture rule 7).
CREATE SCHEMA IF NOT EXISTS core;        -- vessels, identities, positions summary
CREATE SCHEMA IF NOT EXISTS gold;        -- alerts, voyages, scores
CREATE SCHEMA IF NOT EXISTS ledger;      -- bitemporal sanctions assertions
CREATE SCHEMA IF NOT EXISTS tenancy;     -- tenants, memberships, portfolios, keys
CREATE SCHEMA IF NOT EXISTS workbench;   -- cases, notes, attachments, dispositions
CREATE SCHEMA IF NOT EXISTS audit;       -- append-only audit trail
CREATE SCHEMA IF NOT EXISTS proof;       -- three-pillar receipts
CREATE SCHEMA IF NOT EXISTS finops;      -- usage counters, showback

-- The application connects as a NOSUPERUSER, NOBYPASSRLS role so RLS is always enforced.
DO $$
DECLARE
  app_user text := current_setting('tideline.app_user', true);
  app_pass text := current_setting('tideline.app_password', true);
BEGIN
  app_user := coalesce(app_user, 'tideline_app');
  app_pass := coalesce(app_pass, 'tideline-app-dev-secret');
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_user) THEN
    EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
                   app_user, app_pass);
  END IF;
  EXECUTE format('GRANT USAGE ON SCHEMA core, gold, ledger, tenancy, workbench, audit, proof, finops TO %I',
                 app_user);
END
$$;

-- Read-only role used by the DuckDB oracle and analysts; it never writes.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tideline_readonly') THEN
    CREATE ROLE tideline_readonly LOGIN PASSWORD 'tideline-readonly-dev-secret'
      NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
  END IF;
  GRANT USAGE ON SCHEMA core, gold, ledger, proof TO tideline_readonly;
END
$$;

COMMENT ON SCHEMA core IS 'Public maritime facts: vessels, identity history, position summaries.';
COMMENT ON SCHEMA gold IS 'Derived product tables: alerts, voyages, risk scores. Versioned MERGE only.';
COMMENT ON SCHEMA ledger IS 'Bitemporal sanctions ledger: valid time x system time, closed sentinel 9999-12-31.';
COMMENT ON SCHEMA audit IS 'Append-only. No UPDATE or DELETE grants are ever issued here.';
