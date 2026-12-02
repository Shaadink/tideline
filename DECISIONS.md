# DECISIONS — autonomous choices and assumptions

Every decision taken without asking the owner. Newest last. Format:
`D-nnn (date) — decision — why — revisit trigger`.

## Day 1 — 2 Dec 2026

**D-001 — Repo root is `tideline_build/tideline/`.** The master prompt's layout starts at
`tideline/`, so the repo is a sub-directory of the build folder and the blueprint PDF stays
outside the repo. Revisit: never.

**D-002 — Single `uv` workspace with optional extras instead of several packages.** 16 GB RAM and
a 12-day deadline: one `pyproject.toml` with extras (`api`, `spark`, `ml`, `geo`, `otel`, `kafka`,
`dev`) keeps installs small and avoids cross-package version drift. `make install` syncs all
extras; CI jobs sync only what they need. Revisit if import cycles appear between `api` and
`streaming`.

**D-003 — No JDK on the dev box; Spark runs only in the `spark` Docker profile.** `java` is absent
on this Windows machine and installing a JDK is not required: all business logic
(lanes, dedup, rate cap, probation, kinematics, detectors, bitemporal ledger, oracle) is written as
**pure Python functions** operating on plain dataclasses/Pydantic models, with Spark used only as a
transport/runtime shell at the edges. Consequence: the whole correctness suite runs without Spark;
Spark-dependent tests carry the `spark` mark and run inside the container. This is ADR 0003.
Revisit: if a detector needs a Spark-only primitive.

**D-004 — Pure-python reference runtime (`streaming/runtime.py`) is the executable spec.** The same
per-vessel processor code runs (a) in-process for tests and chaos scenarios, and (b) inside Spark
`transformWithStateInPandas` in the cloud. One implementation, two drivers — this is what makes
oracle parity meaningful rather than circular: the oracle is written independently in SQL over the
truth ledger. Revisit: never (architecture rule 6 depends on it).

**D-005 — `event_id` is the first 32 hex chars of the sha256 defined in rule 4, with fixed-point
integer encoding.** Floats are quantised as `round(lat*1e5)`, `round(lon*1e5)`, `round(sog*10)`,
`round(cog*10)` with Python's round-half-to-even replaced by explicit half-up rounding so the hash
is stable across languages (DuckDB oracle, Spark, Python). Missing `sog`/`cog` encode as the
literal token `NA`. Revisit if a source supplies higher precision.

**D-006 — Canonical payload hashing uses JSON with sorted keys, no whitespace, UTF-8, and
`None`-valued keys removed.** Needed so that the same semantic payload from two receivers produces
the same `payload_hash` and does not raise a false `ID_COLLISION`. Revisit never.

**D-007 — Timezone discipline: every timestamp is timezone-aware UTC, stored as epoch
milliseconds in the lake.** Naive datetimes are rejected at the boundary by a Pydantic validator.
Revisit never.

**D-008 — Contract compatibility gate implemented in `contracts/check_compat.py` against a frozen
baseline in `contracts/baseline/`.** Rules: adding an optional field is compatible; removing a
field, narrowing a type, tightening an enum or making a field required is breaking and requires a
new major version file (`*.v2.yaml`). Chosen over a Confluent Schema Registry because Redpanda's
registry is not needed for a file-based contract and the gate must run in CI without services.
Revisit: when a second producer team exists.

**D-009 — Quarantine is split by cause and purged after 30 days.** Layout
`quarantine/<cause>/dt=<date>/...` with causes `schema`, `range`, `identity`, `policy`, `parse`.
A `purge` command deletes partitions older than 30 days and writes a purge receipt. Revisit if a
regulator requires longer retention (then raise to 90 days and record it).

**D-010 — Licences are a closed enum with explicit redistribution flags in
`src/tideline/common/licences.py`.** Each source maps to one licence id; every row carries
`source`, `source_fidelity` and `licence`; the export filter drops rows whose licence forbids
redistribution for the requested export class. Revisit when a new source is added.

**D-011 — `source_fidelity` is a three-value enum: `TERRESTRIAL_LIVE`, `TERRESTRIAL_HISTORICAL`,
`SYNTHETIC`.** Satellite AIS would be `SATELLITE_LICENSED` and is deliberately absent (one of the
five paid substitutes). Revisit on licensing.

