"""Who is calling, and how the workbench finds out (feature M7).

Every operation in the workbench names an actor, so the API's first job on every request is to
turn a credential into an :class:`~tideline.workbench.models.Actor` with real roles - or to
refuse. There is no anonymous path and no default actor, because an audit trail whose entries
say "system" proves nothing about who decided.

Keycloak (OIDC, MFA, role mapping) arrives with M11 and is the deployment's resolver. Until then
a static token resolver runs, and it is built so it cannot quietly become the production
mechanism:

* it reads tokens from configuration, never from code;
* it **refuses to start in a production-like environment** unless the deployment has explicitly
  said so, with an environment variable whose name says what it is turning on;
* every actor it issues is labelled with the resolver that issued it, and that label is in the
  audit trail.

The comparison of a presented token against a configured one is constant-time. The window where
it matters is small and the cost of closing it is one import.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from hmac import compare_digest
from typing import Any, Final, Protocol

from tideline.common.config import Settings, get_settings
from tideline.common.errors import ConfigError, TidelineError
from tideline.workbench.models import Actor, Role

#: The environment variable that must be set, explicitly, before static tokens are accepted in a
#: production-like environment. Named so nobody sets it by accident.
ALLOW_STATIC_TOKENS: Final[str] = "TIDELINE_ALLOW_STATIC_API_TOKENS"

#: The variable holding the token table, as JSON:
#: ``{"<token>": {"actor_id": ..., "display_name": ..., "roles": [...], "tenant_id": ...}}``
STATIC_TOKENS_VAR: Final[str] = "TIDELINE_API_TOKENS"

#: The scheme the Authorization header must use.
BEARER: Final[str] = "Bearer"


class AuthError(TidelineError):
    """A caller could not be identified, or presented something that is not a credential."""

    code = "unauthenticated"


@dataclass(frozen=True, slots=True)
class Principal:
    """The caller: an actor, and where the identification came from."""

    actor: Actor
    issuer: str
    token_id: str = ""

    @property
    def actor_id(self) -> str:
        """The caller's id."""
        return self.actor.actor_id

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which goes into logs and into the audit detail."""
        return {**self.actor.to_row(), "issuer": self.issuer, "token_id": self.token_id}


class ActorResolver(Protocol):
    """Turns a credential into a principal, or raises."""

    @property
    def issuer(self) -> str:
        """A short name for this resolver, recorded with every principal."""
        ...

    def resolve(self, credential: str) -> Principal:
        """Return the principal for *credential*.

        Raises:
            AuthError: if the credential is not one this resolver recognises.
        """
        ...


def _actor_from_entry(token_id: str, entry: Mapping[str, Any]) -> Actor:
    """Build an actor from one configured token entry.

    Raises:
        ConfigError: if the entry has no actor id, no tenant or an unknown role. A token table
            with a typo in a role name must fail at startup, not hand out an actor whose
            permissions silently differ from what the deployment intended.
    """
    actor_id = str(entry.get("actor_id", "")).strip()
    tenant_id = str(entry.get("tenant_id", "")).strip()
    if not actor_id:
        raise ConfigError("a configured API token has no actor_id", token_id=token_id)
    if not tenant_id:
        raise ConfigError("a configured API token has no tenant_id", actor_id=actor_id)
    names = entry.get("roles", ())
    try:
        roles = frozenset(Role(str(name).upper()) for name in names)
    except ValueError as exc:
        raise ConfigError(
            "a configured API token names a role that does not exist",
            actor_id=actor_id,
            roles=list(names),
            detail=str(exc),
        ) from exc
    if not roles:
        raise ConfigError("a configured API token grants no roles", actor_id=actor_id)
    return Actor(
        actor_id=actor_id,
        display_name=str(entry.get("display_name", actor_id)),
        roles=roles,
        tenant_id=tenant_id,
    )


class StaticTokenResolver:
    """Resolves bearer tokens from a configured table. Development and tests only."""

    __slots__ = ("_actors", "_issuer")

    def __init__(self, tokens: Mapping[str, Mapping[str, Any]], *, issuer: str = "static") -> None:
        """Build a resolver over a token table.

        Raises:
            ConfigError: if the table is empty or any entry is unusable.
        """
        if not tokens:
            raise ConfigError("the static token resolver was given no tokens")
        self._issuer = issuer
        self._actors = {
            token: _actor_from_entry(token[:8], entry) for token, entry in tokens.items()
        }

    @property
    def issuer(self) -> str:
        """The name recorded with every principal this resolver issues."""
        return self._issuer

    @property
    def actors(self) -> tuple[Actor, ...]:
        """Every actor this resolver can issue. Used by the roster health check."""
        return tuple(self._actors.values())

    def resolve(self, credential: str) -> Principal:
        """Return the principal for a bearer token.

        The comparison is constant-time, and a miss says nothing about which token was close.

        Raises:
            AuthError: if the token is not configured.
        """
        for token, actor in self._actors.items():
            if compare_digest(token, credential):
                return Principal(actor=actor, issuer=self._issuer, token_id=token[:8])
        raise AuthError("the credential presented is not recognised")


def static_resolver_from_env(
    settings: Settings | None = None, *, environ: Mapping[str, str] | None = None
) -> StaticTokenResolver:
    """Build the static resolver from the environment.

    Raises:
        ConfigError: if the token table is missing or malformed, or if the environment is
            production-like and has not explicitly opted in to static tokens.
    """
    active = get_settings() if settings is None else settings
    env = os.environ if environ is None else environ
    raw = env.get(STATIC_TOKENS_VAR, "").strip()
    if not raw:
        raise ConfigError(
            "no API tokens are configured",
            variable=STATIC_TOKENS_VAR,
            hint="set a JSON token table, or configure OIDC",
        )
    if active.is_production_like and env.get(ALLOW_STATIC_TOKENS, "").lower() not in (
        "1",
        "true",
        "yes",
    ):
        raise ConfigError(
            "static API tokens are refused in a production-like environment",
            env=active.env,
            hint=f"configure OIDC, or set {ALLOW_STATIC_TOKENS} deliberately",
        )
    try:
        table = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            "the API token table is not valid JSON", variable=STATIC_TOKENS_VAR, detail=str(exc)
        ) from exc
    if not isinstance(table, dict):
        raise ConfigError("the API token table must be a JSON object", variable=STATIC_TOKENS_VAR)
    return StaticTokenResolver(table)


def credential_from_header(value: str | None) -> str:
    """Return the bearer token in an Authorization header.

    Raises:
        AuthError: if the header is absent, not a bearer scheme, or empty. Each is a separate
            message, because a caller debugging a 401 deserves to know which of the three it is,
            and none of the three leaks anything about a valid token.
    """
    if not value:
        raise AuthError("this endpoint needs an Authorization header")
    parts = value.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != BEARER.lower():
        raise AuthError(f"the Authorization header must use the {BEARER} scheme")
    credential = parts[1].strip()
    if not credential:
        raise AuthError("the Authorization header carries no credential")
    return credential


def require_roles(principal: Principal, *roles: Role, action: str) -> None:
    """Check the caller holds one of *roles*.

    A thin wrapper over the actor's own guard, so a router never reimplements a permission rule:
    the rule lives with the domain, and the API only names the action.

    Raises:
        PermissionDenied: if none of the roles is held.
    """
    principal.actor.require(*roles, action=action)
