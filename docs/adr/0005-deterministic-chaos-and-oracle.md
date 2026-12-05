# ADR 0005 — Deterministic chaos engine and independent DuckDB oracle

- **Status:** accepted
- **Date:** 2026-12-02
- **Deciders:** lead engineer (solo)
- **Supersedes:** —

## Context

A sanctions product that claims correctness must prove it, not assert it. Unit tests prove
individual functions; they do not prove the pipeline as a whole handles faults, late data,
duplicates and identity collisions without losing, duplicating or misattributing an event.

## Decision

A seeded chaos engine generates deterministic tracks with scripted faults (duplicates, reordering,
lateness, drops, corruption, identity collisions, outages). A truth ledger records every fact the
simulated world contained and every delivery the pipeline was given.

An independent DuckDB oracle reads **only** the truth ledger, never pipeline output, and
recomputes what the pipeline should have produced. Three pillars are checked:

1. **0 unaccounted events** — every delivery has exactly one disposition.
2. **0 duplicate business effects** — the sink's merge key prevents it.
3. **Oracle parity** — pipeline output matches the independent computation.

Proof receipts are hash-chained and carry `[LOCAL]` or `SYNTHETIC` labels.

## Consequences

- Every chaos scenario is reproducible from its seed.
- The oracle is a second, independent implementation — bugs that affect both are possible but
  require the same misunderstanding in SQL and Python.
- Scenario execution adds ~2–6 seconds per scenario locally.

## Revisit trigger

Revisit if (a) a production incident is not reproducible by a chaos scenario, or (b) oracle
execution time exceeds 30 seconds on the full scenario set.
