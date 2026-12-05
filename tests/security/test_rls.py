"""Postgres row-level security tests (feature M11).

These tests verify that:
1. The tideline_app role is NOSUPERUSER and NOBYPASSRLS.
2. FORCE ROW LEVEL SECURITY is on every protected table.
3. A tenant sees only its own data (cases, portfolios, memberships).
4. A tenant sees alerts only for vessels in its portfolio (rule 7).
5. An empty tenant setting returns zero rows.
6. A previously-set-then-cleared tenant returns zero rows (the '' case).
7. One alert on a shared hull is visible to both tenants with that vessel in their portfolio.

These tests require Docker with Postgres running. They connect as tideline_app (NOSUPERUSER).
"""

from __future__ import annotations

import os
from typing import Any, Final

import pytest

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None  # type: ignore[assignment]

pytestmark = [
    pytest.mark.security,
    pytest.mark.skipif(psycopg is None, reason="psycopg not installed"),
    pytest.mark.skipif(
        os.environ.get("TIDELINE_RLS_TEST") != "1",
        reason="set TIDELINE_RLS_TEST=1 with Postgres running to enable RLS tests",
    ),
]

PG_HOST: Final[str] = os.environ.get("TIDELINE_PG_HOST", "localhost")
PG_PORT: Final[int] = int(os.environ.get("TIDELINE_PG_PORT", "5432"))
PG_DB: Final[str] = os.environ.get("TIDELINE_PG_DB", "tideline")

SUPER_DSN: Final[str] = f"postgresql://tideline:tideline-dev-secret@{PG_HOST}:{PG_PORT}/{PG_DB}"
APP_DSN: Final[str] = (
    f"postgresql://tideline_app:tideline-app-dev-secret@{PG_HOST}:{PG_PORT}/{PG_DB}"
)


