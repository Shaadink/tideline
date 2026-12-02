# ADR 0001 — Event time is truth; a HOT lane and a DEFERRED lane

- **Status:** accepted
- **Date:** 2026-12-02
- **Deciders:** lead engineer (solo)
- **Supersedes:** —

## Context

AIS deliveries arrive out of order and late. Terrestrial receivers buffer, aggregators replay,
and historical backfills land hours or days after the fact. A sanctions-screening product must be
able to say, under audit, exactly which facts it had considered when it produced an answer — so
the ordering of *processing* must never change the ordering of *truth*.

Two naive options were rejected:

1. **Processing time.** Simple, but a replay produces different alerts from the original run, which
   destroys reproducibility and makes the three-pillar proof meaningless.
2. **Unbounded waiting for completeness.** Correct but useless: an alert that arrives six hours
   late has no operational value to a port or a bank.

## Decision

**Event time is the only truth.** Watermark `W = max(event_ts) - L` with lateness `L = 15 min`.

Each delivery is routed to exactly one lane at ingest:

| Condition | Lane |
|---|---|
| `received_ts - event_ts <= L - 2 x trigger` (14 min with a 30 s trigger) | **HOT** |
| otherwise | **DEFERRED** |

- The HOT lane drives timers and raises alerts in near real time.
- The DEFERRED lane is processed on a slower cadence and **never rewinds the watermark**. Its
  effect on Gold is a *versioned MERGE* that corrects previously published rows, producing a new
  `alert_version` rather than mutating history.
- The `2 x trigger` safety margin exists because a record that arrives at exactly `L` can still be
  dropped by the engine between two micro-batches; two trigger intervals of headroom make HOT-lane
  admission safe without widening `L`.

Late data therefore has three honest outcomes, never silence: it corrects Gold, it is recorded as
`DEFERRED` in the disposition ledger, or it falls outside the retention horizon and is quarantined
with cause `range`.

## Consequences

**Good**

- Replays are byte-identical, which is what makes pillar 2 (0 duplicate business effects) and
  pillar 3 (oracle parity) provable rather than asserted.
- A six-hour blackout (chaos scenario 2) is absorbed by the DEFERRED lane; no alert is lost and
  none is duplicated.
- The watermark is monotone, so state eviction and timer firing are deterministic.

**Bad / accepted cost**

- Two code paths to maintain and two sets of tests.
- Corrections mean Gold readers must be version-aware; the API always returns the newest version of
  an alert and exposes older ones explicitly.
- A deliberately short `L` means genuinely late terrestrial data is common; the DEFERRED lane is
  not an exception path, it is a normal one, and is sized accordingly.

## Revisit trigger

Revisit if (a) measured p99 of `received_ts - event_ts` on live feeds exceeds 15 min for more than
one day, (b) a source is added whose delivery delay is structurally longer than `L` (satellite
AIS would be), or (c) the DEFERRED lane exceeds 20% of accepted volume for a week, which would mean
`L` is mis-set.
