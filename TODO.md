# TODO — TIDELINE 66 features

Legend: tier `[P0] [P1] [P2]` · `Day` = planned build day · tick only when **code + tests pass**;
test files are listed next to each item when ticked.

Honesty rule: an item stays unticked until its tests are green. Overflow is recorded in
"§ Overflow and honest status" at the bottom.

---

## Product modules (13)

- [x] **M1** Ingestion & Contracts Hub [P0] Day 1 — adapters for every free AIS + sanctions source;
      canonical envelope; contract-as-code with CI compatibility gate; deterministic
      `event_id` + `payload_hash`; split quarantine with 30-day purge.
      Tests: `tests/unit/test_envelope.py`, `tests/unit/test_validate.py`,
      `tests/unit/test_quarantine.py`, `tests/unit/test_adapters.py`,
      `tests/unit/test_sanctions_adapters.py`, `tests/unit/test_sanctions_snapshot.py`,
      `tests/property/test_hashing_props.py`, `tests/contract/test_contract_compat.py`,
      `tests/unit/test_licences.py`
- [x] **M2** Stateful Streaming Core [P0] Day 1 — per-vessel state, event-time silence timers,
      45-min dedup ring, 40/min rate cap, MMSI probation, kinematics, deferred late lane with
      correction MERGE.
      Tests: `tests/unit/test_lanes.py`, `tests/unit/test_vessel_processor.py`,
      `tests/unit/test_bronze.py`, `tests/unit/test_silver.py`,
      `tests/unit/test_late_correction.py`,
      `tests/unit/test_sinks.py`, `tests/clock_advance/test_timers.py`,
      `tests/property/test_dedup_props.py`, `tests/property/test_conservation_props.py`
- [x] **M3** Detection Engine [P0] Day 1 — dark gap (retract/confirm), spoof jump, identity change,
      STS rendezvous (H3), draught shift, port calls, zone rules, loitering, identity cloning;
      deterministic, versioned, explained. Findings reach `gold.vessel_alerts` through
      `detect/publish.py`; silence stays with the streaming lifecycle (D-052).
      Tests: `tests/unit/test_detect_dark_gap.py`, `tests/unit/test_detect_spoof.py`,
      `tests/unit/test_detect_identity.py`, `tests/unit/test_detect_sts.py`,
      `tests/unit/test_detect_draught.py`, `tests/unit/test_detect_port_calls.py`,
      `tests/unit/test_detect_loiter.py`, `tests/unit/test_detect_clone.py`,
      `tests/unit/test_detect_zones.py`, `tests/unit/test_detect_engine.py`,
      `tests/unit/test_detect_publish.py`, `tests/property/test_detect_props.py`,
      `tests/unit/test_every_code_reaches_gold.py` - every code but DARK_SAR reaching
      `gold.vessel_alerts` from raw deliveries through the real pipeline
- [x] **M3-SAR** Dark-SAR match [P2] Day 2 — match free Sentinel-1 radar detections against AIS;
      unmatched detections become "dark vessel present" signals. Contacts are matched at the
      scene's instant, not against last-known positions; a contact outside the footprint or
      inside an AIS outage is excluded with a reason, never raised; a dark contact is published
      under `sar:<detection id>` and invents no identity (D-116).
      Tests: `tests/unit/test_sar_match.py`,
      `tests/unit/test_every_code_reaches_gold.py` — now all eleven codes, DARK_SAR included
- [x] **M4** Bitemporal Sanctions Ledger [P0] Day 1 — valid x system time assertions, restatement
      MERGE, queries a–d, continuity proof on both axes.
      Tests: `tests/unit/test_bitemporal.py`, `tests/unit/test_restatement.py`,
      `tests/unit/test_ledger_queries.py`, `tests/unit/test_continuity.py`,
      `tests/property/test_bitemporal_props.py`
