# LIMITATIONS

What TIDELINE deliberately does not do, and where a free substitute stands in for something that
costs money. Nothing here is hidden in the demo: the UI, the evidence packs and the launch post
all carry the same labels.

## 1. Five capabilities that need outside money

Each is built behind a **switchable adapter**, so swapping the free substitute for the paid service
is a configuration change, not a rewrite.

| # | Paid capability | Free substitute in this build | Adapter seam | What is genuinely lost |
|---|---|---|---|---|
| 1 | **Licensed satellite AIS** (Spire, ORBCOMM, exactEarth) | Terrestrial AIS only: Danish Maritime Authority, US MarineCadastre, Finnish Digitraffic, Norwegian Kystverket, aisstream.io. Free Sentinel-1 SAR provides independent open-ocean presence. | `src/tideline/ingest/adapters/` + `source_fidelity` enum (`SATELLITE_LICENSED` exists but is never produced) | Coverage beyond roughly 40 nautical miles from a shore receiver. A dark gap in mid-ocean cannot be distinguished from "out of terrestrial range" without SAR. Mitigated by the coverage banner and by never raising a dark-gap alert where coverage is known to be absent. |
| 2 | **Commercial ownership / beneficial-owner data** (Equasis premium, IHS, Lloyd's List) | Owner and operator edges built from sanctions-list annotations plus Wikidata, with explicit `edge_confidence` and provenance on every edge. | `src/tideline/entity/graph.py` provider interface | Ultimate beneficial ownership chains and historical corporate changes. The graph shows what public sources assert and nothing more. |
| 3 | **Third-party penetration test** | Self-assessed OWASP **ASVS L2** checklist with each control mapped to an automated test, plus Semgrep, Trivy, gitleaks, and a ZAP baseline scan in CI. | `docs/threat-model/`, `tests/security/` | Independent adversarial testing. A self-assessment is not a pen-test report and is never described as one. |
| 4 | **SOC 2 Type II** | A control matrix (`docs/compliance/soc2_matrix.md`) mapping each Trust Services criterion to the evidence this repository actually produces — audit logs, chaos receipts, restore-drill timings, access reviews. | `docs/compliance/` | An auditor's opinion. This is audit **readiness**, not an attestation. |
| 5 | **ISO/IEC 27001 certification** | An ISMS skeleton: scope, risk register, statement of applicability, and the same evidence trail. | `docs/compliance/` | Certification by an accredited body. |

## 2. Data limitations

- **Terrestrial AIS is self-reported and gappy.** Receiver outages look like vessel silence. TIDELINE
  separates these with a per-receiver coverage model and a feed-health banner; scenario 8
  (provider outage) exists precisely to prove no false dark gaps are raised.
- **Sanctions lists are published snapshots, not a live feed.** Each download is stored as a hashed
  snapshot with its publication time as valid time and its ingest time as system time. Between
  publications, the ledger's answer is "as at the last snapshot" — this is visible, not implied.
- **Vessel reference attributes** (type, dimensions, draught) come from AIS static messages, which
  crews can and do mis-set. Draught-shift detection therefore requires a sustained change, not a
  single message.
- **Synthetic traffic exists and is always labelled `SYNTHETIC`.** The demo storyline plants a
  tanker; chaos scenarios generate deterministic traffic. No synthetic row is ever mixed into a
  table that is presented as observed reality without that label.
- **Geocoding of ports and anchorages** uses UN/LOCODE and the World Port Index, whose coordinates
  are sometimes approximate. Port-call detection uses H3 polygons with a tolerance rather than
  point distance.

## 3. Detection limitations

- Detectors are **deterministic rules**, tuned for explainability over recall. They will miss novel
  behaviour by design. The ML model assists asynchronously and never decides.
- **No ground truth exists** for "this vessel was actually evading sanctions". Model training uses
  planted and synthetic dispositions plus analyst dispositions from the workbench; precision and
  recall figures therefore describe performance against **that** label set and are labelled as
  such. They are not a claim about real-world interdiction outcomes.
- STS detection finds *co-location consistent with* a transfer, not a transfer. The alert wording
  and the evidence pack both say so.
- **The composite score is a declared policy, not a fitted model**, and its weights
  (`src/tideline/scoring/weights.yaml`, `composite/1`) are one engineer's reading of published
  typologies, not a calibrated instrument. They have never been validated against outcomes
  because no outcomes exist. A band is an opinion with its arithmetic shown.
- **The assisting LightGBM model is fitted to `SYNTHETIC` labels and is advisory only.** It
  learns the chaos generator, including the generator's gaps; its in-sample AUC is reported only
  because a collapse in it means the features never reached the model. It appears nowhere a
  person could mistake it for the published score, never in an evidence pack, and never in the
  streaming hot path. `SecondOpinion.is_advisory_only` stays true while the labels are generated.
  See `src/tideline/scoring/model_card.md`.
- Drift detection compares a current population against a reference one. It reports; it cannot
  act, and it cannot tell a genuine change in fleet behaviour from a feed that stopped arriving -
  it separates the two signals and leaves the judgement to a person.
- Dark-SAR runs over one corridor and a handful of free scenes processed locally. It demonstrates
  the matching algorithm; it is not continuous SAR surveillance.

## 4. Scale limitations

- Measured throughput and state-size figures are **single-machine** and labelled `[LOCAL]`, or
  short Azure bursts labelled `[AZURE]`. The capacity model to 400k vessels is arithmetic on those
  measurements and is labelled `[EXTRAPOLATED]` — it has not been run at that scale.
- The Azure deployment is a **prod rehearsal on a $180 budget**, not a production topology: single
  region plus a short second-region drill, consumption-tier Container Apps that scale to zero, a
  B1ms Postgres, 1 TU Event Hubs. It proves the design and the deploy path, not production
  capacity.
- Databricks work runs on a **14-day trial**. Model Serving is started, tested and deleted the same
  day to stay inside the budget.

## 4b. Workbench limitations

- **Authentication is a static bearer-token table until M11.** Keycloak (OIDC, MFA, role mapping)
  is the deployment's resolver; the static resolver reads tokens from configuration, never from
  code, and refuses to start in a production-like environment unless `TIDELINE_ALLOW_STATIC_API_TOKENS`
  is set deliberately. No MFA, no token expiry and no revocation list exist before M11.
- **Four-eyes needs two people.** A tenant with one actor can propose an outcome and never close
  a case. The product says so (`single_approver_warning`) rather than permitting self-approval:
  an audit trail recording a review that never happened would be worse than a case left waiting.
- **The audit chain is tamper *evidence*, not tamper proofing.** Anyone who can rewrite the
  database can rewrite the chain. What it buys is that a single altered, deleted, inserted or
  back-dated entry cannot pass unnoticed, and that the trail reduces to one digest an evidence
  pack can sign (M9). An external anchor — a signed digest held outside the deployment — is not
  built.
- **Attachment bytes are not served back by the API.** Only metadata and the digest are; the
  bytes live in object storage behind a signed expiring link issued by M9. An endpoint that
  streams an uploaded file back out of the application is how a content-type allow-list gets
  bypassed.
- **The hull screen reads an in-memory source.** `MemorySource` is what the tests, the chaos
  runner and the demo seed use; the Gold/Delta-backed source arrives with M10. Until then a
  deployed hull screen shows only what has been handed to the running process.
- **The browser tests stub the API.** The state machine, permissions and audit chain are proved
  in Python against a real application and a real SQL database; the Playwright suite proves what
  only a browser can — queue order, the self-approval explanation, right-to-left layout, keyboard
  reachability. No test drives the real API through the real UI end to end.

## 4c. Screening and monitoring limitations

- **The rate limiter is per replica, not distributed.** `TokenBucketLimiter.is_distributed` is
  `False` and says so in `/readyz`: with *n* API replicas a tenant can spend up to *n* times its
  allowance. The Valkey-backed limiter arrives with the cloud deployment. Publishing the honest
  property beats publishing a limit the product does not enforce.
- **Webhook secrets are stored in the database.** The signing path needs the secret, so it is
  kept - never logged, never in `to_row()`, never echoed by an endpoint. Envelope encryption
  under Key Vault lands in M11; the column is already sized for a wrapped secret. Until then a
  database reader can sign deliveries as TIDELINE.
- **Delivery is synchronous and never sleeps.** `Dispatcher.deliver` runs the retry schedule
  within the request, so a rescreen with delivery enabled takes as long as the slowest receiver
  allows. The queue-backed dispatcher, with attempts spread over real time via
  `next_attempt_at_ms`, is part of the cloud deployment. Dead letters are retained in process
  memory today, which means a restart loses the record of what failed.
- **Monitoring is pull, not scheduled.** A rescreen happens when something asks for one - the API
  or the chaos runner. There is no in-product scheduler yet, so "we will tell you when a hull in
  your book is designated" currently means "ask us daily and we will tell you what changed".
- **Ownership screening is only as good as the free ownership data.** The commercial registry is
  one of the five paid capabilities (section 1): paths come from the free sources behind the
  adapter, and every ownership hit is labelled a lead about a company rather than a finding about
  a hull.
- **A name is screened against the lists we hold, in Latin script.** There is no transliteration
  of Cyrillic or Arabic-script names beyond what the source lists publish themselves, so a hull
  designated only under a non-Latin spelling can be missed by a name-only screen. Every answer
  carries the caveat naming which lists were screened.
- **The SIEM export covers screening answers.** Alert rows have a renderer and unit tests
  (`from_alert_row`), but no endpoint streams detections to a SIEM yet; that arrives with the
  control tower's feed in M10.

## 4d. Evidence pack limitations

- **The signing key is protected by the filesystem and nothing else.** It is written unencrypted
  in PKCS8 PEM with owner-only permissions where the OS honours them (Windows ignores POSIX
  modes). A passphrase in an environment variable beside it would not be a real improvement; the
  real answer is Key Vault with a non-exportable key, which arrives with M11. Until then, anyone
  who can read the key file can sign packs as TIDELINE.
- **There is no key rotation, revocation or transparency log.** One key signs everything, its id
  is published, and a compromised key would have to be replaced by hand - and every pack signed
  by it would still verify. An external anchor (a digest published somewhere TIDELINE does not
  control) is not built.
- **Built packs are held in process memory.** `InMemoryPackStore` loses everything on restart and
  is not shared between replicas, which `/readyz` reports as `durable: false`. The
  object-storage backend behind the same protocol is part of the cloud deployment.
- **The PDF has no third-party accessibility audit.** It is tagged only as ReportLab emits it, so
  a screen reader will read the text in order but will not announce table structure. The JSON half
  of the pack carries the same content for anything that needs structure.
- **Voyage packs carry findings and designations that overlap a stated time window.** The assembler
  filters findings by window overlap and designations in force during the window. The hull is
  screened at the window's end. No composite score is carried. Ports, legs and cargo are not
  reconstructed; a caveat inside the pack says so.
- **A pack states what this deployment held.** It is not a statement about lists TIDELINE does not
  hold, about spellings its matcher did not catch, or about anything behind the five paid
  capabilities in section 1. Every pack says so in its own caveats rather than relying on this
  file being read.

## 5. Operational limitations

- One engineer, twelve days. There is no 24/7 on-call rota: alerts route to a phone via ntfy and a
  public status page. Runbooks exist per alert and per scenario, and one game day is executed.
- All cloud resources are **destroyed** at the end of the window. After that the public artefacts
  are: this repository, the recorded demo, the proof bundle, and a DuckDB-WASM static demo with a
  `CAPTURED REPLAY` badge. The live cloud stack is reproducible from Terraform, not running.
- Delta Sharing revocation is measured locally with the OSS server and on Databricks with managed
  sharing; both numbers are labelled with where they were taken.

## 6. Compliance limitations

- The compliance pack is **drafted by the engineer, not reviewed by counsel**. DPIA, RoPA, exit
  plan and incident process are credible engineering artefacts and explicitly not legal advice.
- Data residency is demonstrated with a regional cell module and a second EU region; it is not a
  sovereignty guarantee for any particular jurisdiction.
- Sanctions screening results are **decision support**. TIDELINE never asserts that a vessel or
  person *is* designated; it reports what each published list said, as at a stated time, with the
  snapshot hash that proves it.
- The sanctions **publication URLs are now verified against the live publishers**, and three of
  the five had to be corrected to get there (D-109, D-113, D-114). `make test` still proves the
  adapters against SYNTHETIC fixtures in each publisher's real shape, because a unit suite must
  not depend on five governments' uptime;
  `pytest -m integration tests/integration/test_live_sanctions_lists.py` is what checks the
  publishers themselves, and it is the only thing that can.
- Each adapter reads **one published format**. OFAC's advanced XML, the retired OFSI `.ods`
  spreadsheet and any future format change are not read; the parsers fail loudly rather than
  silently returning rows with no identifiers. The UK parser matches columns by meaning, so it
  reads both the current FCDO publication and the retired OFSI shape.
- **Port state control coverage is below what the authorities publish.** Paris MoU and Tokyo MoU
  release detention records as search pages and monthly PDFs rather than a machine-readable feed,
  so the package ships a SYNTHETIC dataset for tests and the demo and reads a real export only
  when an operator supplies one (D-080). A published record whose IMO number is absent or fails
  its checksum is kept and counted but never joined to a hull (D-078), so TIDELINE's joined
  coverage is lower than the published coverage by design.
- **Marine weather is model output, not an observation at the hull.** Open-Meteo re-serves NOAA,
  ECMWF and Copernicus forecasts on a grid coarser than a ship. It is therefore used only to
  excuse a finding, never to create one, and an unknown or stale verdict suppresses nothing
  (D-081, D-082).
- **The entity graph is in memory, with no graph database.** It holds a tenant's portfolio and its
  neighbourhood, rebuilt from its sources, and exposure is searched to three degrees. A
  whole-world ownership graph is out of scope for this build.
- **Ownership edges are community-sourced.** Beyond the owners a sanctions list names in its own
  entry, ownership comes from Wikidata at confidence 0.6 (D-083). A commercial ownership database
  would arrive through the same adapter; none is licensed here (item 2).
- **The local object store has no bucket versioning or object lock yet.** SeaweedFS replaced MinIO
  (D-094) and applies those through the S3 API rather than its shell, so the lake module sets them;
  until it does, WORM for evidence packs (R3) is enforced by the code that writes them and not by
  the store. In Azure it is a storage account setting.
- **DuckDB cannot reach the local object store on this machine.** The `httpfs` extension is blocked
  by Windows Application Control, so the oracle reads local files, and anything that must talk S3
  does it through boto3 or the Spark container. Nothing about the proof depends on it.
- **A cold start does not alert on silence it has never seen.** A hull whose first observation is
  already hours stale raises no dark gap until it has been seen twice, because one ping from a
  never-before-trusted MMSI is as likely to be a decoding artefact as a vessel. A process that has
  been running catches it; a process that just started does not, and the control tower's coverage
  banner is how an investigator can tell which they are looking at.
- **The live feed is one country.** Digitraffic covers Finnish waters, free and without a key. The
  other national feeds are wired as adapters; the global picture needs licensed satellite AIS,
  which is item 1 of the five paid capabilities.
- **Locally, nothing is published to Kafka.** `confluent-kafka`'s native library is blocked by this
  machine's Application Control policy (D-107), so the pipeline's topic writes go to an in-memory
  sink. Redpanda runs and its topics exist; the Kafka sink is exercised in CI and in Azure. A local
  run's receipt counts messages produced, not messages delivered to a broker.
- **The EU sanctions list needs an account, and this deployment has one.** The EU FSF download
  refuses an anonymous request: it needs `?token=<user id of a logged-in EU FSF portal user>`.
  The owner created the account; the token lives in the git-ignored `.env` as
  `TIDELINE_EU_SANCTIONS_TOKEN`, is sent with the request, and is never written into a snapshot's
  recorded origin (D-114). All five lists are therefore live. Anyone else running TIDELINE needs
  their own FSF account for the EU list; without one the other four still work and the fetch says
  exactly what is missing.
- **SAR vessel detections are not free; SAR coverage is.** Sentinel-1 *scene* metadata - footprint,
  sensing time, platform, mode - comes from the open Copernicus catalogue with no account, so the
  claim "a satellite looked here, then" is real mission data. Turning those scenes into ship
  positions means downloading the imagery, which needs a Copernicus account and about a gigabyte a
  scene, and running a detector over it: out of reach of this build's bandwidth and its machine.
  Detections therefore come through a switchable adapter - a real export when an operator supplies
  one, SYNTHETIC and labelled everywhere otherwise (D-116). A dark-SAR finding made from a
  generated contact says so in its own context field. No scene is ever generated.
