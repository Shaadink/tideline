# ADR 0003 — A pure-Python decision core; Spark only at the edges

- **Status:** accepted
- **Date:** 2026-12-02
- **Deciders:** lead engineer (solo)
- **Related:** ADR 0002 (stateful API), ADR 0006 (oracle independence)

## Context

Two facts shaped this decision.

1. **The proof has to be cheap to run.** The three-pillar proof and eleven chaos scenarios must run
   on every pull request, three consecutive times green, inside a free CI runner. Spinning up Spark
   per scenario does not fit that budget — and a proof that is too expensive to run is not a proof,
   it is a ritual.
2. **The development machine has no JDK.** `java` is absent from this Windows box, and the Azure
   budget forbids spending time or money on a JVM dev loop. Installing one would have been
   possible, but it would still not solve point 1.

## Decision

All business logic is **pure Python functions over plain models**, with Spark, Kafka, HTTP, S3 and
SQL confined to adapters at the edges.

Concretely, these are pure and JVM-free:

| Concern | Module |
|---|---|
| canonical envelope, `event_id`, `payload_hash` | `common/hashing.py`, `ingest/envelope.py` |
| validation and disposition assignment | `ingest/validate.py`, `ingest/dispositions.py` |
| lane routing and watermark policy | `streaming/lanes.py` |
| per-vessel state machine: dedup ring, rate cap, probation, kinematics, silence timers | `streaming/vessel_processor.py` |
| every detector | `detect/*.py` |
| bitemporal interval algebra and restatement | `ledger/bitemporal.py` |
| conservation equations and the multiset digest | `oracle/pillars.py` |

And these are the only places a runtime is touched:

| Edge | Module |
|---|---|
| Spark `StatefulProcessor` shell | `streaming/jobs/stateful_job.py` |
| Delta readers/writers | `streaming/bronze.py`, `streaming/sinks.py` |
| Kafka producer/consumer | `ingest/producer.py` |
| DuckDB oracle | `oracle/batch_oracle.py` |
| Postgres / HTTP | `api/`, `tenancy/` |

The same `VesselProcessor` instance is driven by two drivers:

- **`streaming/runtime.py`** — an in-process driver used by unit tests, chaos scenarios and the
  demo seeder. It feeds records in event-time order, fires timers from an injected clock, and
  returns dispositions and alerts.
- **`streaming/jobs/stateful_job.py`** — a Spark `StatefulProcessor` whose `handleInputRows` and
  `handleExpiredTimer` deserialise state from Spark handles, call the *same* processor, and write
  state back.

One implementation, two drivers. There is no second copy of the rules to drift.

## Why this does not make the oracle circular

The oracle (pillar 3) is **not** the in-process driver. It is independent SQL over the *truth
ledger* — the file the chaos generator writes **before** it produces any message — and it never
reads pipeline output (architecture rule 6). The in-process driver is the thing being checked; the
oracle is the check. See ADR 0006.

## Consequences

**Good**

- The whole correctness suite runs in seconds with no containers, so it genuinely runs on every
  commit.
- Chaos scenarios are deterministic, because the only sources of time and randomness are injected.
- Detectors are unit-testable at the level of a single record pair, which makes a >= 70% mutation
  score on `detect/` achievable rather than aspirational.
- Porting the core to Databricks is a driver change, not a rewrite.

**Bad / accepted cost**

- Spark-specific behaviour (state eviction under memory pressure, RocksDB commit semantics,
  shuffle correctness) is **not** covered by the pure suite. It needs separate tests marked
  `spark`, which run in the container and in Databricks — and those must be run, not assumed.
- The pure driver could diverge from the Spark shell if someone adds logic to the shell. Guarded by
  a test that asserts the shell contains no decision branches beyond state (de)serialisation, and
  by code review discipline in `CONTRIBUTING.md`.
- Some duplication of state (de)serialisation code between the two drivers.

## Revisit trigger

Revisit if (a) a detector genuinely needs a distributed primitive (a global sort or a cross-key
join) that cannot be expressed per key, (b) the Spark shell starts accumulating branches, or
(c) a `spark`-marked test finds behaviour the pure driver cannot reproduce — in which case the pure
driver's model of Spark is wrong and must be fixed, not worked around.