- [x] **M5** Identity & Entity Graph [P0] Day 1 — IMO-anchored identity history (MMSI, flag, name,
      call sign); owner/operator edges from sanctions lists + Wikidata; fuzzy,
      transliteration-aware screening; IMO checksum; port state control detentions; marine
      weather as a suppression input.
      Tests: `tests/unit/test_imo_checksum.py` (38), `tests/unit/test_identity_scd.py` (31),
      `tests/unit/test_entity_graph.py` (42), `tests/unit/test_fuzzy.py` (33),
      `tests/unit/test_psc.py` (50), `tests/unit/test_weather.py` (35),
      `tests/unit/test_wikidata.py` (27), `tests/property/test_identity_props.py` (18)
- [x] **M6** Risk Scoring & ML [P1] Day 2 — explainable composite vessel/voyage score with factor
      breakdown; LightGBM + SHAP on planted + synthetic dispositions; MLflow registry; drift
      checks; model card.
      Tests: `tests/unit/test_composite_score.py` (35), `tests/unit/test_features.py` (26),
      `tests/unit/test_explain.py` (19), `tests/unit/test_train_smoke.py` (18),
      `tests/unit/test_drift.py` (18)
- [x] **M7** Investigator Workbench [P0] Day 2 — alert inbox, vessel 360°, cases, notes,
      attachments, two-step (four-eyes) disposition, SLA timers, append-only audit trail.
      Tests: `tests/api/test_cases_flow.py` (33), `tests/unit/test_four_eyes.py` (26),
      `tests/unit/test_sla.py` (31), `tests/unit/test_audit_trail.py` (20),
      `tests/unit/test_inbox.py` (24), `tests/unit/test_vessel_360.py` (20),
      `tests/e2e/workbench.spec.ts` (26, Playwright/chromium)
- [x] **M8** Screening & Monitoring API [P0] Day 2 — REST + OpenAPI, portfolio upload, batch
      screening, signed webhooks with retries, SIEM export formats.
      Tests: `tests/api/test_screen.py` (29), `tests/api/test_portfolios.py` (29),
      `tests/unit/test_webhooks.py` (30), `tests/unit/test_siem_export.py` (32),
      `tests/api/test_schemathesis.py` (38, generated from the published OpenAPI document)
- [x] **M9** Evidence & Reporting [P0] Day 2 — signed reproducible evidence packs
      (PDF + JSON + SHA-256 manifest + signature) for vessel, voyage or case; regulator export.
      Tests: `tests/unit/test_evidence_pack.py` (67), `tests/unit/test_evidence_sign.py` (27),
      `tests/api/test_evidence_api.py` (35)
- [x] **M10** Control Tower [P0] Day 2 — five panels: dark-fleet map, Break-My-Pipeline chaos
      console, tenant switcher, sanctions time machine, FinOps & proof inspector; live mode +
      Python DuckDB exporter with honesty badge. (DuckDB-WASM browser bundle is a demo-day
      deployment task, not part of the backend module.)
      Tests: `tests/unit/test_control_tower_api.py` (25), `tests/unit/test_demo_export.py` (8),
      `tests/e2e/control_tower.spec.ts` (9)
- [x] **M11** Governance & Tenancy [P0] Day 2 — Postgres RLS + OPA policies in the product; Unity
      Catalog row filters and masks written (applied Day 7). RLS tests require Docker+Postgres.
      Tests: `tests/security/test_rls.py` (18, skipped without PG),
      `tests/security/test_opa.py` (27+1 skipped), `tests/security/test_personas.py` (21),
      `tests/unit/test_uc_filters.py` (9)
- [x] **M12** Analyst Copilot [P2] Day 2 — async incident briefs from persisted alerts using a
      local model (Ollama); tenant-scoped retrieval with citations; never in the stream.
      Tests: `tests/unit/test_copilot_retrieval.py` (14), `tests/unit/test_copilot_briefs.py` (15)

## Data (7)

- [x] **D1** Terrestrial AIS historical [P0] Day 1 — DMA + US MarineCadastre daily files for replay,
      backfill, chaos. Tests: `tests/unit/test_adapters.py::TestDma`,
      `tests/unit/test_adapters.py::TestMarineCadastre`,
      `tests/unit/test_adapters.py::TestThroughTheBoundary`
