# CLAUDE.md — TIDELINE project context

Read this file, `TODO.md` and `PROGRESS.md` at the start of every session. Do not re-read the
codebase to rebuild context. Use `grep`/`glob` for single symbols.

## 1. What TIDELINE is

Multi-tenant maritime **dark-fleet, sanctions and voyage-risk intelligence platform**. It:

- ingests free live + historical **AIS** ship positions and free **government sanctions lists**;
- detects suspicious behaviour: going dark, spoofed positions, identity change, ship-to-ship (STS)
  meetings, draught change, loitering, identity cloning, dark-SAR;
- keeps a **bitemporal sanctions ledger** (valid time x system time) answering "what did we know at
  system time S about valid time T";
- scores vessel/voyage risk with explanations;
- serves banks, insurers, ports and regulators via an investigator workbench, screening API with
  signed webhooks, signed evidence packs, a control tower UI and revocable regulator data shares.

Correctness is proven by deterministic chaos tests and a **three-pillar proof**:
0 unaccounted events, 0 duplicate business effects, parity with an independent DuckDB oracle.

It is a product, not a demo. Never stub, fake, mock-in-production, or tick a feature without
passing tests.

## 2. Deadline map (12 days, 2-13 Dec 2026)

| Day | Date | Goal |
|----|----|----|
| 1 | Wed 2 Dec | BUILD: data + intelligence core (modules 1-10) |
| 2 | Thu 3 Dec | BUILD: product, trust, ops (modules 11-25) |
| 3 | Fri 4 Dec | harden, overflow, release candidate `v0.9.0-rc` |
| 4-5 | 5-6 Dec | Azure deploy |
| 6-7 | 7-8 Dec | Databricks |
| 8 | 9 Dec | export cloud proof, tag `v1.0.0` |
| 9-10 | 10-11 Dec | screen recordings, demo polish, game day |
| 11-12 | 12-13 Dec | LinkedIn post, screenshots, proof assets, destroy cloud |

## 3. Environment and hard constraints

- Windows 11 Pro, i7, 16 GB RAM, Docker Desktop + WSL2 (cap WSL2 at 12 GB in `.wslconfig`).
- Compose **profiles**: `core`, `app`, `obs`, `ml`. Never require all at once.
- Zero cash. Free/OSS tools and free data only.
- Azure credit $199.83 expires 14 Dec; **hard cap $180**; kill switch deletes at $170.
- Databricks 14-day trial starts Day 6.
- **Forbidden in Azure**: Azure OpenAI, GPU VMs, API Management, App Gateway/WAF v2, NAT Gateway,
  Azure Firewall, paid AKS node pools, Azure Load Testing, premium SKUs.
- Five items need outside money -> free substitute behind a switchable adapter: licensed satellite
  AIS, commercial ownership data, third-party pen test, SOC 2, ISO 27001.
- No local JDK on the dev box: Spark runs in the `spark` Docker profile. Pure-python streaming
  logic is unit-tested without Spark (see ADR 0003).

## 4. Stack

Python 3.12 + uv (single workspace), FastAPI, Pydantic v2, SQLAlchemy 2, structlog, OpenTelemetry.
Redpanda (local) / Event Hubs Kafka endpoint (cloud). Spark 4.x + delta-spark,
`transformWithStateInPandas` on RocksDB (fallback `applyInPandasWithState`; ADR 0002).
MinIO (local) / ADLS Gen2; Delta Lake; PostgreSQL 16 + RLS; Valkey; DuckDB (oracle, analytics,
DuckDB-WASM demo). Keycloak (OIDC/MFA/roles), OPA, SOPS/age + OpenBao local, Key Vault in Azure.
H3, MapLibre GL, deck.gl, Natural Earth. React + TS + Vite, i18n en/ar (RTL).
LightGBM, SHAP, MLflow OSS, Evidently; copilot via Ollama (async only).
OTel Collector, Prometheus, Grafana, Loki, Tempo; ntfy; Upptime.
Terraform (azurerm + databricks), Databricks Asset Bundles, GitHub Actions + OIDC, k3d + Argo
Rollouts, Traefik + Coraza WAF (OWASP CRS), step-ca, mkcert.
pytest, Hypothesis, mutmut, testcontainers, Schemathesis, Playwright, k6, ruff, mypy, pre-commit,
gitleaks, Semgrep, Trivy, Syft, cosign, ZAP.

## 5. Architecture rules (non-negotiable)

1. **Event time is truth.** Watermark `W = max(event_ts) - L`, `L = 15 min`. HOT lane if
   `received_ts - event_ts <= L - 2*trigger` (14 min), else DEFERRED. Late data never rewinds the
   watermark; it corrects Gold via versioned MERGE.
2. **Never overwrite.** Bronze is immutable; corrections are new versions with `valid_*` and
   `system_*` times, closed sentinel `9999-12-31`.
3. **Exactly one disposition per delivery**: `ACCEPTED`, `DUPLICATE`, `ID_COLLISION`,
   `QUARANTINED`, `DEFERRED`, `POLICY_REJECTED`. Never drop a row silently.
4. `event_id` = first 32 hex chars of
   `sha256(source|mmsi|event_ts_ms|lat*1e5|lon*1e5|sog*10|cog*10)`, receiver excluded.
   `payload_hash` = sha256 of canonical sorted-key payload. Same id + different hash =
   `ID_COLLISION`.
