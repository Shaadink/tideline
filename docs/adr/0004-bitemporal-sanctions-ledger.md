# ADR 0004 — Bitemporal sanctions ledger with valid time x system time

- **Status:** accepted
- **Date:** 2026-12-02
- **Deciders:** lead engineer (solo)
- **Supersedes:** —

## Context

Sanctions lists change daily. A bank needs to answer "what did we know at system time S about
valid time T" — not just "is this vessel designated now". A single-time-axis store cannot answer
lookback questions, and an overwritten row destroys the evidence that a decision was correct when
it was made.

## Decision

Every sanctions assertion carries two half-open time intervals: `[valid_from, valid_to)` in the
real world and `[system_from, system_to)` in TIDELINE's knowledge. Corrections close the old
belief at system time S and open a new one at S, so the answer given yesterday is still
retrievable today.

Continuity is a proof: beliefs tile system time with no gap and no overlap per identity, exactly
one is open, validity never runs backwards, and every restatement names a row the ledger holds.

## Consequences

- Lookback queries are first-class: "was this hull designated when the event happened, as we knew
  it then" is query (d), and the difference between two runs is every payment a bank cleared under
  knowledge it no longer has.
- Storage is higher: every change is an insert, never an update.
- Readers must filter on both axes, which is unfamiliar and error-prone; the query library
  encapsulates this.

## Revisit trigger

Revisit if (a) query latency on the live ledger exceeds 500 ms at p99, or (b) a regulator
requires point-in-time answers at a granularity finer than the publication cadence.
