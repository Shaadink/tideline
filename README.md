# TIDELINE

**Maritime dark-fleet, sanctions and voyage-risk intelligence — multi-tenant, bitemporal, and
provably correct.**

TIDELINE ingests free live and historical AIS ship positions and free government sanctions lists,
detects deceptive shipping behaviour, keeps a bitemporal sanctions ledger that can answer *"what
did we know at system time S about valid time T"*, scores vessel and voyage risk with
explanations, and serves banks, insurers, ports and regulators through an investigator workbench,
a screening API, signed evidence packs and revocable data shares.

> **Honesty first.** Every row carries its `source`, `source_fidelity` and `licence`. Generated
> traffic is labelled `SYNTHETIC` everywhere it appears. Numbers are labelled `[LOCAL]`,
> `[AZURE]`, `[DATABRICKS]`, `[EXTRAPOLATED]` or `[TARGET]`; a CI job fails the build if an
> unmeasured number is presented as measured.

---

## Why it is unusual

Most risk tools answer "is this vessel sanctioned *now*". TIDELINE answers the question an auditor
actually asks: **"what did your system know, at the moment you took the decision, about the state
of the world at that time?"** That needs two independent time axes (valid time and system time),
immutable storage, versioned corrections, and a proof that nothing was lost in between.

So correctness is not asserted, it is **proven on every run** by three pillars:

| Pillar | Claim | How |
|---|---|---|
| 1. Conservation | **0 unaccounted deliveries** | every delivery gets exactly one disposition: `ACCEPTED`, `DUPLICATE`, `ID_COLLISION`, `QUARANTINED`, `DEFERRED`, `POLICY_REJECTED`; the counts must balance against the truth ledger |
| 2. Idempotence | **0 duplicate business effects** | a canonical multiset digest over `(alert_id, code, alert_version)` must be unchanged by replay, restart or fault injection |
| 3. Independence | **oracle parity** | a DuckDB oracle recomputes the expected answer from the truth ledger alone, never from pipeline output, and must agree exactly |

Each run emits a SHA-256 **proof receipt**. Eleven seeded chaos scenarios — schema poison, a 6-hour
blackout, a hard kill, a spoof flood, a retroactive sanction, an attempted cross-tenant read, a
regional failover, a provider outage, a rule upgrade, key revocation, and a 5x load surge — must
all stay green.

## What it detects

Dark gap (going silent), position spoofing, identity change, ship-to-ship rendezvous, draught
shift, port calls, zone breaches, loitering, identity cloning, and dark-SAR (a radar detection with
no matching AIS). Rules are deterministic, versioned and explained — no model decides in the hot
path. Parameters live in one file:

```
src/tideline/detect/rules.yaml      # carries rule_version; every alert records which version fired
```

## Architecture in one picture

```
free AIS feeds            sanctions lists            SAR / ports / zones / weather
(DMA, MarineCadastre,     (OFAC, UK, EU, UN)         (Sentinel-1, UN/LOCODE, WPI, EEZ, NOAA)
 Digitraffic, Kystverket,         |                            |
 aisstream)                       |                            |
      |                           v                            v
      v                   +-----------------+        +--------------------+
+-------------+           | bitemporal      |        | reference data,    |
| adapters    |           | sanctions ledger|        | H3 tessellation    |
| + contracts |           | valid x system  |        +--------------------+
+-------------+           +-----------------+
      | canonical envelope, event_id, payload_hash
      v
+--------------------------------------------------------------+
| Redpanda / Event Hubs                                        |
+--------------------------------------------------------------+
      | HOT lane                                   DEFERRED lane
      v                                                  |
+------------------------------+                         |
| stateful core (per vessel)   |  dedup ring, rate cap,   |
| event-time silence timers    |  MMSI probation,         |
| RocksDB state                |  kinematics              |
+------------------------------+                         |
      v                                                  v
+------------------+   +--------------------+   +----------------------+
| Bronze immutable |-->| Silver conformed   |-->| Gold versioned MERGE |<-- late corrections
+------------------+   +--------------------+   +----------------------+
                                                     |
             +---------------------------------------+-----------------------------+
             v                v                 v                v                v
      detection engine   risk scoring     workbench API     evidence packs    control tower
      (9 detectors)      (+ SHAP)         (RLS + OPA)       (signed, WORM)    (5 panels)
             |                                                   |
             v                                                   v
      DuckDB oracle  <-- truth ledger only -->  proof receipts (0 / 0 / parity)
```