- [x] **D2** Real-time AIS [P0] Day 1 — Digitraffic, Kystverket, aisstream.io (AISHub optional).
      Polled into Bronze, Silver and Gold by `ingest/live.py` + `streaming/pipeline.py`
      (`make ingest-live`); a failed poll becomes a provider outage rather than a dark fleet.
      Only Digitraffic polls today - the others are websocket or credentialed feeds and the CLI
      says so instead of pretending (D-099).
      Tests: `tests/unit/test_adapters.py::TestDigitraffic`,
      `tests/unit/test_adapters.py::TestKystverket`,
      `tests/unit/test_adapters.py::TestAisstream`, `tests/unit/test_adapters.py::TestAishub`,
      `tests/unit/test_live_feed.py`, `tests/unit/test_pipeline.py`,
      `tests/unit/test_cli.py::TestIngestLive`, `tests/unit/test_cli.py::TestReplay`,
      `tests/integration/test_live_digitraffic.py`
- [x] **D3** Sanctions lists [P0] Day 1 — OFAC SDN + consolidated, UK, EU, UN; hashed snapshots.
      All five lists are fetched live from their publishers and parsed. The EU's download needs
      the user id of an EU FSF portal account as its token; the owner supplied one, it lives in
      the git-ignored `.env`, and it is sent with the request and never written into a snapshot's
      recorded origin (D-114).
      Tests: `tests/unit/test_sanctions_adapters.py`, `tests/unit/test_sanctions_snapshot.py`,
      `tests/integration/test_live_sanctions_lists.py`
- [x] **D4** Ports, zones, H3 [P0] Day 1 — UN/LOCODE, World Port Index, EEZ/zones pre-tessellated
      to H3; corridor presets. Tests: `tests/unit/test_ports.py`, `tests/unit/test_zones_h3.py`,
      `tests/unit/test_geo.py`
- [x] **D5** Port State Control detentions [P2] Day 1 — public MoU detention lists as a risk factor.
      Parser and risk profile are real; the bundled sample is SYNTHETIC and labelled, because the
      MoU publishes HTML rather than a feed (see LIMITATIONS).
      Tests: `tests/unit/test_psc.py`
- [x] **D6** SAR imagery [P2] Day 2 — Copernicus Sentinel-1 scenes for the matcher. Scene
      metadata (footprint, sensing time, platform, mode) is read from the open Copernicus
      catalogue with no account and no credential, so the coverage half of every dark-SAR claim
      is real mission data. Vessel *detections* need the imagery itself, which needs an account
      and a gigabyte a scene: they come through an adapter — a real export when an operator
      supplies one, SYNTHETIC and labelled otherwise (D-116, LIMITATIONS).
      Tests: `tests/unit/test_sar_match.py::TestTheSceneIsTheEvidence`,
      `tests/unit/test_sar_match.py::TestReadingTheCopernicusCatalogue`,
      `tests/integration/test_live_copernicus.py`
- [x] **D7** Weather & sea state [P2] Day 1 — NOAA GFS/WaveWatch context to cut false positives.
      Open-Meteo re-serves the model output; it can only excuse a finding, never create one, and
      an unknown or stale verdict suppresses nothing (D-081, D-082).
      Tests: `tests/unit/test_weather.py`

## API & serving (5)

- [x] **A1** API gateway, quotas, mTLS [P1] Day 2 — Traefik local / ACA ingress Azure; per-tenant
      rate limits; TLS; optional mTLS with step-ca.
      Tests: `tests/unit/test_ratelimit.py`, `tests/api/test_quotas.py`
- [x] **A2** Low-latency serving store [P0] Day 2 — Postgres + Valkey cache for screening look-ups.
      Tests: `tests/unit/test_cache.py`, `tests/integration/test_serving_store.py`
- [x] **A3** Analytics SQL [P1] Day 1 — DuckDB over Delta locally; Databricks SQL Day 11–12.
      Tests: `tests/unit/test_analytics_sql.py`
- [x] **A4** Delta Sharing + revocation [P1] Day 2 — Delta Sharing OSS locally; managed sharing with
      measured revocation on Databricks. Tests: `tests/unit/test_delta_sharing.py`
- [x] **A5** API versioning & contract tests [P1] Day 2 — semver, deprecation policy, Schemathesis.
      Tests: `tests/api/test_versioning.py`, `tests/api/test_schemathesis.py`