5. **Idempotent effects**: `alert_id = sha256(vessel|event_window|rule_version)`; sinks MERGE on
   `(alert_id, code, alert_version)`.
6. Independent **DuckDB oracle** reads only the truth ledger, never pipeline output.
7. Compute public facts **once**; tenants are bound only by governance (Postgres RLS + OPA locally,
   Unity Catalog on Databricks).
8. **No ML or LLM in the streaming hot path.** Rules decide; models and copilot assist async.
9. Label honestly: `SYNTHETIC` for generated/transposed data, `[TARGET]` for unmeasured numbers,
   `CAPTURED REPLAY` vs `LIVE` badge in the UI.
10. Every row carries `source`, `source_fidelity`, `licence`; exports enforce licence terms.

### Default detector parameters (`src/tideline/detect/rules.yaml`, carries `rule_version`)

- dark-gap `G`: 2 h risk corridors / 4 h open sea / 6 h moored
- rate cap: 40 per vessel per event-minute after dedup
- MMSI probation: new MMSI until 2 valid pings >= 30 s apart (TTL 30 min)
- dedup ring: 45 min
- spoof limit: 35 kn tanker/cargo, 50 kn others, skip dt < 60 s
- STS: H3 res 7 + 15-min bucket + k-ring(1), < 500 m, both SOG < 3 kn, >= 30 min
- draught shift: >= 1.5 m offshore after > 1 h
- loiter: SOG < 2 kn for >= 6 h outside anchorages
- dark-SAR: <= 1 km and +/- 30 min

## 6. Working method

1. One module at a time, in the order in `TODO.md`. Finish code + tests + docs line before the
   next module.
2. Write complete files in one go. Never paste diffs or echo file contents into chat.
3. Run that module's tests immediately; fix; re-run only failures. Full suite at day end and before
   tags.
4. Short chat replies: what was built, test result, next module.
5. Reuse `src/tideline/common/`. Generate repetitive code from one pattern.
6. Commit per module (conventional commits); tag at day ends.
7. Update `PROGRESS.md` and `DECISIONS.md` at the end of each module (a few lines).
8. When a session gets long: update `PROGRESS.md` + `TODO.md`, continue fresh from `CLAUDE.md`.

## 7. Repo map

```
CLAUDE.md TODO.md PROGRESS.md DECISIONS.md README.md LIMITATIONS.md SECURITY.md CONTRIBUTING.md
pyproject.toml Makefile .pre-commit-config.yaml .env.example .sops.yaml
docker/            compose.yml (profiles core|app|obs|ml) + service configs
contracts/         ais_position.v1.yaml sanctions_assertion.v1.yaml tenant_portfolio.v1.yaml
                   check_compat.py
src/tideline/
  common/          config hashing logging otel time licences errors
  ingest/          envelope validate producer dispositions adapters/
  reference/       sanctions/{ofac,uk,eu,un,snapshot} ports zones_h3 wikidata psc weather
  streaming/       bronze lanes silver vessel_processor late_correction sinks jobs
  detect/          dark_gap spoof identity sts_h3 draught port_calls loiter clone sar_match
                   rules.yaml
  ledger/          bitemporal restatement queries.sql continuity
  entity/          identity_scd graph fuzzy imo_checksum
  scoring/         composite features train explain model_card.md
  copilot/         briefs retrieval prompts/
  chaos/           generator faults tenants truth_ledger scenarios/s01..s11.yaml runner
  oracle/          batch_oracle pillars receipts
  tenancy/         rls.sql opa_client share_materialize crypto keys
  evidence/        pack sign templates/
  api/             main deps auth ratelimit webhooks_dispatcher schemas/ routers/
  finops/          cost_export unit_cost showback
web/workbench/     React+TS, i18n en/ar
web/control-tower/ 5 panels, DuckDB-WASM build
databricks/        databricks.yml resources/ sdp/ uc/ notebooks/
infra/terraform/   envs/{azure-prod,azure-dr} modules/
tests/             unit property contract integration clock_advance chaos security e2e load/k6 api
ops/               runbooks game-days slo status
demo/              storyline.md seed.py record/ videos/ screenshots/ linkedin_post.md proof/
docs/              adr/0001-0008 architecture.md api.md threat-model/ compliance/ licences.md
.github/workflows/ pr.yml main.yml deploy-azure.yml databricks.yml killswitch.yml
                   nightly-chaos.yml
```

## 8. Commands

```
make install        # uv sync all extras + pre-commit install
make lint           # ruff check + format --check
make type           # mypy (strict on core packages)
make test           # full pytest suite (no docker-only marks)
make test-unit      # unit + property + clock only
make up-core        # Redpanda + MinIO + Postgres + Spark
make up-app         # + API, Keycloak, OPA, Valkey, Traefik, web
make up-obs         # + OTel, Prometheus, Grafana, Loki, Tempo
make down           # stop everything, keep volumes
make nuke           # stop + delete volumes
make ingest-live    # live Digitraffic AIS -> Redpanda
make replay         # historical DMA replay
make chaos S=s01    # run one chaos scenario with three-pillar proof
make proof          # print latest proof receipts
make oracle         # rebuild DuckDB oracle and compare
```

## 9. Status

See `TODO.md` (all 66 features as checkboxes with tier + day + test files) and `PROGRESS.md`
(dated log). `DECISIONS.md` records every autonomous decision and assumption.
