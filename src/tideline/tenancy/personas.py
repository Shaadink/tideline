"""Persona definitions and the role-action matrix (features M11, T1, T2).

A persona is a named actor with a declared tenant, roles and the actions they may perform.
The matrix is the single source of truth for both RLS tests and OPA tests: if either
enforcement point disagrees with the matrix, the test fails.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class Persona:
    """A test persona: an actor with tenant, roles and expected permissions."""

    name: str
    actor_id: str
    tenant_id: str
    roles: tuple[str, ...]
    allowed_actions: frozenset[str]
    denied_actions: frozenset[str]


#: Actions that exist in the system.
ALL_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "view_case",
        "create_case",
        "add_note",
        "propose_disposition",
        "approve_disposition",
        "reject_disposition",
        "release_to_regulator",
        "view_alert",
        "view_portfolio",
        "view_evidence",
        "screen_vessel",
        "manage_portfolio",
        "manage_membership",
        "manage_tenant",
        "view_tenant",
    }
)


def _persona(
    name: str,
    actor_id: str,
    tenant_id: str,
    roles: tuple[str, ...],
    allowed: frozenset[str],
) -> Persona:
    return Persona(
        name=name,
        actor_id=actor_id,
        tenant_id=tenant_id,
        roles=roles,
        allowed_actions=allowed,
        denied_actions=ALL_ACTIONS - allowed,
    )


#: The six personas from the product specification (T1).
PERSONAS: Final[tuple[Persona, ...]] = (
    _persona(
        name="Admin",
        actor_id="admin-01",
        tenant_id="alpha-bank",
        roles=("ADMIN",),
        allowed=frozenset(
            {
                "view_case",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "manage_portfolio",
                "manage_membership",
                "manage_tenant",
                "view_tenant",
                "screen_vessel",
            }
        ),
    ),
    _persona(
        name="Insurer A analyst",
        actor_id="insurer-a-analyst",
        tenant_id="northsea-mutual",
        roles=("ANALYST",),
        allowed=frozenset(
            {
                "view_case",
                "create_case",
                "add_note",
                "propose_disposition",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "screen_vessel",
                "view_tenant",
            }
        ),
    ),
    _persona(
        name="Bank B junior",
        actor_id="bank-b-junior",
        tenant_id="alpha-bank",
        roles=("ANALYST",),
        allowed=frozenset(
            {
                "view_case",
                "create_case",
                "add_note",
                "propose_disposition",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "screen_vessel",
                "view_tenant",
            }
        ),
    ),
    _persona(
        name="Bank B senior",
        actor_id="bank-b-senior",
        tenant_id="alpha-bank",
        roles=("APPROVER",),
        allowed=frozenset(
            {
                "view_case",
                "create_case",
                "add_note",
                "propose_disposition",
                "approve_disposition",
                "reject_disposition",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "screen_vessel",
                "view_tenant",
            }
        ),
    ),
    _persona(
        name="Port C",
        actor_id="port-c-officer",
        tenant_id="port-authority",
        roles=("ANALYST",),
        allowed=frozenset(
            {
                "view_case",
                "create_case",
                "add_note",
                "propose_disposition",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "screen_vessel",
                "view_tenant",
            }
        ),
    ),
    _persona(
        name="External regulator",
        actor_id="regulator-01",
        tenant_id="supervisor",
        roles=("OBSERVER",),
        allowed=frozenset(
            {
                "view_case",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "view_tenant",
            }
        ),
    ),
)


def persona_by_name(name: str) -> Persona:
    """Find a persona by name. Raises ValueError if not found."""
    for p in PERSONAS:
        if p.name == name:
            return p
    raise ValueError(f"unknown persona: {name!r}")
