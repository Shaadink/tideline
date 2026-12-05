"""SSO, MFA, and OIDC resolver tests (feature S1).

Tests verify:
1. OidcResolver maps OIDC claims to a correct Principal.
2. MFA enforcement rejects tokens without a second factor.
3. Missing subject/tenant/roles raise AuthError.
4. Role mapping ignores unknown roles gracefully.
5. Keycloak realm config is well-formed.
6. Realm enforces TOTP MFA.
7. Realm has all 5 persona roles.
8. Password policy meets minimum strength.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tideline.api.auth import AuthError, OidcResolver
from tideline.workbench.models import Role

REALM_JSON = Path("docker/keycloak/realm-tideline.json")

VALID_CLAIMS: dict[str, Any] = {
    "sub": "user-001",
    "tenant_id": "alpha-bank",
    "roles": ["ANALYST", "APPROVER"],
    "preferred_username": "alice",
    "amr": ["otp"],
    "jti": "tok-abc",
}


@pytest.fixture()
def resolver() -> OidcResolver:
    return OidcResolver(require_mfa=True)


@pytest.fixture()
def no_mfa_resolver() -> OidcResolver:
    return OidcResolver(require_mfa=False)


class TestOidcResolverClaims:
    def test_valid_claims(self, resolver: OidcResolver) -> None:
        p = resolver.resolve_claims(VALID_CLAIMS)
        assert p.actor_id == "user-001"
        assert p.actor.tenant_id == "alpha-bank"
        assert Role.ANALYST in p.actor.roles
        assert Role.APPROVER in p.actor.roles
        assert p.issuer == "oidc"

    def test_display_name(self, resolver: OidcResolver) -> None:
        p = resolver.resolve_claims(VALID_CLAIMS)
        assert p.actor.display_name == "alice"

    def test_token_id(self, resolver: OidcResolver) -> None:
        p = resolver.resolve_claims(VALID_CLAIMS)
        assert p.token_id == "tok-abc"

    def test_missing_sub(self, resolver: OidcResolver) -> None:
        claims = {**VALID_CLAIMS, "sub": ""}
        with pytest.raises(AuthError):
            resolver.resolve_claims(claims)

    def test_missing_tenant(self, resolver: OidcResolver) -> None:
        claims = {**VALID_CLAIMS, "tenant_id": ""}
        with pytest.raises(AuthError):
            resolver.resolve_claims(claims)

    def test_no_roles(self, resolver: OidcResolver) -> None:
        claims = {**VALID_CLAIMS, "roles": []}
        with pytest.raises(AuthError):
            resolver.resolve_claims(claims)

    def test_unknown_roles_ignored(self, resolver: OidcResolver) -> None:
        claims = {**VALID_CLAIMS, "roles": ["ANALYST", "UNKNOWN_ROLE"]}
        p = resolver.resolve_claims(claims)
        assert Role.ANALYST in p.actor.roles
        assert len(p.actor.roles) == 1

    def test_realm_access_fallback(self, resolver: OidcResolver) -> None:
        claims = {
            "sub": "user-002",
            "tenant_id": "northsea",
            "realm_access": {"roles": ["COMPLIANCE"]},
            "amr": ["otp"],
        }
        p = resolver.resolve_claims(claims)
        assert Role.COMPLIANCE in p.actor.roles


class TestMfaEnforcement:
    def test_mfa_required_rejects_no_otp(self, resolver: OidcResolver) -> None:
        claims = {**VALID_CLAIMS, "amr": []}
        with pytest.raises(AuthError, match="MFA"):
            resolver.resolve_claims(claims)

    def test_mfa_required_accepts_otp(self, resolver: OidcResolver) -> None:
        p = resolver.resolve_claims(VALID_CLAIMS)
        assert p.actor_id == "user-001"

    def test_mfa_not_required(self, no_mfa_resolver: OidcResolver) -> None:
        claims = {**VALID_CLAIMS, "amr": []}
        p = no_mfa_resolver.resolve_claims(claims)
        assert p.actor_id == "user-001"

    def test_mfa_acr_accepted(self, resolver: OidcResolver) -> None:
        claims = {
            **VALID_CLAIMS,
            "amr": [],
            "acr": "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract",
        }
        p = resolver.resolve_claims(claims)
        assert p.actor_id == "user-001"


class TestKeycloakRealm:
    def test_realm_exists(self) -> None:
        assert REALM_JSON.is_file()

    def test_realm_valid_json(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        assert data["realm"] == "tideline"
        assert data["enabled"] is True

    def test_realm_has_all_roles(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        role_names = {r["name"] for r in data["roles"]["realm"]}
        for expected in ("ANALYST", "APPROVER", "COMPLIANCE", "OBSERVER", "ADMIN"):
            assert expected in role_names

    def test_totp_enforced(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        assert data["otpPolicyType"] == "totp"
        assert "CONFIGURE_TOTP" in data.get("defaultRequiredActions", [])

    def test_brute_force_protection(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        assert data["bruteForceProtected"] is True
        assert data["failureFactor"] <= 5

    def test_password_policy(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        policy = data.get("passwordPolicy", "")
        assert "length(12)" in policy
        assert "upperCase" in policy
        assert "digits" in policy

    def test_access_token_lifetime(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        assert data["accessTokenLifespan"] <= 300

    def test_ssl_required(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        assert data["sslRequired"] == "external"

    def test_clients_exist(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        client_ids = {c["clientId"] for c in data["clients"]}
        assert "tideline-api" in client_ids
        assert "tideline-web" in client_ids

    def test_api_client_not_public(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        api = next(c for c in data["clients"] if c["clientId"] == "tideline-api")
        assert api["publicClient"] is False

    def test_web_client_is_public(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        web = next(c for c in data["clients"] if c["clientId"] == "tideline-web")
        assert web["publicClient"] is True

    def test_tenant_id_mapper(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        api = next(c for c in data["clients"] if c["clientId"] == "tideline-api")
        mapper_names = {m["name"] for m in api.get("protocolMappers", [])}
        assert "tenant-id" in mapper_names

    def test_roles_mapper(self) -> None:
        data = json.loads(REALM_JSON.read_text())
        api = next(c for c in data["clients"] if c["clientId"] == "tideline-api")
        mapper_names = {m["name"] for m in api.get("protocolMappers", [])}
        assert "realm-roles" in mapper_names
