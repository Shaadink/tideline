"""Postgres row-level security helpers (feature M11).

The app role (``tideline_app``) is NOSUPERUSER and NOBYPASSRLS, so every query it runs passes
through the RLS policies defined in ``docker/postgres/init/20-rls.sql``. The only thing the
application code must do is set ``app.tenant_id`` at the start of every transaction.

This module provides:
- :func:`set_tenant` — sets the tenant for a transaction via ``set_config``.
- :func:`clear_tenant` — resets tenant to empty (zero-row mode).
- :class:`TenantSession` — a context manager that sets and clears the tenant.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection


def set_tenant(conn: Connection, tenant_id: str) -> None:
    """Set ``app.tenant_id`` for the current transaction.

    Uses ``set_config(..., true)`` so the setting is transaction-local and cannot leak across
    pooled connections.
    """
    if not tenant_id:
        raise ValueError("tenant_id must not be empty")
    conn.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": tenant_id})


def clear_tenant(conn: Connection) -> None:
    """Reset ``app.tenant_id`` to empty, which makes all RLS policies return zero rows."""
    conn.execute(text("SELECT set_config('app.tenant_id', '', true)"))


class TenantSession:
    """Context manager that sets the tenant for the duration of a connection block.

    Usage::

        with engine.connect() as conn, TenantSession(conn, "alpha-bank"):
            rows = conn.execute(text("SELECT * FROM workbench.cases")).fetchall()
    """

    __slots__ = ("_conn", "_tenant_id")

    def __init__(self, conn: Connection, tenant_id: str) -> None:
        self._conn = conn
        self._tenant_id = tenant_id

    def __enter__(self) -> Connection:
        set_tenant(self._conn, self._tenant_id)
        return self._conn

    def __exit__(self, *_: Any) -> None:
        clear_tenant(self._conn)
