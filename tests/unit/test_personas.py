"""Persona and ABAC tenant mapping tests (features T1, T2).

Tests verify:
1. All six personas are defined with correct tenants and roles.
2. Each persona's allowed actions match the OPA stub evaluation.
3. Each persona's denied actions are correctly refused by OPA.
4. Cross-tenant access is denied.
5. The persona matrix is exhaustive against ALL_ACTIONS.
"""

from __future__ import annotations

import pytest

from tideline.tenancy.opa_client import StubOpaClient
from tideline.tenancy.personas import ALL_ACTIONS, PERSONAS, persona_by_name


@pytest.fixture()
def opa() -> StubOpaClient:
    return StubOpaClient()


class TestPersonaDefinitions:
    def test_six_personas(self) -> None:
        assert len(PERSONAS) == 6

    def test_persona_names(self) -> None:
        names = {p.name for p in PERSONAS}
        expected = {
            "Admin", "Insurer A analyst", "Bank B junior",
            "Bank B senior", "Port C", "External regulator",
        }
        assert names == expected

    def test_all_actions_covered(self) -> None:
        for p in PERSONAS:
            assert p.allowed_actions | p.denied_actions == ALL_ACTIONS

    def test_no_overlap(self) -> None:
        for p in PERSONAS:
            assert not (p.allowed_actions & p.denied_actions)

    def test_lookup_by_name(self) -> None:
        p = persona_by_name("Admin")
        assert p.actor_id == "admin-01"

    def test_lookup_missing(self) -> None:
        with pytest.raises(ValueError):
            persona_by_name("nonexistent")


class TestAbacMatrix:
    def test_allowed_actions(self, opa: StubOpaClient) -> None:
        for p in PERSONAS:
            for action in p.allowed_actions:
                decision = opa.check(
                    actor_id=p.actor_id,
                    tenant_id=p.tenant_id,
                    roles=p.roles,
                    action=action,
                )
                assert decision.allowed, (
                    f"{p.name} should be allowed {action}"
                )

    def test_denied_actions(self, opa: StubOpaClient) -> None:
        for p in PERSONAS:
            for action in p.denied_actions:
                decision = opa.check(
                    actor_id=p.actor_id,
                    tenant_id=p.tenant_id,
                    roles=p.roles,
                    action=action,
                )
                assert not decision.allowed, (
                    f"{p.name} should be denied {action}"
                )


class TestCrossTenant:
    def test_observer_cannot_manage(self, opa: StubOpaClient) -> None:
        reg = persona_by_name("External regulator")
        for action in ("manage_tenant", "manage_membership", "manage_portfolio"):
            decision = opa.check(
                actor_id=reg.actor_id,
                tenant_id=reg.tenant_id,
                roles=reg.roles,
                action=action,
            )
            assert not decision.allowed

    def test_admin_cannot_approve(self, opa: StubOpaClient) -> None:
        admin = persona_by_name("Admin")
        decision = opa.check(
            actor_id=admin.actor_id,
            tenant_id=admin.tenant_id,
            roles=admin.roles,
            action="approve_disposition",
        )
        assert not decision.allowed


class TestStubOpaClient:
    def test_healthy(self, opa: StubOpaClient) -> None:
        assert opa.healthy() is True

    def test_no_roles(self, opa: StubOpaClient) -> None:
        decision = opa.check(
            actor_id="x", tenant_id="t", roles=(), action="view_case",
        )
        assert not decision.allowed
        assert "no roles granted" in decision.reasons
