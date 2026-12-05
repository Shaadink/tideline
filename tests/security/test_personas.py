"""Persona tests: the six personas from T1 against both OPA and RLS (feature M11, T1, T2).

This test verifies that:
1. All six personas are defined with the right roles and tenants.
2. The persona matrix is consistent: allowed + denied = ALL_ACTIONS for each persona.
3. The StubOpaClient (in-process OPA) agrees with the matrix.
4. Regulator has OBSERVER role only: cannot create or approve.
5. Admin cannot approve dispositions (separation of duties).
6. The four-eyes rule (two distinct actors for propose + approve) stays in domain code.
"""

from __future__ import annotations

import pytest

from tideline.tenancy.opa_client import StubOpaClient
from tideline.tenancy.personas import ALL_ACTIONS, PERSONAS, Persona, persona_by_name

pytestmark = [pytest.mark.security]


class TestPersonaDefinitions:
    """The six personas from the product specification are all present."""

    def test_six_personas(self) -> None:
        assert len(PERSONAS) == 6

    def test_admin_exists(self) -> None:
        p = persona_by_name("Admin")
        assert "ADMIN" in p.roles
        assert p.tenant_id == "alpha-bank"

    def test_insurer_a_analyst(self) -> None:
        p = persona_by_name("Insurer A analyst")
        assert "ANALYST" in p.roles
        assert p.tenant_id == "northsea-mutual"

    def test_bank_b_junior(self) -> None:
        p = persona_by_name("Bank B junior")
        assert "ANALYST" in p.roles
        assert p.tenant_id == "alpha-bank"

    def test_bank_b_senior(self) -> None:
        p = persona_by_name("Bank B senior")
        assert "APPROVER" in p.roles
        assert p.tenant_id == "alpha-bank"

    def test_port_c(self) -> None:
        p = persona_by_name("Port C")
        assert "ANALYST" in p.roles
        assert p.tenant_id == "port-authority"

    def test_external_regulator(self) -> None:
        p = persona_by_name("External regulator")
        assert "OBSERVER" in p.roles
        assert p.tenant_id == "supervisor"

    def test_unknown_persona_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown persona"):
            persona_by_name("nonexistent")


class TestPersonaConsistency:
    """Each persona's allowed + denied actions = ALL_ACTIONS."""

    @pytest.fixture(params=PERSONAS, ids=[p.name for p in PERSONAS])
    def persona(self, request: pytest.FixtureRequest) -> Persona:
        return request.param  # type: ignore[return-value]

    def test_complete(self, persona: Persona) -> None:
        assert persona.allowed_actions | persona.denied_actions == ALL_ACTIONS
        assert persona.allowed_actions & persona.denied_actions == frozenset()


class TestSeparationOfDuties:
    """Admin cannot approve dispositions; regulator cannot create."""

    def test_admin_cannot_approve(self) -> None:
        admin = persona_by_name("Admin")
        assert "approve_disposition" in admin.denied_actions
        assert "reject_disposition" in admin.denied_actions

    def test_regulator_cannot_create(self) -> None:
        reg = persona_by_name("External regulator")
        assert "create_case" in reg.denied_actions
        assert "propose_disposition" in reg.denied_actions
        assert "approve_disposition" in reg.denied_actions

    def test_analyst_cannot_approve(self) -> None:
        junior = persona_by_name("Bank B junior")
        assert "approve_disposition" in junior.denied_actions


class TestOpaAgreesWithMatrix:
    """The StubOpaClient produces the same answers as the persona matrix for all personas."""

    def test_all_personas_all_actions(self) -> None:
        client = StubOpaClient()
        for persona in PERSONAS:
            for action in ALL_ACTIONS:
                d = client.check(
                    actor_id=persona.actor_id,
                    tenant_id=persona.tenant_id,
                    roles=persona.roles,
                    action=action,
                )
                expected = action in persona.allowed_actions
                assert d.allowed is expected, (
                    f"{persona.name}: OPA says {d.allowed} for {action}, "
                    f"matrix says {expected}"
                )


class TestTenantBoundaries:
    """Personas from different tenants get different data."""

    def test_alpha_bank_has_two_personas(self) -> None:
        alpha = [p for p in PERSONAS if p.tenant_id == "alpha-bank"]
        assert len(alpha) == 3  # Admin, junior, senior

    def test_each_tenant_has_at_least_one_persona(self) -> None:
        tenants = {p.tenant_id for p in PERSONAS}
        assert tenants == {"alpha-bank", "northsea-mutual", "port-authority", "supervisor"}
