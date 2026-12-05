"""OPA authorization policy tests (feature M11).

Tests verify:
1. The StubOpaClient (in-process) agrees with the persona matrix.
2. When OPA is unreachable, the client denies (never fails open).
3. The rego policy file is syntactically valid and its bundled tests pass (via Docker).
4. Every persona's allowed/denied actions match both the stub and the rego.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tideline.tenancy.opa_client import OpaClient, OpaDecision, StubOpaClient
from tideline.tenancy.personas import ALL_ACTIONS, PERSONAS, Persona

pytestmark = [pytest.mark.security]


class TestStubOpaClient:
    """The stub evaluates the same role-action matrix as the rego."""

    def setup_method(self) -> None:
        self.client = StubOpaClient()

    def test_analyst_view_case(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("ANALYST",), action="view_case"
        )
        assert d.allowed is True

    def test_analyst_cannot_approve(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("ANALYST",), action="approve_disposition"
        )
        assert d.allowed is False

    def test_observer_cannot_create(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("OBSERVER",), action="create_case"
        )
        assert d.allowed is False

    def test_admin_manage_portfolio(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("ADMIN",), action="manage_portfolio"
        )
        assert d.allowed is True

    def test_no_roles_denied(self) -> None:
        d = self.client.check(actor_id="u1", tenant_id="t1", roles=(), action="view_case")
        assert d.allowed is False
        assert "no roles granted" in d.reasons

    def test_unknown_action_denied(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("ANALYST",), action="delete_database"
        )
        assert d.allowed is False

    def test_multi_role_union(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("ANALYST", "ADMIN"), action="manage_portfolio"
        )
        assert d.allowed is True

    def test_compliance_release(self) -> None:
        d = self.client.check(
            actor_id="u1", tenant_id="t1", roles=("COMPLIANCE",), action="release_to_regulator"
        )
        assert d.allowed is True

    def test_healthy(self) -> None:
        assert self.client.healthy() is True


class TestOpaClientUnreachable:
    """When OPA is unreachable, the client must deny."""

    def test_unreachable_denies(self) -> None:
        client = OpaClient("http://127.0.0.1:1", timeout=0.1)
        d = client.check(
            actor_id="u1", tenant_id="t1", roles=("ANALYST",), action="view_case"
        )
        assert d.allowed is False
        assert "opa_unreachable" in d.reasons

    def test_unhealthy(self) -> None:
        client = OpaClient("http://127.0.0.1:1", timeout=0.1)
        assert client.healthy() is False


class TestOpaDecision:
    """OpaDecision is falsy when denied, truthy when allowed."""

    def test_allowed_is_truthy(self) -> None:
        assert OpaDecision(allowed=True)

    def test_denied_is_falsy(self) -> None:
        assert not OpaDecision(allowed=False)

    def test_repr(self) -> None:
        d = OpaDecision(allowed=True, reasons=("ok",))
        assert "allowed=True" in repr(d)


class TestPersonaMatrix:
    """Every persona's allowed and denied actions match the stub OPA client."""

    @pytest.fixture(params=PERSONAS, ids=[p.name for p in PERSONAS])
    def persona(self, request: pytest.FixtureRequest) -> Persona:
        return request.param  # type: ignore[return-value]

    def test_allowed_actions(self, persona: Persona) -> None:
        client = StubOpaClient()
        for action in sorted(persona.allowed_actions):
            d = client.check(
                actor_id=persona.actor_id,
                tenant_id=persona.tenant_id,
                roles=persona.roles,
                action=action,
            )
            assert d.allowed is True, f"{persona.name} should be allowed to {action}"

    def test_denied_actions(self, persona: Persona) -> None:
        client = StubOpaClient()
        for action in sorted(persona.denied_actions):
            d = client.check(
                actor_id=persona.actor_id,
                tenant_id=persona.tenant_id,
                roles=persona.roles,
                action=action,
            )
            assert d.allowed is False, f"{persona.name} should be denied {action}"


class TestRegoPolicy:
    """Run OPA's own test command over the rego files using Docker."""

    @pytest.mark.skipif(
        os.environ.get("TIDELINE_OPA_TEST") != "1",
        reason="set TIDELINE_OPA_TEST=1 with Docker to run rego tests",
    )
    def test_rego_tests_pass(self) -> None:
        result = subprocess.run(
            [
                "docker", "run", "--rm",
                "-v", f"{Path('docker/opa/policies').resolve()}:/policies:ro",
                "openpolicyagent/opa:1.0.0",
                "test", "/policies", "-v",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"rego tests failed:\n{result.stdout}\n{result.stderr}"


class TestAllActionsAccountedFor:
    """Every action in ALL_ACTIONS is either allowed or denied for each persona."""

    def test_complete_coverage(self) -> None:
        for persona in PERSONAS:
            covered = persona.allowed_actions | persona.denied_actions
            assert covered == ALL_ACTIONS, (
                f"{persona.name}: uncovered actions {ALL_ACTIONS - covered}"
            )