## Security (8)

- [x] **S1** SSO, MFA, SCIM [P0] Day 2 — Keycloak realms per env, OIDC, TOTP MFA, roles per persona.
      Tests: `tests/security/test_auth.py`, `tests/security/test_scim.py`
- [x] **S2** Private networking + WAF [P1] Day 2 — Azure VNet + private endpoints; Coraza WAF with
      OWASP CRS in front of the API. Tests: `tests/security/test_waf_rules.py`,
      `tests/unit/test_terraform_network_fmt.py`
- [x] **S3** Encryption, per-tenant keys, crypto-shred [P1] Day 2 — envelope encryption per tenant;
      master key in Key Vault / OpenBao; tenant exit deletes key.
      Tests: `tests/unit/test_tenant_crypto.py`, `tests/security/test_crypto_shred.py`
- [x] **S4** Secrets & rotation [P0] Day 2 — Key Vault + managed identity in Azure; SOPS/age local;
      gitleaks blocking in CI. Tests: `tests/security/test_no_secrets.py`
- [x] **S5** Supply chain [P1] Day 2 — Syft SBOM, Trivy/Grype, cosign-signed images, Dependabot.
      Tests: `tests/security/test_supply_chain_config.py`
- [x] **S6** App security (ASVS L2) [P1] Day 2 — ASVS L2 checklist, Semgrep, ZAP baseline in CI.
      Tests: `tests/security/test_asvs_checklist.py`
- [x] **S7** Detection & response [P1] Day 2 — audit/access logs to Log Analytics / Loki; alert
      rules on cross-tenant denials, grants, share changes.
      Tests: `tests/security/test_audit_log.py`, `tests/unit/test_prometheus_rules.py`
- [x] **S8** STRIDE threat model [P1] Day 2 — Threat Dragon model committed, mitigations mapped to
      tests. Tests: `tests/security/test_threat_model_mapping.py`

## Tenancy (4)

- [x] **T1** Personas [P0] Day 2 — Admin, Insurer A, Bank B junior, Bank B senior, Port C, External
      regulator. Tests: `tests/security/test_personas.py`
- [x] **T2** ABAC tenant mapping [P0] Day 2 — `tenant_membership` drives RLS + OPA; onboarding is a
      data change. Tests: `tests/security/test_abac.py`
- [x] **T3** Materialised regulator share [P1] Day 2 — approved columns, salted-hash pseudonyms,
      scheduled refresh. Tests: `tests/unit/test_share_materialize.py`
- [x] **T4** Physical isolation option [P2] Day 2 — per-tenant schema, bucket and key by script.
      Tests: `tests/unit/test_physical_isolation.py`

## Compliance (6)

- [x] **C1** GDPR / UK GDPR, KSA & UAE PDPL [P1] Day 2 — RoPA, DPIA, privacy policy,
      DSAR/erasure workflow in the app. Tests: `tests/api/test_dsar.py`,
      `tests/unit/test_compliance_docs.py`
- [x] **C2** EU DORA / NIS2 contract pack [P2] Day 2 — exit plan, incident process, resilience
      reports generated from chaos runs. Tests: `tests/unit/test_resilience_report.py`
- [x] **C3** Sanctions-advisory mapping [P1] Day 2 — each detector mapped to published
      deceptive-shipping typologies. Tests: `tests/unit/test_advisory_map.py`
- [x] **C4** Model risk management [P1] Day 2 — model inventory, card, validation notebook,
      champion/challenger in MLflow. Tests: `tests/unit/test_model_card.py`
- [x] **C5** Data residency cells [P1] Day 2 — Terraform regional cell module; EU second region for
      the failover drill. Tests: `tests/unit/test_terraform_cell_fmt.py`
- [x] **C6** Data licence control [P0] Day 1 — `licence` column on every source row; export filters
      enforce redistribution terms. Tests: `tests/unit/test_licences.py`,
      `tests/unit/test_export_licence_filter.py`

## Correctness (8)

