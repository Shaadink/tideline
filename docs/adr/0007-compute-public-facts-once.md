# ADR 0007 — Compute public facts once; tenants bound only by governance

- **Status:** accepted
- **Date:** 2026-12-02
- **Deciders:** lead engineer (solo)
- **Supersedes:** —

## Context

AIS positions, sanctions designations and detection results are public facts derived from public
data. Computing them per tenant wastes resources and creates divergence: two tenants screening the
same vessel at the same moment could get different answers if their pipelines ran at different
times.

## Decision

Public facts are computed once and stored in a shared Gold layer. Tenant isolation is enforced
by governance — Postgres RLS locally, Unity Catalog row filters and column masks on Databricks —
not by separate computation.

A tenant sees only the vessels in their portfolio (the join that RLS enforces). The alert itself
carries no `tenant_id`; visibility is derived from portfolio membership at query time.

## Consequences

- One pipeline, one Gold table, one version of the truth.
- Adding a tenant is a data change (portfolio insert), not an infrastructure change.
- A bug in the governance layer exposes data across tenants — the cross-tenant leakage chaos
  scenario (s06) exists to catch this.
- Regulator shares materialise a subset with pseudonymisation; they do not re-compute.

## Revisit trigger

Revisit if (a) a customer requires computation isolation (not just data isolation), or
(b) the governance layer's query-time overhead exceeds 10% of response latency at p99.
