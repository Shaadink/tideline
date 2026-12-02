# ADR 0002 — Spark stateful API: `transformWithStateInPandas` on RocksDB

- **Status:** accepted
- **Date:** 2026-12-02 (confirmed against the installed runtime on the first day)
- **Deciders:** lead engineer (solo)

## Context

The per-vessel core needs: arbitrary mutable state per key, **event-time** timers (silence
detection), timer deletion when a vessel reappears, and a bounded state footprint across hundreds
of thousands of keys. The master prompt requires confirming which Python stateful API the installed
Spark version actually exposes before building on it, with `applyInPandasWithState` as the
fallback.

## Investigation (actually run, not assumed)

Installed: `pyspark 4.0.0`, `delta-spark 4.0.0`. Introspection of the installed wheel:

```
stateful APIs on GroupedData: ['applyInPandasWithState', 'transformWithStateInPandas']

transformWithStateInPandas(
    statefulProcessor: pyspark.sql.streaming.stateful_processor.StatefulProcessor,
    outputStructType: StructType | str,
    outputMode: str,
    timeMode: str,
    initialState: GroupedData | None = None,
    eventTimeColumnName: str = '',
) -> DataFrame

StatefulProcessor methods:        close, handleExpiredTimer, handleInitialState,
                                  handleInputRows, init
StatefulProcessorHandle methods:  deleteIfExists, deleteTimer, getListState, getMapState,
                                  getValueState, listTimers, registerTimer
```

Both APIs are present. `transformWithStateInPandas` offers everything the design needs:

- `timeMode="eventTime"` plus `eventTimeColumnName` — event-time timers, not processing time;
- `registerTimer` / `deleteTimer` / `listTimers` — a silence timer per vessel that can be cancelled
  the moment the vessel pings again;
- `getValueState` / `getMapState` / `getListState` — typed state handles, so the dedup ring is a
  map and the kinematics window is a list, rather than one serialised blob;
- `handleExpiredTimer` — the dark-gap firing path, separate from the input path;
- `initialState` — state can be seeded from a Delta table, which is how a restart or a regional
  failover (chaos scenarios 3 and 7) resumes without replaying from the beginning.

`applyInPandasWithState` has a single opaque state row and only `GroupStateTimeout`, which cannot
express "cancel this vessel's timer and register a new one at a new deadline" cleanly.

## Decision

Use **`transformWithStateInPandas`** with `timeMode="eventTime"`, backed by the RocksDB state store
with changelog checkpointing:

```
spark.sql.streaming.stateStore.providerClass
    org.apache.spark.sql.execution.streaming.state.RocksDBStateStoreProvider
spark.sql.streaming.stateStore.rocksdb.changelogCheckpointing.enabled  true
spark.sql.streaming.stateStore.rocksdb.compactOnCommit                 true
spark.sql.streaming.stateStore.rocksdb.trackTotalNumberOfRows          true
```

`applyInPandasWithState` is retained only as a documented fallback for a runtime where
`transformWithStateInPandas` is unavailable; no code depends on it.

**The decision logic does not live inside the `StatefulProcessor`.** The processor is a thin shell
that moves bytes between Spark's state handles and a pure-Python `VesselProcessor` (see ADR 0003).
That is what makes the same logic testable without a JVM and runnable inside a chaos harness.

## Consequences

**Good**

- Event-time timers are a first-class primitive, so dark-gap detection needs no self-join or
  windowing trick.
- Typed state handles keep the state footprint measurable per concern (dedup ring vs kinematics vs
  identity), which feature R1 (state bytes per vessel) needs.
- Changelog checkpointing is what makes a 30 s trigger interval plausible on a single laptop core;
  actual commit latency is measured in feature R1 and reported with a `[LOCAL]` label.

**Bad / accepted cost**

- `transformWithStateInPandas` is Spark 4.x only: the local Spark image and the Databricks runtime
  must both be 4.x / DBR 16+. Pinned in `docker/spark/Dockerfile` and in the asset bundle.
- Arrow batching adds serialisation cost per micro-batch; mitigated with
  `spark.sql.execution.arrow.maxRecordsPerBatch = 5000`.
- RocksDB state is a local disk dependency: the container needs a writable `SPARK_LOCAL_DIRS`
  (mounted as the `spark-work` volume).

## Revisit trigger

Revisit if (a) Databricks deprecates the Python stateful API or renames it again, (b) measured
state size per vessel exceeds roughly 4 KiB, which would make 400k vessels infeasible on the
planned cluster and force a state-schema redesign, or (c) RocksDB commit latency pushes the
end-to-end p95 past the alerting SLO.
