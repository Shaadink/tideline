# Security policy

## Reporting a vulnerability

Report privately. Open a **GitHub security advisory** on this repository
(`Security` → `Report a vulnerability`) rather than a public issue. Include:

- what you did, what happened, and what you expected;
- the affected component (`api`, `streaming`, `tenancy`, `web/workbench`, …) and commit;
- any proof-of-concept request or payload.

Expected response: acknowledgement within **3 working days**, a triage decision within
**10 working days**. This is a solo-maintained project, so please allow for that before any public
disclosure; 90 days is the default coordinated-disclosure window.

Please do **not** test against any deployed cloud environment. Reproduce locally with
`make up-app`; the local stack ships with throwaway development credentials for exactly this
purpose.

## Scope

In scope: authentication and session handling, tenant isolation (Postgres RLS, OPA, Unity
Catalog), the screening API, webhook signing, evidence-pack signing and verification, per-tenant
encryption and crypto-shred, the two front ends, CI supply chain.

Out of scope: the development credentials committed in `.env.example` and
`docker/**` (they are intentionally public and worthless), rate limits on a local stack, denial of
service against your own machine, and findings that require a modified client to attack itself.

## Security properties this project tries to hold

| Property | Mechanism | Proven by |
|---|---|---|
| A tenant can never read another tenant's rows | Postgres row-level security driven by `tenancy.tenant_membership`, plus an OPA decision on every request; the application role is `NOBYPASSRLS` | `tests/security/test_rls.py`, `tests/security/test_personas.py`, chaos scenario 6 |
| Public facts are computed once and never duplicated per tenant | Single Gold tables; governance binds visibility, not storage | architecture rule 7; `tests/security/test_abac.py` |
| An attacker cannot forge an evidence pack | Ed25519 detached signature over a SHA-256 manifest of every file in the pack; the public key ships with the verifier | `tests/unit/test_evidence_sign.py` |
| A webhook receiver can detect tampering and replay | HMAC-SHA256 over `timestamp.body` with a per-subscription secret, a timestamp tolerance, and an idempotency key | `tests/unit/test_webhooks.py` |
| Deleting a tenant's key makes their data unreadable | Envelope encryption with a per-tenant data key wrapped by the master key; exit deletes the wrapped key | `tests/security/test_crypto_shred.py`, chaos scenario 10 |
| Audit records cannot be altered | Append-only schema with no `UPDATE`/`DELETE` grant, hash-chained rows | `tests/security/test_audit_log.py` |
| No secret reaches git | gitleaks in pre-commit and as a blocking CI job; SOPS/age for anything that must be committed | `tests/security/test_no_secrets.py` |
| Dependencies are known and scanned | Syft SBOM, Trivy and Grype scans, cosign-signed images, Dependabot | `tests/security/test_supply_chain_config.py` |

Threat model: [`docs/threat-model/`](docs/threat-model/) (STRIDE, with every mitigation mapped to a
test). Application security baseline: OWASP **ASVS L2**, self-assessed — see
[`LIMITATIONS.md`](LIMITATIONS.md) item 3.

## Development credentials

Everything in `.env.example`, `docker/`, and the Keycloak development realm is a **throwaway local
credential**. Never promote one. Real environments take secrets from Azure Key Vault via managed
identity, or from OpenBao locally; CI deploys with GitHub OIDC federation and holds no long-lived
cloud secret.
