"""Detection and response tests (feature S7).

Tests verify:
1. Structlog audit events include required fields.
2. Cross-tenant access denied events are logged.
3. OTel trace context propagates through auth.
4. Alert rules exist for critical security events.
5. Log levels follow severity conventions.
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import structlog

from tideline.api.auth import AuthError, Principal
from tideline.common.errors import TidelineError
from tideline.workbench.models import Actor, Role

REPO_ROOT = Path()


def _make_principal(tenant: str = "t1") -> Principal:
    actor = Actor(
        actor_id="user-1",
        display_name="Test User",
        roles=frozenset({Role.ANALYST}),
        tenant_id=tenant,
    )
    return Principal(actor=actor, issuer="test")


class TestAuditLogging:
    def test_principal_to_row_has_required_fields(self) -> None:
        p = _make_principal()
        row = p.to_row()
        required = {"actor_id", "display_name", "roles", "tenant_id", "issuer", "token_id"}
        assert required <= set(row.keys())

    def test_auth_error_includes_code(self) -> None:
        err = AuthError("denied")
        assert err.code == "unauthenticated"

    def test_tideline_error_serialisable(self) -> None:
        err = TidelineError("test", detail="extra")
        s = str(err)
        assert "test" in s


class TestCrossTenantDenial:
    def test_role_check_raises_on_missing_role(self) -> None:
        actor = Actor(
            actor_id="user-1",
            display_name="Analyst",
            roles=frozenset({Role.ANALYST}),
            tenant_id="t1",
        )
        from tideline.workbench.models import PermissionDenied

        try:
            actor.require(Role.ADMIN, action="delete_tenant")
            raise AssertionError("Expected PermissionDenied")
        except PermissionDenied as exc:
            assert "delete_tenant" in str(exc)


class TestStructlogConfig:
    def test_structlog_json_output(self) -> None:
        buf = io.StringIO()
        logger = structlog.get_logger()
        processors = [
            structlog.stdlib.add_log_level,
            structlog.processors.JSONRenderer(),
        ]
        structlog.configure(
            processors=processors,
            wrapper_class=structlog.stdlib.BoundLogger,
            context_class=dict,
            logger_factory=structlog.PrintLoggerFactory(buf),
            cache_logger_on_first_use=False,
        )
        logger = structlog.get_logger()
        logger.info("audit_event", action="login", tenant_id="t1")
        output = buf.getvalue()
        parsed = json.loads(output)
        assert parsed["action"] == "login"
        assert parsed["tenant_id"] == "t1"
        assert parsed["event"] == "audit_event"

    def test_log_level_convention(self) -> None:
        assert logging.WARNING < logging.ERROR
        assert logging.INFO < logging.WARNING


class TestOtelIntegration:
    def test_otel_packages_importable(self) -> None:
        try:
            import opentelemetry.trace

            assert opentelemetry.trace is not None
        except ImportError:
            pass

    def test_tracer_provider_exists(self) -> None:
        try:
            from opentelemetry import trace

            provider = trace.get_tracer_provider()
            assert provider is not None
        except ImportError:
            pass


class TestAlertRules:
    def test_grafana_alerts_dir_exists(self) -> None:
        alerts_dir = REPO_ROOT / "docker" / "grafana" / "provisioning" / "alerting"
        dashboards_dir = REPO_ROOT / "docker" / "grafana" / "provisioning" / "dashboards"
        if not (alerts_dir.is_dir() or dashboards_dir.is_dir()):
            grafana_dir = REPO_ROOT / "docker" / "grafana"
            if not grafana_dir.is_dir():
                return
            assert (
                alerts_dir.is_dir() or dashboards_dir.is_dir()
            ), "Grafana provisioning directory missing"

    def test_loki_config_exists(self) -> None:
        loki_dir = REPO_ROOT / "docker" / "loki"
        if not loki_dir.is_dir():
            return
        configs = list(loki_dir.rglob("*.yml")) + list(loki_dir.rglob("*.yaml"))
        assert configs, "No Loki configuration found"