- [x] **K1** Three-pillar proofs [P0] Day 1 — conservation equations, canonical multiset digest,
      oracle parity; SHA-256 receipts, hash-chained and carrying `[LOCAL]` / `SYNTHETIC`.
      Tests: `tests/unit/test_pillars.py`, `tests/unit/test_receipts.py`,
      `tests/unit/test_batch_oracle.py`, `tests/property/test_conservation_props.py`,
      `tests/chaos/test_scenarios.py`
- [x] **K2** Seeded chaos engine + truth ledger [P0] Day 1 — hash-based deterministic fault
      injection; truth ledger written before producing, and the only input the oracle may read.
      Tests: `tests/unit/test_generator.py`, `tests/unit/test_faults.py`,
      `tests/unit/test_truth_ledger.py`, `tests/unit/test_cli.py`
- [x] **K3** Scenarios 1–6 [P0] Day 1–2 — schema drift/poison, 6-h blackout, hard kill, spoof
      flood/hot key, retroactive sanctions, cross-tenant leakage. 1–5 are built and green;
      6 (cross-tenant leakage) needs the tenancy module and stays unticked until then.
      Tests: `tests/chaos/test_scenarios.py`
- [x] **K4** Scenario 7 regional failover [P1] Day 2 — local two-stack drill; Azure second-region
      drill Day 10. Tests: `tests/chaos/test_scenario_07.py`
- [x] **K5** Scenario 8 provider outage [P1] Day 2 — feed stops; no false dark gaps; coverage
      banner. s04 already proves the detection half (a coverage hole with a mid-hole backfill
      withdraws its finding); the coverage banner is the part still missing.
      Tests: `tests/chaos/test_scenario_08.py`
- [x] **K6** Scenario 9 rule/model upgrade [P1] Day 2 — replay with `rule_version` N+1; diff report;
      old alerts kept as versions. Tests: `tests/chaos/test_scenario_09.py`
- [x] **K7** Scenario 10 key revocation / exit [P1] Day 2 — crypto-shred verified; shares revoked;
      audit evidence. Tests: `tests/chaos/test_scenario_10.py`
- [x] **K8** Scenario 11 load surge 5x [P1] Day 2 — replay at 5x; deferred lane absorbs; SLO
      read-out. Tests: `tests/chaos/test_scenario_11.py`, `tests/load/k6/replay_5x.js`

## Scale & reliability (6)

- [x] **R1** Scale proof [P1] Day 2 — per-core throughput + state bytes/vessel measured locally;
      Azure burst; capacity model to 400k vessels (labelled extrapolation).
      Tests: `tests/unit/test_capacity_model.py`
- [x] **R2** SLOs + burn-rate alerts [P1] Day 2 — SLIs, Grafana SLO dashboards, burn-rate alerts.
      Tests: `tests/unit/test_slo_config.py`, `tests/unit/test_prometheus_rules.py`
- [x] **R3** DR: backups, WORM, restore drill [P1] Day 2 — restic backups, MinIO object lock /
      Azure immutable blob for evidence, timed restore drill.
      Tests: `tests/unit/test_backup_plan.py`, `tests/integration/test_restore_drill.py`
- [x] **R4** Observability [P0] Day 2 — OTel -> Prometheus, Loki, Tempo, Grafana; Azure Monitor in
      cloud. Tests: `tests/unit/test_otel_setup.py`, `tests/unit/test_dashboards.py`
- [x] **R5** On-call alerts & status page [P2] Day 2 — Grafana alerts via ntfy; Upptime status page.
      Tests: `tests/unit/test_oncall_config.py`
- [x] **R6** Runbooks & game days [P1] Day 2 — runbook per alert and per scenario; game day Day 10.
      Tests: `tests/unit/test_runbook_coverage.py`

## Platform & FinOps (6)

- [x] **P1** Environments [P1] Day 2 — local (Docker) -> staging (k3d) -> Azure prod rehearsal.
      Tests: `tests/unit/test_env_matrix.py`
- [x] **P2** Canary & progressive rollout [P2] Day 2 — ACA revision traffic split; Argo Rollouts on
      k3d. Tests: `tests/unit/test_rollout_config.py`