**D-012 — Local secret handling: `.env` from `.env.example`, SOPS/age for anything committed,
gitleaks blocking in CI and pre-commit.** No OpenBao container on Day 1 (RAM); it joins the `app`
profile on Day 2 as the local Key Vault stand-in. Revisit Day 2.

**D-013 — Compose profiles are strictly additive and `core` fits in ~6 GB.** `core` = Redpanda,
MinIO, Postgres, Spark. `app` adds API, Keycloak, OPA, Valkey, Traefik, web. `obs` adds OTel
Collector, Prometheus, Grafana, Loki, Tempo. `ml` adds MLflow and Ollama. Never run all four on
16 GB. Revisit never.

**D-014 — Redpanda replaces Kafka locally and exposes the Kafka API on `localhost:19092`.** The
same client code targets Azure Event Hubs' Kafka endpoint in the cloud via
`TIDELINE_KAFKA_SECURITY_PROTOCOL=SASL_SSL`. Revisit never.

**D-015 — Honesty labels are machine-checked.** `scripts/check_honesty_labels.py` fails
pre-commit/CI if a document contains a number presented as measured in a section marked
unmeasured, if synthetic data is described without the word `SYNTHETIC`, or if a `[TARGET]` label
is missing where required. Cheap insurance against accidental over-claiming in demo material.
Revisit never.

**D-016 — The virtualenv is created with the stdlib `venv` module; uv installs into it.** This
Windows box enforces an Application Control policy that blocks uv's own venv launcher
(`os error 4551` when querying `.venv/Scripts/python.exe`), while a `python -m venv` interpreter
runs normally. So `make install` does `python -m venv .venv` and then
`uv pip install --python .venv/Scripts/python -e ".[dev,api,otel,kafka,ml,spark]"`, and every
target invokes `.venv/Scripts/python -m <tool>` instead of `uv run`. uv is still the resolver and
installer, so lock behaviour and CI (which uses `uv sync` on Linux) are unaffected. Revisit if the
policy changes.

**D-017 — Confirmed `transformWithStateInPandas` exists in the installed Spark (4.0.0) within the
first hour, as required.** Full signature and handle methods recorded in ADR 0002; the
`applyInPandasWithState` fallback is documented but unused. Revisit on a Spark major upgrade.

**D-018 — mypy is pinned to `>=1.13,<2`.** mypy 2.x depends on `librt`, whose compiled
`librt.base64` extension is blocked by this machine's Application Control policy
(`ImportError: DLL load failed`). mypy 1.15.0 runs normally. Pinned in `pyproject.toml` and in
`.pre-commit-config.yaml` (rev `v1.15.0`) so local and CI agree. Revisit when the policy changes or
mypy 2.x drops the `librt` dependency.

**D-019 — Compiled dependencies carry upper version bounds, because this machine's Application
Control policy blocks low-reputation binaries.** Freshly published wheels containing native
extensions are refused at import time with
`ImportError: DLL load failed ... An Application Control policy has blocked this file`. Confirmed
blocked: `pandas 3.1.2`, `h3 4.5.1`, `hypothesis 6.170` (`_native`), `mypy 2.4` (`librt.base64`),
and uv's own venv launcher. Confirmed working: `pandas 2.2.3`, `numpy 2.2.6`, `scipy 1.14.1`,
`scikit-learn 1.5.2`, `shap 0.46.0`, `h3 4.1.2`, `hypothesis 6.122.3`, `mypy 1.15.0`,
`pyarrow 26`, `duckdb`, `pydantic-core`, `orjson`, `lightgbm`, `confluent-kafka`, `cryptography`.
Upper bounds are therefore pinned in `pyproject.toml`. This is a host-policy constraint, not a
technical preference: CI runs on Linux where it does not apply, and the Spark and API containers
are Linux too, so the pins only need to keep local and CI behaviour identical. **Flagged for the
owner:** the policy is a machine-level Windows setting; nothing in this repo changes it, and no
attempt was made to disable it. Revisit when the pinned versions gain reputation or the policy
changes.