## Quick start (local, free, no cloud account)

Requirements: Docker Desktop with WSL2, Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22+,
GNU Make. Cap WSL2 memory at 12 GB in `%UserProfile%\.wslconfig` before starting.

```bash
cp .env.example .env
make install            # uv sync + pre-commit hooks
make up-core            # Redpanda + MinIO + Postgres + Spark
make bootstrap          # topics, buckets, schemas, reference data
make ingest-live        # live AIS from Finnish Digitraffic into Bronze/Silver
make test               # full JVM-free suite
make chaos S=s01        # one chaos scenario with a three-pillar proof receipt
make proof              # print the latest receipts
```

Profiles are additive and never all run at once on 16 GB:

| Profile | Services | Use |
|---|---|---|
| `core` | Redpanda, MinIO, Postgres, Spark | ingest, stream, detect, prove |
| `app` | API, Keycloak, OPA, Valkey, Traefik, OpenBao, Delta Sharing, both front ends | the product |
| `obs` | OTel Collector, Prometheus, Grafana, Loki, Tempo | dashboards, SLOs, traces |
| `ml` | MLflow, Ollama | scoring, model registry, async copilot |

## Repository map

See [`CLAUDE.md`](CLAUDE.md) section 7 for the full tree, and:

| Path | What lives there |
|---|---|
| `contracts/` | contract-as-code schemas + the CI compatibility gate |
| `src/tideline/ingest/` | adapters, canonical envelope, validation, dispositions, quarantine |
| `src/tideline/streaming/` | lanes, Bronze/Silver/Gold, per-vessel stateful processor, late corrections |
| `src/tideline/detect/` | the nine detectors and `rules.yaml` |
| `src/tideline/ledger/` | bitemporal assertions, restatement, queries a–d, continuity proof |
| `src/tideline/entity/` | IMO-anchored identity history, entity graph, fuzzy screening |
| `src/tideline/chaos/` | deterministic fault injection, truth ledger, scenarios 1–11 |
| `src/tideline/oracle/` | independent DuckDB oracle, three pillars, receipts |
| `src/tideline/tenancy/` | RLS, OPA client, per-tenant crypto, regulator share |
| `src/tideline/api/` | FastAPI app, routers, auth, rate limits, signed webhooks |
| `web/workbench/` | investigator UI (React + TS, English and Arabic with RTL) |
| `web/control-tower/` | five-panel control tower + DuckDB-WASM public demo |
| `infra/terraform/` | Azure foundation and regional cell modules |
| `databricks/` | asset bundle, Lakeflow SDP, Unity Catalog grants, notebooks |
| `docs/` | ADRs, architecture, threat model, compliance pack, licences |
| `demo/` | storyline, seed, Playwright recordings, proof bundle, launch post |

## Documentation

- [`docs/architecture.md`](docs/architecture.md) — the data path in detail
- [`docs/adr/`](docs/adr/) — decisions 0001–0008 with revisit triggers
- [`docs/api.md`](docs/api.md) — screening and monitoring API
- [`docs/evidence-pack-spec.md`](docs/evidence-pack-spec.md) — what a signed pack contains and how to verify it
- [`docs/licences.md`](docs/licences.md) — every data source, its licence, and what may be redistributed
- [`docs/threat-model/`](docs/threat-model/) — STRIDE model with mitigations mapped to tests
- [`docs/compliance/`](docs/compliance/) — GDPR/UK GDPR, KSA & UAE PDPL, DORA/NIS2, advisory mapping, model risk
- [`LIMITATIONS.md`](LIMITATIONS.md) — what this build deliberately does **not** do
- [`SECURITY.md`](SECURITY.md) — reporting a vulnerability
- [`DECISIONS.md`](DECISIONS.md) — every autonomous engineering decision

## Status

Build log: [`PROGRESS.md`](PROGRESS.md). Feature checklist with the test files that prove each
item: [`TODO.md`](TODO.md).

## Licence

Apache-2.0 for the code — see [`LICENSE`](LICENSE). **Data is not covered by that licence**: each
source keeps its own terms, recorded per row and enforced on export. See
[`docs/licences.md`](docs/licences.md).