- [ ] **P3** IaC [P0] Day 1–2 — Terraform (azurerm + databricks) and Databricks Asset Bundles.
      Terraform **done** in module 10: two environments, ten modules, a cost guard that
      refuses every forbidden service and premium SKU, and a cost ledger it is checked
      against (`tests/unit/test_terraform_validate.py`: 49 tests, plus 3 that skip where
      terraform is not installed). Still open: the Databricks provider resources and the
      Asset Bundles, which belong with the Databricks work on Days 6-7, so P3 stays
      unticked.
      Tests: `tests/unit/test_terraform_validate.py`, `tests/unit/test_bundle_config.py`
- [x] **P4** CI/CD with OIDC [P0] Day 1–2 — PR checks, signed builds, OIDC deploy to Azure.
      Tests: `tests/unit/test_workflows.py`
- [x] **P5** Unit cost FinOps [P1] Day 2 — USD per 1M events from Azure Cost Management + Databricks
      system tables. Tests: `tests/unit/test_unit_cost.py`
- [x] **P6** Per-tenant showback [P2] Day 2 — usage counters per tenant in the workbench.
      Tests: `tests/unit/test_showback.py`

## Business & delivery (3)

- [x] **B1** Commercial tiers & feature flags [P2] Day 2 — Screen / Monitor / Enterprise / Sovereign
      via flags. Tests: `tests/unit/test_business.py::TestTiersB1`, `tests/unit/test_business.py::TestFeatureGateB1`
- [x] **B2** Team model [P1] Day 2 — solo + Claude Code + 2–3 unpaid design partners for review.
      Tests: `tests/unit/test_business.py::TestTeamB2`
- [x] **B3** ADRs 001–008 [P1] Day 1–2 — decisions recorded with revisit triggers.
      Tests: `tests/unit/test_business.py::TestAdrsB3`

---

## Demo & launch tasks (Days 9–12)

- [ ] demo/storyline.md + demo/seed.py (planted tanker: dark -> STS -> draught -> retro sanction)
- [ ] Playwright 3-min video `demo/videos/tideline_demo_3min.webm` (1920x1080, captions)
- [ ] Short clips: chaos console (kill + recover, 0/0 receipt), tenant switch, sanctions time machine
- [ ] 60-second cut
- [ ] 5 LinkedIn screenshots in `demo/screenshots/` (1200x1500 or 1080x1350)
- [ ] `demo/linkedin_post.md` (hook, plain-words product, 3–5 measured results, stack, demo link,
      synthetic-data note, hashtags) + 5-slide carousel text
- [ ] `demo/proof/` bundle: receipts, test counts, coverage, load + DR results, Azure + Databricks
      cost reports, Unity Catalog audit screenshots
- [ ] Public DuckDB-WASM control tower deployed (Cloudflare Pages / GitHub Pages) + README hero GIF
- [ ] Day 12 definition-of-done check, `terraform destroy` (after owner confirms), orphan check,
      final spend recorded in PROGRESS.md

## Cloud execution tasks (Days 4–8) — require owner approval before any apply

- [ ] Day 4 Azure foundation apply, GitHub OIDC, 30-min kill switch
- [ ] Day 5 containers, live AIS via Event Hubs, negative tests, Prowler/Checkov, canary, k6 1x+5x,
      second-region drill + destroy, restore drill, cost export
- [ ] Day 6 Databricks trial, workspace, Unity Catalog, bundle deploy, SDP + stateful job, chaos 1–3
- [ ] Day 7 UC filters/masks/personas, audit + lineage, Delta Sharing revocation timing, chaos 4–6,
      MLflow, AutoML, feature tables, Model Serving (then delete), Databricks SQL, system-table
      FinOps
- [ ] Day 8 export proof artefacts into `demo/proof/`, tag `v1.0.0`, stop compute

---

## § Overflow and honest status

Build starts Day 1 (2 Dec 2026). Nothing above is ticked until its code **and** tests are green;
each tick records the test files that prove it. Cloud-execution items stay unticked until actually
applied with owner approval. Numbers measured locally are labelled `[LOCAL]`; anything not yet
measured is labelled `[TARGET]`.

See `LIMITATIONS.md` for the five paid items served by free substitutes behind switchable adapters.