def _exec(
    dsn: str, sql: str, params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Execute SQL and return rows as dicts."""
    with (
        psycopg.connect(dsn, row_factory=dict_row) as conn,  # type: ignore[union-attr]
        conn.cursor() as cur,
    ):
        cur.execute(sql, params)
        if cur.description:
            return [dict(row) for row in cur.fetchall()]
        return []


def _exec_as_tenant(
    tenant_id: str, sql: str, params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Execute SQL as tideline_app with tenant set."""
    with (
        psycopg.connect(APP_DSN, row_factory=dict_row) as conn,  # type: ignore[union-attr]
        conn.cursor() as cur,
    ):
        cur.execute(
            "SELECT set_config('app.tenant_id', %(tid)s, false)",
            {"tid": tenant_id},
        )
        cur.execute(sql, params)
        if cur.description:
            return [dict(row) for row in cur.fetchall()]
        return []


@pytest.fixture(autouse=True, scope="module")
def _seed_data() -> None:
    """Seed test data as superuser, then clean up after the module."""
    setup_sql = """
    -- Tenants
    INSERT INTO tenancy.tenants (tenant_id, display_name, kind)
    VALUES ('t-alpha', 'Alpha Bank', 'BANK'), ('t-beta', 'Beta Insurer', 'INSURER')
    ON CONFLICT DO NOTHING;

    -- Memberships
    INSERT INTO tenancy.memberships (tenant_id, actor_id, roles)
    VALUES ('t-alpha', 'alice', '{ANALYST}'), ('t-beta', 'bob', '{APPROVER}')
    ON CONFLICT DO NOTHING;

    -- Portfolios
    INSERT INTO tenancy.portfolios (tenant_id, vessel_key)
    VALUES ('t-alpha', 'imo:1111111'), ('t-alpha', 'imo:9999999'),
           ('t-beta', 'imo:2222222'), ('t-beta', 'imo:9999999')
    ON CONFLICT DO NOTHING;

    -- Cases
    INSERT INTO workbench.cases (case_id, tenant_id, state, created_at, updated_at)
    VALUES ('c-alpha-1', 't-alpha', 'NEW', 1000, 1000),
           ('c-beta-1', 't-beta', 'NEW', 1000, 1000)
    ON CONFLICT DO NOTHING;

    -- Alerts (public facts, no tenant_id)
    INSERT INTO gold.vessel_alerts (alert_id, vessel_key, code, severity, event_ts_ms, created_at)
    VALUES ('a-1111', 'imo:1111111', 'DARK_GAP', 'HIGH', 1000, 1000),
           ('a-2222', 'imo:2222222', 'SPOOF_JUMP', 'MEDIUM', 1000, 1000),
           ('a-9999', 'imo:9999999', 'STS_MEETING', 'HIGH', 1000, 1000)
    ON CONFLICT DO NOTHING;
    """
    _exec(SUPER_DSN, setup_sql)
    yield  # type: ignore[misc]
    cleanup_sql = """
    DELETE FROM workbench.audit_entries WHERE case_id IN ('c-alpha-1', 'c-beta-1');
    DELETE FROM workbench.cases WHERE case_id IN ('c-alpha-1', 'c-beta-1');
    DELETE FROM gold.vessel_alerts WHERE alert_id IN ('a-1111', 'a-2222', 'a-9999');
    DELETE FROM tenancy.portfolios WHERE tenant_id IN ('t-alpha', 't-beta');
    DELETE FROM tenancy.memberships WHERE tenant_id IN ('t-alpha', 't-beta');
    DELETE FROM tenancy.tenants WHERE tenant_id IN ('t-alpha', 't-beta');
    """
    _exec(SUPER_DSN, cleanup_sql)


class TestAppRoleConstraints:
    """The app role must be NOSUPERUSER and NOBYPASSRLS."""

    def test_app_role_is_not_superuser(self) -> None:
        rows = _exec(
            APP_DSN,
            "SELECT rolsuper, rolbypassrls FROM pg_roles "
            "WHERE rolname = 'tideline_app'",
        )
        assert len(rows) == 1
        assert rows[0]["rolsuper"] is False

    def test_app_role_cannot_bypass_rls(self) -> None:
        rows = _exec(
            APP_DSN,
            "SELECT rolbypassrls FROM pg_roles "
            "WHERE rolname = 'tideline_app'",
        )
        assert len(rows) == 1
        assert rows[0]["rolbypassrls"] is False


class TestForceRls:
    """FORCE ROW LEVEL SECURITY must be set on protected tables."""

    @pytest.mark.parametrize("table", [
        "tenancy.tenants", "tenancy.memberships", "tenancy.portfolios",
        "workbench.cases", "workbench.audit_entries", "gold.vessel_alerts",
    ])
    def test_force_rls_enabled(self, table: str) -> None:
        schema, name = table.split(".")
        rows = _exec(
            SUPER_DSN,
            """
            SELECT relrowsecurity, relforcerowsecurity
            FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
            WHERE n.nspname = %(schema)s AND c.relname = %(name)s
            """,
            {"schema": schema, "name": name},
        )
        assert len(rows) == 1
        assert rows[0]["relrowsecurity"] is True
        assert rows[0]["relforcerowsecurity"] is True


class TestTenantIsolation:
    """A tenant sees only its own data."""

    def test_alpha_sees_only_alpha_cases(self) -> None:
        rows = _exec_as_tenant("t-alpha", "SELECT case_id FROM workbench.cases")
        ids = {r["case_id"] for r in rows}
        assert "c-alpha-1" in ids
        assert "c-beta-1" not in ids

    def test_beta_sees_only_beta_cases(self) -> None:
        rows = _exec_as_tenant("t-beta", "SELECT case_id FROM workbench.cases")
        ids = {r["case_id"] for r in rows}
        assert "c-beta-1" in ids
        assert "c-alpha-1" not in ids

    def test_alpha_sees_only_alpha_portfolios(self) -> None:
        rows = _exec_as_tenant("t-alpha", "SELECT vessel_key FROM tenancy.portfolios")
        keys = {r["vessel_key"] for r in rows}
        assert "imo:1111111" in keys
        assert "imo:2222222" not in keys

    def test_alpha_sees_only_alpha_memberships(self) -> None:
        rows = _exec_as_tenant("t-alpha", "SELECT actor_id FROM tenancy.memberships")
        actors = {r["actor_id"] for r in rows}
        assert "alice" in actors
        assert "bob" not in actors


class TestAlertViaPortfolio:
    """Alerts are visible through portfolio membership, not tenant_id (rule 7)."""

    def test_alpha_sees_alerts_for_its_vessels(self) -> None:
        rows = _exec_as_tenant("t-alpha", "SELECT alert_id FROM gold.vessel_alerts")
        ids = {r["alert_id"] for r in rows}
        assert "a-1111" in ids
        assert "a-2222" not in ids

    def test_beta_sees_alerts_for_its_vessels(self) -> None:
        rows = _exec_as_tenant("t-beta", "SELECT alert_id FROM gold.vessel_alerts")
        ids = {r["alert_id"] for r in rows}
        assert "a-2222" in ids
        assert "a-1111" not in ids

    def test_shared_hull_alert_visible_to_both(self) -> None:
        """imo:9999999 is in both portfolios: both see a-9999."""
        q = (
            "SELECT alert_id FROM gold.vessel_alerts "
            "WHERE alert_id = 'a-9999'"
        )
        alpha = _exec_as_tenant("t-alpha", q)
        beta = _exec_as_tenant("t-beta", q)
        assert len(alpha) == 1
        assert len(beta) == 1


class TestEmptyTenant:
    """No tenant set, or cleared tenant, gives zero rows."""

    def test_no_tenant_gives_zero_rows(self) -> None:
        with (
            psycopg.connect(APP_DSN, row_factory=dict_row) as conn,  # type: ignore[union-attr]
            conn.cursor() as cur,
        ):
            cur.execute("SELECT * FROM workbench.cases")
            assert cur.fetchall() == []

    def test_cleared_tenant_gives_zero_rows(self) -> None:
        """After setting then clearing, '' returns nothing."""
        with (
            psycopg.connect(APP_DSN, row_factory=dict_row) as conn,  # type: ignore[union-attr]
            conn.cursor() as cur,
        ):
            cur.execute(
                "SELECT set_config('app.tenant_id', 't-alpha', false)",
            )
            cur.execute("SELECT * FROM workbench.cases")
            rows_before = cur.fetchall()
            assert len(rows_before) > 0
            cur.execute(
                "SELECT set_config('app.tenant_id', '', false)",
            )
            cur.execute("SELECT * FROM workbench.cases")
            rows_after = cur.fetchall()
            assert rows_after == []


class TestInsertIsolation:
    """WITH CHECK prevents inserting data for another tenant."""

    def test_cannot_insert_case_for_other_tenant(self) -> None:
        with psycopg.connect(APP_DSN, row_factory=dict_row) as conn:  # type: ignore[union-attr]
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.tenant_id', 't-alpha', true)",
                )
                err = psycopg.errors.InsufficientPrivilege  # type: ignore[union-attr]
                with pytest.raises(err):
                    cur.execute(
                        "INSERT INTO workbench.cases "
                        "(case_id, tenant_id, state, "
                        "created_at, updated_at) "
                        "VALUES ('c-evil', 't-beta', "
                        "'NEW', 999, 999)"
                    )
            conn.rollback()
