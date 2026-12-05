"""OPA (Open Policy Agent) client for authorization checks (feature M11).

The API calls OPA on every request that needs tenant-scoped authorization. If OPA is unreachable
or returns an error, the API **denies** — it never fails open.

The policy is ``tideline.authz`` (``docker/opa/policies/authz.rego``). The input is the caller's
actor id, tenant, roles and the action they want to perform. The output is ``allow: true|false``
and optional ``reasons``.
"""

from __future__ import annotations

import logging
from typing import Any, Final

import httpx

from tideline.common.errors import TidelineError

logger = logging.getLogger(__name__)

#: The OPA query path for the TIDELINE authz policy.
POLICY_PATH: Final[str] = "/v1/data/tideline/authz"


class OpaError(TidelineError):
    """OPA is unreachable or returned an unexpected response."""

    code = "opa_error"


class OpaDecision:
    """The result of an OPA authorization check."""

    __slots__ = ("allowed", "reasons")

    def __init__(self, allowed: bool, reasons: tuple[str, ...] = ()) -> None:
        self.allowed = allowed
        self.reasons = reasons

    def __bool__(self) -> bool:
        return self.allowed

    def __repr__(self) -> str:
        return f"OpaDecision(allowed={self.allowed}, reasons={self.reasons})"


class OpaClient:
    """Synchronous OPA client."""

    __slots__ = ("_base_url", "_timeout")

    def __init__(self, base_url: str, *, timeout: float = 2.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        """The OPA server's base URL."""
        return self._base_url

    def check(
        self,
        *,
        actor_id: str,
        tenant_id: str,
        roles: tuple[str, ...],
        action: str,
        resource: str = "",
    ) -> OpaDecision:
        """Ask OPA whether this action is allowed.

        Returns OpaDecision(allowed=False) on any error — OPA failures are denials, not passes.
        """
        payload: dict[str, Any] = {
            "input": {
                "actor_id": actor_id,
                "tenant_id": tenant_id,
                "roles": list(roles),
                "action": action,
                "resource": resource,
            }
        }
        try:
            resp = httpx.post(
                f"{self._base_url}{POLICY_PATH}",
                json=payload,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            result = resp.json().get("result", {})
            allowed = bool(result.get("allow", False))
            reasons = tuple(result.get("reasons", ()))
            return OpaDecision(allowed=allowed, reasons=reasons)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("OPA check failed, denying: %s", exc)
            return OpaDecision(allowed=False, reasons=("opa_unreachable",))

    def healthy(self) -> bool:
        """Return True if OPA is reachable."""
        try:
            resp = httpx.get(f"{self._base_url}/health", timeout=self._timeout)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False


class StubOpaClient(OpaClient):
    """An OPA client that evaluates the policy in-process for tests without Docker.

    Uses the same role-action matrix as the rego policy, so the two can be tested against
    the same persona matrix.
    """

    ROLE_ACTIONS: Final[dict[str, frozenset[str]]] = {
        "ANALYST": frozenset(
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
        "APPROVER": frozenset(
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
        "COMPLIANCE": frozenset(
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
                "view_tenant",
            }
        ),
        "OBSERVER": frozenset(
            {
                "view_case",
                "view_alert",
                "view_portfolio",
                "view_evidence",
                "view_tenant",
            }
        ),
        "ADMIN": frozenset(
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
    }

    def __init__(self) -> None:
        super().__init__("http://stub:8181")

    def check(
        self,
        *,
        actor_id: str,
        tenant_id: str,
        roles: tuple[str, ...],
        action: str,
        resource: str = "",
    ) -> OpaDecision:
        """Evaluate the role-action matrix in-process."""
        for role in roles:
            actions = self.ROLE_ACTIONS.get(role, frozenset())
            if action in actions:
                return OpaDecision(allowed=True)
        reasons = ("no roles granted",) if not roles else (f"none of {list(roles)} may {action}",)
        return OpaDecision(allowed=False, reasons=reasons)

    def healthy(self) -> bool:
        """Stub is always healthy."""
        return True
