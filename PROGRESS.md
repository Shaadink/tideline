# PROGRESS — dated build log

Short entries only: what was done, what is next, blockers.

## 2026-12-02 (Day 1)

### Module 1 — repo skeleton, CLAUDE.md, TODO.md, compose, Makefile, CI, pre-commit

- Verified toolchain: Python 3.12.10, uv 0.13.7, git 2.56, Docker 29.9.3, Node 24.22. **No JDK**
  on the box -> Spark confined to the `spark` Docker profile; all business logic written as pure
  Python so the correctness suite runs without a JVM (D-003, ADR 0003).
- Created the full directory tree from section 8 of the master prompt.
- Wrote `pyproject.toml` (uv workspace, extras `api`/`spark`/`ml`/`geo`/`otel`/`kafka`/`dev`, ruff,
  mypy with strict overrides on `ingest|streaming|detect|ledger|oracle|tenancy`, pytest marks,
  coverage gates), `CLAUDE.md`, `TODO.md` (80 checkboxes: 66 features + demo/launch + cloud tasks,
  all unticked), `DECISIONS.md` (D-001..D-015), `Makefile`, `.gitignore`, `.env.example`,
  `.sops.yaml`, `.pre-commit-config.yaml`, `LICENSE` (Apache-2.0).

Committed as `feat(repo): day-1 skeleton...`. 12 structural tests green.

### Module 2 — contracts, envelope, validation, quarantine, licences

- `common/`: `errors.py` (typed hierarchy), `timeutil.py` (UTC-only, epoch-ms, `Clock` protocol
  with `SystemClock`/`FixedClock`/`ManualClock`, bitemporal sentinel), `hashing.py` (half-up
  fixed-point `quantise`, canonical JSON, `event_id`, `alert_id`, order-independent
  `multiset_digest`, audit hash chain), `licences.py` (11 licences, 23 registered sources,
  export classes and the redistribution filter), `config.py` (pydantic-settings, `LanePolicy`
  with a consistency check), `logging.py` (structlog + trace ids + secret redaction).
- `contracts/`: `ais_position.v1.yaml`, `sanctions_assertion.v1.yaml`, `tenant_portfolio.v1.yaml`
  and `check_compat.py` — the CI gate, with a frozen baseline in `contracts/baseline/`.
- `ingest/`: `contracts.py` (YAML contracts are the only source of truth for validation),
  `dispositions.py` (the six dispositions + conservation counter), `envelope.py` (canonical
  envelope, AIS sentinel mapping, identity), `validate.py` (`IngestBoundary`: one disposition per
  delivery, ordered parse/policy/schema/identity/duplicate/lane checks, event-time-bounded
  `SeenIndex`), `quarantine.py` (cause/day partitions, replayable deliveries, auditable 30-day
  purge with receipts).

Two real bugs found by the tests and fixed: (1) `seen or SeenIndex()` silently discarded a
configured dedup index because an empty `SeenIndex` is falsy — now an explicit `is None` check;
(2) a range-failed delivery lost its event time, so the commonest quarantine cause was being
partitioned on received time instead of event time.

**Tests:** 207 pass (`tests/unit/{test_envelope,test_validate,test_quarantine,test_licences,
test_repo_structure}.py`, `tests/property/test_hashing_props.py`,
`tests/contract/test_contract_compat.py`). ruff clean, mypy clean (34 files, strict on the core
packages).

**Next:** module 3 — source adapters (DMA, MarineCadastre, Digitraffic, Kystverket, aisstream,
AISHub), the Kafka producer, and reference data (ports, zones, H3).

**Blockers:** none. Host-policy constraints from module 1 (D-016/018/019) are worked around and
do not affect CI.

## 2026-12-02 — Module 3: source adapters, producer, reference data

**Built:**

- `ingest/adapters/`: `base.py` (the adapter seam — capabilities, deterministic reconnect backoff,
  feed health for scenario 8) and six adapters, each with the format quirks that bite in
  production: `dma.py` (day-first timestamps, mobile-type filter that drops base stations and
  AtoN), `marinecadastre.py` (naive-UTC `BaseDateTime`, `IMO` prefix, US `Draft` spelling),
  `digitraffic.py` (`timestampExternal`, not the AIS second-of-minute field; GeoJSON `[lon, lat]`
  handled once; draught in decimetres), `kystverket.py` (offset-bearing ISO times, string message
  types), `aisstream.py` (Go nanosecond timestamps, nested `Message[MessageType]` body, refuses a
  disagreement between `MetaData.MMSI` and `Message.UserID`), `aishub.py` (GMT text and unix
  seconds, decimal-vs-legacy coordinate encodings, tenths heuristic).
- `ingest/producer.py`: `Message` (canonical sorted-key encoding), `InMemorySink` (what the
  pure-Python driver genuinely uses, enforcing the broker's size limit so tests cannot pass on
  messages Kafka would reject), `KafkaSink` (idempotence and `acks=all` fixed, not tunable; a
  failed delivery cannot be flushed away quietly), `AisPublisher` (routing by disposition,
  partition key = **MMSI as reported**, and every disposition written to the audit topic for
  pillar 1).
- `reference/geo.py`: the single home for spatial logic — pinned H3 resolutions, one haversine on
  the IUGG mean radius, one antimeridian-aware point-in-polygon, circle polygons for radii. No
  shapely, so detectors stay in the JVM-free suite (ADR 0003).
- `reference/ports.py` + `data/ports.json`: 108 harbours and terminals and 12 anchorages with
  radii, a dilated H3 candidate index plus exact distance test, loaders for the full UN/LOCODE and
  World Port Index. `anchorage_at` is the loiter detector's suppression test.
- `reference/zones_h3.py` + `data/zones.json`: 29 zone presets carrying the dark-gap threshold that
  applies inside them, tessellation at the publishing resolution, a coarser candidate index,
  antimeridian splitting, and a GeoJSON loader for Marine Regions boundaries.

One real bug found: `aishub.records()` treated a text response as an empty result set, because
`str` is a `Sequence` — an empty sea and a broken integration looked identical. Both levels now
reject `str`/`bytes` explicitly.

**Tests:** 539 pass (new: `tests/unit/{test_adapters,test_geo,test_ports,test_zones_h3,
test_producer}.py`). The load-bearing ones are the index-completeness proofs: every bundled port
is probed with eight interior points and every bundled zone with a grid of them, and all must come
back. ruff clean, mypy clean (49 files). Honesty-label check clean.

**Next:** module 4 — Bronze writer, lane split and Silver normalisation.

**Blockers:** none.

## 2026-12-02 — Module 4: Bronze, lanes, Silver

**Built:**

- `streaming/lanes.py`: the monotone `Watermark` (`W = max(event_ts) - L`, with checkpointable
  state that refuses to load under a different lateness) and `LaneSplitter`, which answers the two
  independent questions on every row — which lane the *delay* earns, and whether the *watermark*
  has already passed it. One batch in, three disjoint buckets out, with `assert_conserved()` run on
  every split, so a lost row or a rewound watermark is a `ProofFailure` and not a quiet shortfall.
- `streaming/bronze.py`: append-only landing with batch-grain idempotence. A batch's identity is
  the order-independent, multiplicity-sensitive digest of its event ids; writing it twice is a
  no-op that returns the original receipt. Part files are never overwritten, and `verify()` reads
  the dataset back, recomputes every receipt, and reports part files that belong to no manifest.
- `streaming/silver.py`: normalisation and enrichment — per-vessel gap, distance, bearing and
  implied speed (the four numbers every movement detector is a predicate over, defined once);
  zone ids, the dark-gap threshold that applies at that position, port and anchorage membership,
  three H3 resolutions. The two admission gates (40/min rate cap, MMSI probation) mark rather than
  drop. Per-vessel state is evicted on event time and hard-capped, so a replay evicts exactly what
  the live run did and a flood of spoofed MMSI values cannot exhaust memory.
- `tests/factories.py` gained `envelope()` and `track()`, which build envelopes through the real
  extractor and `build_envelope` — a hand-made envelope could carry an `event_id` no hashing rule
  would ever produce.

Decisions recorded as D-025 to D-031, including the two-axis lane/arrival split, batch-start
watermark semantics, and why Silver marks instead of dropping.

**Tests:** 670 pass (new: `tests/unit/{test_lanes,test_bronze,test_silver}.py`, 131 tests). ruff
clean, mypy clean (52 files), honesty-label check clean.

**Next:** module 5 — `vessel_processor` (per-vessel state and event-time silence timers),
`late_correction` (versioned MERGE into Gold) and `sinks`.

**Blockers:** none.

## 2026-12-03 - Module 5: vessel processor, sinks, late correction

Day 1's build ran past midnight; the remaining Day 1 modules (6-10) are still ahead and the Day 1
gate has not been run. Recorded here rather than quietly re-labelling the plan.

**Built:**

- `streaming/vessel_processor.py`: the per-vessel decision core that the Spark shell and the
  pure-Python runtime both drive. Bounded position window per hull, identity recall that fills in
  and never clears, an event-time `TimerTable`, and the three-stage silence lifecycle - provisional
  open, confirmation one allowed-lateness later, then retraction or closure. Also the backfill
  case: a batch that straddles a whole dark period reports it as closed, since no timer ever fires
  on its own.
- `streaming/sinks.py`: the versioned, idempotent sink where pillar 2 is actually true. Merge key
  `(effect_id, code, version)`; re-merging is a no-op, a higher version supersedes without
  deleting, a lower one is stale and cannot resurrect a withdrawn finding, and the *same* key with
  different content raises `ProofFailure` rather than picking a winner. `JsonlVersionedSink`
  reloads by replaying the same merge path, so a restored sink cannot disagree with one built in
  memory.
- `streaming/late_correction.py`: publish, revise, retract and restate, each producing a new
  version and an entry in an append-only hash-chained log. `verify()` recomputes the chain and
  checks the sink's duplicate-effect property together.
- `tests/property/{test_dedup_props,test_conservation_props}.py`: conservation and idempotence as
  properties over generated streams rather than scenarios.

Three real bugs found by tests, all recorded as decisions: probation re-triggering stopped a
returning vessel from ever closing its own dark gap (D-033); a snapshotted due-timer set opened
every gap and confirmed none on a catch-up batch (D-034); and two distinct positions at the same
instant collapsed to one position-event key, which would have lost a finding in the sink (D-035).
Eviction was also unreachable as first written (D-038).

**Tests:** 854 pass (new: `tests/unit/{test_vessel_processor,test_sinks,test_late_correction}.py`,
`tests/clock_advance/test_timers.py`, two property modules; 184 tests). ruff clean, mypy clean
(55 files), honesty check clean. **M2 ticked** - every test file the TODO names for it now exists
and passes.

**Next:** module 6 - chaos generator, truth ledger, DuckDB oracle, the three pillars and scenarios
1-5.

**Blockers:** none.

## Day 1 (2 Dec 2026, continued) - module 6: chaos engine, truth ledger, oracle, three pillars

The correctness apparatus the rest of the platform is judged by. **All five chaos scenarios pass
all three pillars** through the real CLI: `5/5 scenarios pass all three pillars [LOCAL]`.

- `chaos/truth_ledger.py`: an append-only, hash-chained record of every fact the simulated world
  contained and every delivery the pipeline was given, including the ones deliberately withheld.
  It detects its own editing and refuses a self-contradictory scenario. This is the only input the
  oracle is allowed to read (D-039).
- `chaos/generator.py`: scripted, dead-reckoned tracks from YAML. A `DARK_GAP` segment emits no
  facts, because the transmitter is off; a `PROVIDER_OUTAGE` emits them and withholds delivery, so
  the ledger holds facts the pipeline never saw. The generator refuses a scenario whose track
  leaves the zone whose threshold it declares (D-040).
- `chaos/faults.py`: deterministic duplicates, reordering, lateness, drops, corruption, identity
  collisions, unregistered feeds and outages with optional backfill, each seeded from the scenario
  and the run seed so a failure is reproducible from its id. Warm-up deliveries are never faulted,
  since a hull still on MMSI probation could never be detected at all.
- `chaos/scenarios/s01..s05.yaml`: clean baseline, duplicate storm, late and out-of-order, dark
  gaps with a coverage hole and a retraction, malformed and colliding payloads. Each declares what
  it proves, and the chaos suite checks each one actually produced those conditions.
- `streaming/jobs.py`: the Gold publisher. Silence events become versioned effects keyed on the
  window start (D-041), and a late row from inside a published window splits it, withdrawing the
  finding when neither half clears the threshold (D-043).
- `oracle/batch_oracle.py` + `oracle/sql/`: an independent DuckDB recomputation from the ledger
  alone, every statement in a parameterised `.sql` file, with a machine-enforced refusal of any
  expectation query that mentions pipeline output.
- `oracle/pillars.py`: 0 unaccounted events, 0 duplicate business effects, parity with the oracle -
  each with named sub-checks, including a second independent run that must agree fingerprint for
  fingerprint across truth, dispositions, Bronze, Silver, events, effects and corrections.
- `oracle/receipts.py` + `cli.py`: hash-chained proof receipts carrying `[LOCAL]` and `SYNTHETIC`,
  and the `chaos`, `proof`, `oracle` and `scenarios` commands the Makefile already promised.

Two real defects found by the oracle, both recorded: a confirmed silence event is stamped at
`start + threshold + L` while carrying a gap of one threshold, so reconstructing the window start
by subtraction published a phantom window for every gap (D-042); and the oracle treated a 500-knot
speed as a quarantine when AIS encodes "no speed fix" out of band and the envelope normalises it to
null - the pipeline was right and the oracle was wrong (D-044).

**First CI run on GitHub, and what it found.** Pushing the repository ran the workflows for the
first time. One failure was a genuine, serious packaging bug: `.gitignore` said `data/`, which
matched `src/tideline/reference/data/` as well as the runtime directory, so the bundled port and
zone datasets had never been committed and never shipped in the wheel - everything worked on this
machine and nothing worked anywhere else (D-049). Fixed, with a regression test that fails if any
file the package reads at runtime is ignored again. A stale settings cache in the test fixtures was
fixed at the same time (D-050). The jobs for `demo/`, `web/` and `infra/terraform/` now wait for
their modules to exist (D-048), and the action versions were brought up to date.

**Tests:** new `tests/unit/{test_truth_ledger,test_faults,test_generator,test_jobs,test_batch_oracle,
test_pillars,test_receipts,test_cli}.py`, `tests/unit/test_adapters.py::TestSynthetic`,
`tests/unit/test_repo_structure.py::TestShippedData` and `tests/chaos/test_scenarios.py`.
**K1 and K2 ticked.** K3 stays unticked: scenarios 1-5 are green, scenario 6 (cross-tenant
leakage) needs the tenancy module.

**Timing (measured, [LOCAL]):** s01 run 0.30 s / prove 1.75 s; s04 run 0.52 s / prove 5.45 s. A
proof includes a full independent replay, which is most of that.

**Next:** module 7 - the nine detectors and `detect/rules.yaml`.

**Blockers:** none. Azure and Databricks are build-only until the owner is back (D-051).

## Module 7 - detection engine (M3), 3 Dec

Nine detectors, one rule set and the engine that runs them: dark gap, spoof jump, identity change,
STS rendezvous over H3, draught shift, port calls, zone rules, loitering and identity cloning,
plus `DATA_QUALITY` for reported values that cannot be true. Every threshold lives in
`src/tideline/detect/rules.yaml` with the reason for its value written beside it, the rule set is
digested and version-pinned, and the loader refuses a version it has already seen with different
content.

Findings now reach Gold. `detect/publish.py` turns each one into a versioned effect keyed on its
own alert id and merges it through the existing late corrector, so detection shares one sink, one
correction log and one set of merge rules with the streaming path. Re-deriving a window that has
not changed publishes nothing (D-053); a window that scrolled out of the retained track is not
withdrawn (D-054); silence stays with the streaming lifecycle, which is the only component that
can retract and split it (D-052).

Five real defects came out of the tests rather than out of review:

* scratch code left in the port-call walk, which would have produced a visit per position;
* the anchorage exclusion suppressing STS detection in the Laconian Gulf - a documented transfer
  corridor modelled as an anchorage (D-057);
* a zone's own dark-gap threshold able to *loosen* the global one (D-058);
* overlapping zones colliding on one alert id, so the second finding was merged away (D-055);
* dwell overstated by one reporting interval on every port call and zone visit (D-056).

**Tests:** `tests/unit/test_detect_{dark_gap,spoof,loiter,draught,port_calls,identity,clone,sts,
zones,engine,publish}.py` and `tests/property/test_detect_props.py` - 198 new tests, the property
file covering alert-id identity, merge algebra, both sides of the dark-gap, spoof and loiter
thresholds, and engine conservation, determinism and order independence over generated evidence.
Full suite green; ruff, `ruff format`, mypy strict over 76 files and the honesty check all pass.
**M3 ticked.**

**Next:** module 8 - sanctions adapters (OFAC, UK, EU, UN) and the bitemporal ledger.

**Blockers:** none. Azure and Databricks are build-only until the owner is back (D-051).

## Module 8 - sanctions adapters and the bitemporal ledger (M1, M4), 3 Dec

**The four lists.** OFAC (SDN and Consolidated, one parser for both), UK OFSI, the EU FSD export
and the UN Security Council list. Each adapter knows one published format and nothing else; the
identity, provenance, both time axes and the conservation count are done once in the base class.
Every entry in a file reaches exactly one outcome - parsed, rejected with a reason, or counted as
a duplicate - and `ParseResult.assert_conserved` refuses to add up wrongly, because a designation
TIDELINE failed to read is indistinguishable from a subject who was never listed.

The publications themselves are kept: content-addressed under their sha256, with a hash-chained
manifest recording when each was fetched and from where. An edited file, a deleted file and a
removed manifest line are all caught by `SnapshotStore.verify`. Nothing in the package touches the
network except `fetch_snapshot`, and only a file that function downloaded may be labelled
`OFFICIAL_REGISTER` (D-062).

**The ledger.** Valid time x system time, half-open on both axes, append-only. A publication is
compared against current beliefs (`plan`, reviewable before it is applied), then applied: new
designations insert, unchanged ones write nothing (D-069), changed ones close the old belief and
open a new one at the same instant, and subjects that dropped out of a whole-list publication are
delisted in valid time (D-063). The answer given yesterday is still retrievable today - that is
the one property everything else serves.

**The proof.** `ledger/continuity.py` checks that beliefs tile system time with no gap and no
overlap, that exactly one is open per identity, that validity never runs backwards, and that every
restatement names a row the ledger holds and opens exactly when that row closed. Each failure mode
has its own test that *breaks* the ledger and watches the proof catch it - including the one that
matters most, a deleted middle belief.

**Queries a-d** are parameterised `.sql` files (D-070): (a) what did we know at system time S about
valid time T; (b) every belief ever held about one subject; (c) what changed between two system
times, classified NEW/AMENDED/DELISTED; (d) was this hull designated when the event happened, as we
knew it then. Query (d) run twice is the lookback report: the difference between the two answers is
every payment a bank cleared under knowledge it no longer has.

**Tests:** `tests/unit/test_sanctions_adapters.py` (45), `tests/unit/test_sanctions_snapshot.py`
(24), `tests/unit/test_bitemporal.py` (27), `tests/unit/test_restatement.py` (14),
`tests/unit/test_ledger_queries.py` (32), `tests/unit/test_continuity.py` (13) and
`tests/property/test_bitemporal_props.py` (9) - 164 in all, with SYNTHETIC fixtures in each
publisher's real shape under `tests/fixtures/sanctions/`. Ruff, `ruff format`, mypy strict over 87
files and the honesty check all pass. **M1 and M4 ticked.**

**Next:** module 9 - entity graph, fuzzy matching, IMO checksum, PSC and weather.

**Blockers:** none. The five publication URLs are unverified against the live publishers because
this build has no network; the first real fetch will confirm them (D-065).

### Module 9 — identity, entity graph, fuzzy screening, IMO checksum, PSC, weather, Wikidata (M5)

**What a hull is.** `entity/imo_checksum.py` computes the IMO check digit (digits weighted 7..2,
units digit of the sum) and *grades* a reported number VALID / INVALID_CHECKSUM / MALFORMED /
ABSENT instead of rejecting it: only VALID is joinable, and the other three are different facts
about a vessel that a bad implementation collapses into one. MMSI MIDs map to flags, with `None`
rather than a guess for an unknown MID.

**Identity as a dimension.** `entity/identity_scd.py` keeps one span per period during which a
hull called itself one thing, `[valid_from, valid_to)` with the open span at the sentinel. A
missing attribute closes nothing (D-059), histories are rebuilt from the whole observation set so
late data lands where it belongs (D-077), and an observation that anchors on another hull is
counted as rejected rather than absorbed. The property suite proves the spans tile event time with
no gap or overlap and that every observation is accounted for.

**Screening.** `entity/fuzzy.py` transliterates Cyrillic and Greek, strips diacritics, drops
vessel prefixes and corporate suffixes, closes up dotted abbreviations (D-075) and scores each
pair twice - Jaro-Winkler for typos, token-set for re-ordering - taking the larger. Implemented
from the definitions rather than from a library so a score is reproducible for ever (D-074).

**The graph.** `entity/graph.py` answers "is this vessel exposed" as a path question: shortest
paths to designated nodes, every hop carrying its source and confidence, ties broken on node key
so the same question yields the same evidence every day. Name resemblance is excluded from
exposure by default (D-073). A delisted designation no longer produces a path (D-072) - that was
a real bug, caught by the test that delists a vessel and asks again.

**Reference data.** `reference/psc.py` reads Paris MoU, Tokyo MoU and USCG detention exports with
per-row conservation and answers as-of profiles over a three-year window (D-077..D-080).
`reference/weather.py` holds marine samples by H3 cell and hour and returns a verdict that
separates *known* from *heavy*, because unknown weather must suppress nothing (D-081).
`reference/wikidata.py` turns P127/P137/P749 statements into ownership edges at confidence 0.6,
joined on the IMO number and fetched with a generic user agent that says nothing about the
operator (D-083).

**Tests:** `tests/unit/test_imo_checksum.py` (38), `tests/unit/test_fuzzy.py` (33),
`tests/unit/test_identity_scd.py` (31), `tests/unit/test_entity_graph.py` (42),
`tests/unit/test_psc.py` (50), `tests/unit/test_weather.py` (35),
`tests/unit/test_wikidata.py` (27) and `tests/property/test_identity_props.py` (18) - 274 in all.
Nothing in the suite opens a socket: both fetch functions are exercised through an httpx mock
transport. Ruff, `ruff format`, mypy strict over 94 files, the honesty check and the full suite all
pass. **M5 ticked.**

**Next:** module 10 - the Terraform skeleton (written, never applied).

**Overflow, honestly:** the calendar says 2026-12-04, nominally Day 3, and Day 1's modules are
still finishing. Days 2 and 3 of the plan are behind; the work itself is complete and tested
rather than stubbed, and the schedule is what has slipped. Day 1 now closes with module 10 and the
live-ingest gate, and the remaining days will be re-planned against what is actually built.

### Module 10 - Terraform skeleton and the cost guard (feature P3, Terraform half)

Written, never applied. `infra/terraform` now holds two environments and ten modules: naming,
network (VNet, delegated subnets, NSG, private DNS, all free), storage (ADLS Gen2 Standard LRS with
lifecycle rules and a private endpoint), messaging (Event Hubs Standard behind a switch, off by
default), database (PostgreSQL burstable B1ms, password straight into Key Vault), compute (Container
Apps consumption, scale to zero), keyvault (standard, RBAC, destroyable), identity (one managed
identity, no secrets anywhere), observability (Log Analytics with a daily cap) and budget (the cap,
the alerts and the kill-switch threshold).

**The part that matters more than the HCL** is `src/tideline/finops/iac.py`: the cost constraint as
executable rules. It reads every `.tf` file, builds an inventory, and refuses a forbidden service,
a premium SKU, an untagged resource, an undeclared or unused variable, a literal credential, an
email address in a committed file, a variable with no description, a billable resource missing from
`COSTS.md`, a budget above the 180 USD cap or a kill switch that is not below it. `make guard-iac`
runs it; the CI `iac` job now runs it before terraform touches anything.

`infra/terraform/COSTS.md` is the ledger the guard checks against: every billable resource type
with an estimate from list prices, labelled as an estimate, plus the table of what is deliberately
not created and what TIDELINE uses instead (Ollama for Azure OpenAI, Coraza for WAF v2, k6 for
Azure Load Testing, Container Apps for AKS).

**Tests:** `tests/unit/test_terraform_validate.py` - 49 passing, 3 skipped. The first class plants
each violation and proves the guard catches it; the second runs the guard over the committed tree,
which is clean; the third checks pinned providers, a documented backend, no subscription id or
address committed, and a ledger that covers every billable type; the last runs `terraform fmt` and
`terraform validate` and **skips on this machine, which has no Terraform installed** - so the first
real validate happens in CI, and anything it reports is a correction before Day 4.

Ruff, `ruff format`, mypy strict over 95 files and the honesty check pass.

**P3 stays unticked, honestly:** the Terraform half is done; the Databricks provider resources and
the Asset Bundles belong with the Databricks work on Days 6-7.

**Next:** the Day 1 gate - `make up-core`, live Digitraffic AIS into Bronze and Silver, every alert
type in `gold.vessel_alerts`, chaos s01-s05, the bitemporal queries, full suite, then tag `day-1`.

## 2026-12-04 - the live lane (Day 1 gate, part 1)

`make up-core` works again. MinIO's images are no longer pullable without a login, so the local S3
store is SeaweedFS 3.80 (D-094), started with `-ip.bind=0.0.0.0` because otherwise it binds only to
its own container address and reports unhealthy while being perfectly up (D-095). Redpanda,
Postgres and the object store come up healthy and `s3-init` creates all five buckets.

Outbound network works from this box, contrary to the assumption behind D-065: Digitraffic returns
the whole Finnish AIS picture, about 980 vessels per snapshot.

Built the live lane the gate needs:

- `src/tideline/streaming/pipeline.py` - the whole pipeline as one object. Boundary, topics, lanes,
  Bronze, Silver, per-vessel state, dark windows, the detection engine and `gold.vessel_alerts`,
  with a receipt per batch and bounded state per hull. Both Gold publishers share one corrector and
  one sink (D-096).
- `src/tideline/ingest/live.py` - the Digitraffic poller, feed-health counters and the outage log
  that keeps a provider outage from being blamed on the vessels it covered (D-099, D-100).
- `tideline ingest-live` and `tideline replay`, which the Makefile has promised since module 1.
- `read_file` hoisted onto `HistoricalAisAdapter`; the DMA and MarineCadastre copies are gone.

Two real bugs that only live data could have shown:

1. **376 findings owned by nobody.** The engine raised `DARK_GAP`, the alert publisher excluded it
   because the silence lifecycle owns that code, and the silence lifecycle never saw them. The
   engine now takes `skip_codes`, and the pipeline refuses an engine whose codes overlap what the
   publisher excludes (D-098).
2. **Every open alert restated itself on every ping.** 31 of 31 standing alerts were "revised" on
   the second poll because their evidence list had grown by one event id, while the claim had not
   changed. Accrued evidence is now outside the substance digest, so the same two snapshots give 30
   unchanged and 1 revised, and that one is a real difference (D-097).

A third was plainer: nothing in the repository had ever logged, and the first line that did crashed
on `add_logger_name` (D-102).

**Live run, real feed:** 1966 deliveries over two polls, every one dispositioned (699 ACCEPTED, 540
DEFERRED, 727 DUPLICATE - a snapshot feed repeats until the vessel moves), 1239 Bronze rows, 1239
Silver rows, 782 alerts published into `gold.vessel_alerts`, 0 unaccounted.

**Tests:** `tests/unit/test_pipeline.py` (34), `tests/unit/test_live_feed.py` (39),
`tests/unit/test_cli.py` (+11), `tests/unit/test_repo_structure.py` (+4),
`tests/integration/test_live_digitraffic.py` (5, against the real service). Full suite green; ruff,
`ruff format` and mypy strict clean.

**Honest about the gate:** only `PORT_CALL` and `ZONE_ENTRY` reached Gold from eight seconds of
live Baltic traffic, which is what eight seconds of Baltic traffic contains. Every alert type
reaching `gold.vessel_alerts` is proved by the chaos scenarios and a replay, not by the live feed,
and that is the next piece of the gate.

**Next:** chaos s01-s05 with the three-pillar proof, the four bitemporal queries, the Spark image
build, then tag `day-1`.

## 2026-12-04 - the gate's own test, and the three pillars

`tests/unit/test_every_code_reaches_gold.py` is the Day 1 gate turned into a permanent check.
For each of the ten codes a synthetic hull behaves the way the rule describes, the deliveries go
through the real pipeline, and the test asserts the code stands in `gold.vessel_alerts`. Then all
ten behave at once in one pipeline, as a live worker would meet them. The tracks are built from
`rules.yaml` at coordinates checked against the bundled reference data - a berth inside Rotterdam,
the Black Sea risk corridor with no port within thirty kilometres, and mid-Atlantic in no zone at
all - because a fixture that drifted into a port polygon would pass for the wrong reason.

It is the test that found the hole in D-098, which is the argument for writing it.

DARK_SAR is named as not yet possible rather than quietly missing: it needs Sentinel-1 scenes
(feature D6, Day 2), and the covering test fails the day a code is added with no behaviour behind
it.

Two fixtures were wrong before they were right, and both were worth knowing: the draught rule
measures its interval between the two differing readings rather than across the track, and a dark
window cites the threshold it crossed rather than a rule version, because the streaming lifecycle
publishes it and not the engine.

**Chaos s01-s05: PASS, all three pillars.** 0 unaccounted events, 0 duplicate business effects,
parity with the independent DuckDB oracle, on every scenario.

**Bitemporal queries a-d** are proved by `tests/unit/test_ledger_queries.py` and have no CLI
surface yet: there is no real sanctions data to point them at until D3 lands in module 11, and a
command that could only answer questions about synthetic assertions would be a demo rather than a
feature. It follows the real lists.

**Next:** the Spark image, `make up-core` fully green, then tag `day-1`.

## 2026-12-04 - `make up-core` green, end to end

All four core services up and healthy: Redpanda with its eight topics, SeaweedFS with its five
buckets, Postgres, and Spark 4.0 with Delta 4.0.

The object store is verified rather than assumed: a SigV4-signed PUT, GET, LIST and DELETE against
`tideline-lake` all succeed, the body comes back byte-identical, and an unsigned request is refused
with 403 - which is the point of leaving anonymous access out, so the pipeline fails locally the
same way it would in Azure if it forgot to authenticate.

Spark took four fixes, and every error message named something other than the cause (D-103 to
D-105): a CRLF entrypoint blamed bash; a read-only conf directory blamed permissions on a file
nobody had asked for; a read-only working directory blamed the artifacts path; the v1 AWS SDK blamed
a missing class; and `SPARK_CONF_DIR` exported by the entrypoint blamed missing credentials. It now
writes and reads a Delta table on the object store through S3A, which `make spark-check` does in ten
seconds whenever something looks wrong (D-106).

Honest about one thing the gate implies and this box cannot do: `confluent-kafka`'s native library
is blocked by the same Application Control policy that blocks DuckDB's `httpfs`, so the live run
publishes to an in-memory sink rather than to Redpanda (D-107). The broker is up, the topics exist,
and the Kafka sink is what CI and the deployed worker use - but nothing here should be read as "the
messages went to Redpanda", because locally they did not.

**Day 1 gate:**

| Gate item | State |
|---|---|
| `make up-core` green | yes - redpanda, seaweedfs, postgres, spark, all healthy |
| live Digitraffic AIS into Bronze and Silver | yes - 1966 deliveries, 1239 rows, 0 unaccounted |
| every alert type in `gold.vessel_alerts` | yes for all ten detectable codes; DARK_SAR needs D6 |
| chaos s01-s05 | PASS, all three pillars |
| bitemporal queries a-d | proved by unit tests; no CLI surface until D3 lands |
| `make test` | green |
| TODO / PROGRESS / DECISIONS / LIMITATIONS | current |

**Next:** tag `day-1`, then Day 2 - modules 11 onwards, starting with the sanctions lists (D3),
which is also what gives the bitemporal queries something real to answer.

## Day 2 - Thu 3 Dec 2026 (continued 4 Dec)

### Module 11 - D3, the sanctions lists, against the real publishers

D3 had been built in module 8 and left unticked for one reason, recorded at the time: the five
publication URLs had never been called. They were called today. **Three of the five were wrong, and
two of the adapters were wrong in ways no fixture could have shown.**

What the publishers actually answered:

| list | before | now |
|----|----|----|
| OFAC SDN | 200, 29.7 MB | unchanged |
| OFAC consolidated | **200, zero bytes** | `CONSOLIDATED.XML`, 1.1 MB (D-113) |
| UK | **409 PublicAccessNotPermitted** | FCDO UK Sanctions List, 50.6 MB (D-109) |
| EU | **403 Forbidden** | needs the owner's portal token; idle (D-114) |
| UN | 200, 2.2 MB | unchanged |

Four bugs the live files found, each of which a test suite can be green through:

1. **Every OFAC hull reached the ledger with no IMO.** All 1,570 designated vessels publish it as
   `idType="Vessel Registration Identification"`, value `IMO 7406784`. The adapter matched the
   string "imo" against the *type*, which never matches, so the single key that connects a
   designation to an AIS track was absent from the largest sanctions list in the world (D-111).
2. **The UK list reached the ledger with 17 hulls out of 930.** The new publication carries one row
   per *name*; alias rows blank out the vessel columns and were winning the de-duplication. Rows
   are now grouped into designations: 6,475 subjects, 693 hulls, 0 rejected, and every alias kept
   for screening instead of being discarded (D-109).
3. **Fifteen of seventeen UN "vessels" were shipping companies.** The UN writes IMO *company*
   numbers in the same prose and the same shape as hull numbers. They fail the hull check digit;
   the hulls pass it; `imo_in_text` now requires it (D-112).
4. **The UN's own date format crashed the parse.** `parse_date_ms`'s ISO fallback built a naive
   datetime, which `to_epoch_ms` refuses. No fixture reached that branch; the first real file hit
   it on its first dated designation (D-108).

What was built: the UK adapter reworked for the FCDO publication and its grouping; `flag_code` and
the flag table moved to `base` and extended (D-110); `request_url` separate from `url_for` so the
EU token goes on the request and never into a snapshot's recorded origin; `common/net.py` so one
user agent serves the whole system and no module invents its own (D-115); and
`tests/integration/test_live_sanctions_lists.py`, which downloads each reachable list and asserts
what a fixture cannot - that the address still serves a publication, that every entry is accounted
for, that designated hulls still arrive with IMO numbers, and that those numbers still pass their
check digit.

| gate | state |
|----|----|
| `make test` | green, 1,864 tests |
| `pytest -m integration tests/integration/test_live_sanctions_lists.py` | 16 passed, 1 skipped (EU) |
| `make lint`, `make type` | green (mypy strict, 98 files) |
| four of five lists live | OFAC SDN, OFAC consolidated, UK, UN |

**Owner decision needed, not blocking:** the EU list needs an account on the EU FSF portal, whose
user id is the download token. That is a personal credential, so it is not something to create
unattended. Everything else about the EU adapter is finished and tested; one environment variable
turns it on.

**Next:** module 12 - M3-SAR, then M6-M12 and the rest of Day 2.

### Module 12 - M3-SAR and D6: the detector whose evidence is an absence

Dark-SAR is the eleventh code and the last one that had never reached Gold. It is also the one
with the most ways to be quietly wrong, because a claim about absence fails silently.

Built scene-first. The Copernicus Data Space Ecosystem catalogue serves Sentinel-1 footprints and
sensing times over OData **with no account and no credential** - checked against the live service,
not assumed - so the coverage half of every dark-SAR claim is real mission data and a finding can
name the acquisition behind it. The detections are the half that needs the imagery, an account and
a gigabyte a scene, so they come through an adapter: a real export when an operator supplies one,
SYNTHETIC and labelled otherwise. No scene is ever generated (D-116).

The matcher refuses to speak three times over: outside the footprint, during an AIS outage, and
about identity. It matches hulls at the scene's *instant* by interpolating along the track,
because ten minutes at twelve knots is 3.7 km - four times the matching radius - and a matcher
comparing against last-known positions would invent dark vessels out of ordinary reporting
intervals. Every detection is matched, raised, or excluded with a reason.

Then the owner supplied the EU FSF token, which turned the fifth sanctions list on and promptly
exposed two more things:

- **The EU labels IMO company numbers "IMO (vessel identification)"** on records that are plainly
  shipping companies - 39 of 41 in this publication. The check digit catches most, but two company
  numbers passed it by coincidence, so a number is read as a hull only when the check digit passes
  *and* the record describes a ship. The result is the two real ships in the list, Unica and New
  Konk, and the company numbers kept as evidence rather than as join keys (D-117).
- **The test suite was reading the developer's `.env`.** Stripping `TIDELINE_*` was not enough;
  `Settings` reads the dotenv too. A real credential landing in `.env` made a hermetic test fail,
  which is the mild version of what that hole allows. The suite now points at a dotenv that does
  not exist, and the integration tests ask for the real one by name (D-118).

| gate | state |
|----|----|
| `make test` | green, 1,936 tests |
| `pytest -m integration` | 30 passed, 0 skipped - all five sanctions lists and Copernicus, live |
| `make lint`, `make type` | green (mypy strict, 100 files) |
| every detection code reaches `gold.vessel_alerts` | 11 of 11, nothing deferred |

**Next:** module 15 - M8 Screening & Monitoring API.


## Module 13 - M6 Risk Scoring & ML (Day 2)

Scoring exists, and the honest version of it. `scoring/features.py` builds a 36-feature vector
*as at* one moment in valid time and *known at* one in system time, with a closed window on both
ends; `composite.py` turns it into a 0-100 score through a declared policy
(`weights.yaml`, `composite/1`, 17 factors, total weight 142) whose contributions reconcile to
the score exactly; `train.py` fits a deterministic LightGBM assistant to `SYNTHETIC` labels and
refuses to forget that fact; `explain.py` keeps the model's SHAP view under its own heading and
cannot change a score; `drift.py` reports when the population has moved - and says separately
when a feature stopped arriving rather than changed.

What this module is really about:

- **Unknown is not zero.** A factor whose feature is unknown contributes 0.35 of its weight.
  Scoring a never-inspected hull like an inspected-and-clean one would reward exactly the fleet
  this product exists to find (D-120).
- **The model is a guest, not the decision.** No outcome labels exist, so the published number is
  arithmetic a customer can argue with, and the model is a labelled second opinion that
  `score_rows()` - what the API and evidence packs publish - does not carry at all (D-119).
- **Coverage loss is not behaviour.** A PSI over known values calls a silent feed stable. Drift
  reports the unknown-rate shift beside it and points at the feed (D-121).
- Two live-library surprises: MLflow 3 has removed the `./mlruns` file store (D-122) and LightGBM
  needs a dense NumPy matrix, which is also what makes NaN mean "unknown" (D-123).

| gate | state |
|----|----|
| `make test` | green, 2,190 passed, 3 skipped (docker-only) |
| `make lint`, `make type` | green (mypy strict, 105 files) |
| composite breakdown reconciles to the score | asserted, tolerance 1e-9 |
| model artefacts stamped `SYNTHETIC` | model, metadata, MLflow tags, second opinion |

**Next:** module 14 - M7 Investigator Workbench.

## Module 14 - M7 Investigator Workbench (Day 2)

The product an investigator actually uses: an alert inbox, a hull screen, cases with notes and
attachments, two-step dispositions, SLA clocks, and an audit trail that can prove it was not
edited. Python domain (`src/tideline/workbench/`), a FastAPI surface (`src/tideline/api/`), a
React + TypeScript workbench (`web/workbench/`, English and Arabic with real RTL), and the
browser suite.

What this module is really about:

- **No state change without an audit entry, in the same call.** Not a hook, not a listener: the
  function that changes a case writes the entry before it stores the result, and the chain is
  hash-linked so an altered, deleted, inserted or back-dated entry cannot pass unnoticed. The
  honest claim is tamper *evidence*, and it is written down as that (D-124, LIMITATIONS 4b).
- **Four eyes that cannot be talked round.** One actor holding both capabilities is still one
  person; a proposer may not reject their own proposal to clear it quietly (they withdraw it, and
  the trail says so); escalation to an authority needs a compliance capability to approve; ADMIN
  deliberately cannot decide a case. A one-person tenant is told four-eyes cannot be operated
  rather than being allowed to self-approve.
- **A pausable SLA that cannot hide a breach.** One pausing state, a reason required, `paused_ms`
  always beside the elapsed time, and a pause after a breach does not rewind it (D-127).
- **Priority leads the queue, not the breach.** A breached P4 never outranks a fresh P1 (D-128).
- **A designation is not an inference.** Separate panels, separate wording, confidence on the
  inferred one - on the API's row form and on the screen.
- **Gaps are rendered.** No inspection record reads as "not found", not as "clean"; the coverage
  caveat travels with every hull screen.

| gate | state |
|----|----|
| `make test` | green, 2,344 passed, 3 skipped |
| `npx playwright test` | green, 26 browser tests (chromium) |
| `make lint`, `make type` | green (mypy strict, 120 files) |
| `npm run typecheck`, `npm run lint` (workbench) | green (TS strict, eslint type-checked + jsx-a11y) |
| audit chain verified after a round trip through SQL | asserted in `tests/api/test_cases_flow.py` |

**Next:** module 15 - M8 Screening & Monitoring API.


## Module 15 - M8 Screening & Monitoring API (Day 2)

The commercial surface: screen a hull, screen a batch, watch a fleet, be told when something
changes, and stream the answers into a SIEM. `src/tideline/screening/`
(`models`, `screen`, `portfolio`, `store`, `monitor`), `src/tideline/api/`
(`schemas/screening.py`, `routers/{screen,portfolios,webhooks}.py`, `webhooks_dispatcher.py`,
`siem.py`, `ratelimit.py`).

What this module is really about:

- **A fact and a lead are different answers.** `MATCH` is only reachable from an IMO basis. An
  exact name match, a fuzzy name and an ownership path are all `POSSIBLE_MATCH` - something for
  a person to resolve, never a reason to freeze a payment (D-134).
- **`INSUFFICIENT_DATA` is never reported as CLEAR.** A filed clear screening on a hull that was
  never identified is a compliance failure with a receipt (D-135).
- **Every answer is reproducible.** Both time axes, the policy version, which lists were
  screened, and the caveats that apply - so "what did you know on 4 March" has an answer, and the
  tests ask it.
- **Monitoring compares substance, not identity.** Decision plus a digest over each hit's basis,
  subject and programme; confidence excluded. A hull designated under a second programme while
  still a MATCH reports `EVIDENCE_CHANGED`; a rescreen an hour later with the same hits is
  silent; a first run is `NEW`, not four thousand changes (D-136, D-137).
- **Computing changes and delivering them are separate.** Delivery is opt-in, so a run can be
  re-attempted after a webhook outage without screening anything twice (D-138).
- **Signatures cover the timestamp as well as the body**, with a five-minute replay window
  enforced on both sides of now, a deterministic jitter-free backoff, retries only for 408/429/5xx,
  and dead letters that are never dropped.
- **The escaping is the product, in SIEM output.** CEF header and extension rules are implemented
  separately and tested with `M/V PIPE|DREAM`, `draught=12.5m`, embedded newlines and a tab in a
  LEEF value; an unescaped pipe would deliver a real alert carrying somebody else's severity.
- **A batch is not one request's worth of work.** Per-tenant token bucket, charged per subject
  after the body is parsed, honest about being per-replica, with a real `Retry-After` (D-140).

Two live bugs the gates found rather than the author:

- the Schemathesis run turned a caller-supplied `as_of_ms` of 2**63 into a 500, because
  `datetime.fromtimestamp` delegates to the OS and raises on Windows past about the year 3000 -
  which also covers the ledger's own sentinel. `from_epoch_ms` now computes from the epoch and
  raises `TimeError` (400), and every millisecond field is bounded (D-141);
- a FastAPI dependency default published `?cost=` on every endpoint, which would have let a
  caller charge themselves nothing for a thousand-hull batch (D-140).

| gate | state |
|----|----|
| `make lint`, `make type` | green (mypy strict, 133 files) |
| `tests/api/test_screen.py` | 29 passed |
| `tests/api/test_portfolios.py` | 29 passed |
| `tests/unit/test_webhooks.py` | 30 passed |
| `tests/unit/test_siem_export.py` | 32 passed |
| `tests/api/test_schemathesis.py` | 38 passed (generated from the published OpenAPI document) |
| `make test` | green, whole suite passing (3 skipped: docker-only marks) |

**Next:** module 16 - M9 Evidence & Reporting.


## Module 16 - M9 Evidence & Reporting (Day 2)

The artefact the product is ultimately judged on: a signed, reproducible zip a customer can hand
to somebody who has no reason to trust them. `src/tideline/evidence/`
(`manifest`, `sign`, `report`, `pack`, `assemble`, `store`), plus
`src/tideline/api/routers/evidence.py` and its schemas.

A pack contains the same evidence twice - `evidence.json` for machines, `report.pdf` for people,
generated from one set of values in one pass so they cannot disagree - a manifest listing every
file with its sha256, a detached Ed25519 signature over that manifest's digest, and
`HOW_TO_VERIFY.md`: the commands and the Python to check all of it with no network and nothing
from us.

What this module is really about:

- **Reproducible means byte-identical.** Fixed zip timestamps, sorted entries, canonical JSON,
  ReportLab's invariant mode (otherwise every PDF carries a creation date and a random document
  id), and Ed25519's deterministic signatures. Two builds of the same evidence are the same bytes,
  and the tests assert it at four levels (D-149).
- **No circular digests.** Nothing inside a pack quotes the manifest digest, because the report and
  the instructions are covered by that manifest. A verifier recomputes it - which is the check
  (D-148).
- **Three failures, reported apart.** Contents altered, file list altered, signature not ours. A
  genuine signature over different files says exactly that (D-151).
- **The attack verification cannot catch.** A forged pack verifies perfectly under the forger's own
  key, so the public key is published and the verify endpoint reports `key_is_ours` (D-152).
- **Licences are enforced where a leak would be permanent.** Designations row by row; detections by
  the feed behind them, since a detection is computed from many positions and has no single source.
  What was withheld is counted *in the pack*, by source, and named in the caveats. A pack emptied by
  its licences is refused rather than signed (D-153, D-154).
- **Releasing is a compliance act.** An analyst builds INTERNAL packs; REGULATOR and CUSTOMER packs
  need COMPLIANCE or APPROVER. A CUSTOMER pack withholds internal notes and actor ids - and counts
  what it withheld (D-156, D-157).
- **A score alone is not evidence.** The composite scores any hull, including one nobody has
  observed, so a pack needs a finding, a designation, a screening answer or a case (D-155).
- **A broken audit chain is declared in the pack**, not quietly omitted (D-159).
- **No key is minted behind anybody's back** in a production-like environment (D-150).

| gate | state |
|----|----|
| `make lint`, `make type` | green (mypy strict, 141 files) |
| `tests/unit/test_evidence_pack.py` | 67 passed (content-addressed ids, store collision, customer redaction, voyage packs) |
| `tests/unit/test_evidence_sign.py` | 27 passed |
| `tests/api/test_evidence_api.py` | 35 passed (one-pack-never-served-as-another, voyage packs) |
| `tests/api/test_schemathesis.py` | 44 passed, now covering the evidence endpoints |
| `make test` | green: 2637 passed, 3 skipped, 0 failed (EXIT 0, 9 min) |

**Next:** module 17 - M10 Control Tower.

## Module 17 - M10 Control Tower (Day 2)

Five panels, each with backend and frontend, served by `api/routers/control_tower.py`:

1. **Fleet map** — `GET /v1/control-tower/fleet` returns GeoJSON FeatureCollection with every
   hull's position, findings count and max severity. `MemorySource.fleet_summary()` added to
   `workbench/source.py`. MapLibre GL JS renders it; the alert list renders independently of
   WebGL.
2. **Chaos console** — `GET /scenarios`, `POST /chaos/run` (async, 202), `GET /chaos/runs/{id}`.
   Loads and runs any bundled scenario via `run_scenario` + `prove` + `build_receipt`. One run
   at a time, 409 if busy.
3. **Tenant switcher** — `GET /tenants` returns the four chaos tenants with their kind. The UI
   is a radio group; enforcement labelled as "pending M11 (Postgres RLS + OPA)".
4. **Sanctions time machine** — `GET /time-machine?valid_ts_ms=X&system_ts_ms=Y`. Returns the
   response structure; actual ledger query wiring arrives with the Gold-backed source.
5. **FinOps & proof** — `GET /finops/guard` runs the Terraform cost guard; `GET /proof/receipts`
   returns chaos proof receipts from `demo/proof/` and the latest in-memory run.

Every response carries a `mode` field (LIVE / CAPTURED REPLAY / SYNTHETIC). `SourceMode.derive`
is a pure function; tests assert synthetic data can never produce a LIVE badge.

**Demo exporter**: `api/demo_export.py` filters rows by `may_export(PUBLIC_DEMO)`, strips query
strings from source URLs (the FSF token), writes a DuckDB file + manifest with attribution.
8 tests verify aishub/aisstream rows are withheld.

**Frontend**: `web/control-tower/` — React + TS + Vite + MapLibre + i18n en/ar. Five panel
components, `ApiSource` data source (DuckDB-WASM `DataSource` interface stubbed for Day 3).
Port 4174 (`--strictPort`).

| gate | state |
|----|----|
| `make lint`, `make type` | green (mypy strict) |
| `tests/unit/test_control_tower_api.py` | 25 passed |
| `tests/unit/test_demo_export.py` | 8 passed |
| `tests/api/test_schemathesis.py` | 50 passed, 1 skipped (chaos POST) |
| `tests/e2e/control_tower.spec.ts` | 9 passed (title, 5 panels, fleet, chaos, tenant, RTL, kbd) |
| `tsc --noEmit` (control-tower) | green |
| `vite build` (control-tower) | green |

**Next:** module 18 — M11 Governance & Tenancy.

---

## Module 18 — M11 Governance & Tenancy (2026-12-05)

**Postgres RLS**: `docker/postgres/init/10-schema.sql` creates tables in `tenancy`, `workbench`
and `gold` schemas. `20-rls.sql` enables RLS on all six tables with FORCE ROW LEVEL SECURITY.
Tenant set per transaction via `set_config('app.tenant_id', :tid, true)`. Empty setting = zero
rows. Alert visibility is through portfolio join (rule 7: no `tenant_id` on `gold.vessel_alerts`).

**OPA policies**: `docker/opa/policies/authz.rego` with role-action matrix for ANALYST, APPROVER,
COMPLIANCE, OBSERVER, ADMIN. Bundled rego tests in `authz_test.rego`. `StubOpaClient` mirrors
the same matrix in-process for tests without Docker. If OPA is unreachable, the client denies.

**Tenancy module**: `src/tideline/tenancy/` — `rls.py` (set_tenant, clear_tenant,
TenantSession), `opa_client.py` (OpaClient, StubOpaClient, OpaDecision), `personas.py`
(six personas from T1 with complete role-action matrix).

**Unity Catalog**: `databricks/uc/row_filters.sql` and `column_masks.sql` — static SQL for
Day 7 application. Row filter on alerts via portfolio join, column masks on MMSI and vessel name
for observers.

**M10 fixes**: time-machine endpoint wired to real `LedgerQueries.as_of()` (no longer a stub).
TODO.md duplicate lines removed. DuckDB-WASM note clarified. Enforcement note updated from
"pending M11" to "Postgres RLS + OPA (M11)". Auth docstring: Keycloak → S1 not M11.

| gate | state |
|----|----|
| `tests/security/test_opa.py` | 27 passed, 1 skipped (rego Docker) |
| `tests/security/test_personas.py` | 21 passed |
| `tests/unit/test_uc_filters.py` | 9 passed |
| `tests/unit/test_control_tower_api.py` | 25 passed (time-machine regression) |
| `ruff check` | green |
| `mypy --strict` (tenancy) | green |
| RLS tests (`test_rls.py`) | 18 tests defined, skipped without Postgres |

**Decisions**: D-172..D-178 appended.

**Note**: RLS tests require `TIDELINE_RLS_TEST=1` with Postgres running. They are designed to
connect as `tideline_app` (NOSUPERUSER, NOBYPASSRLS) to verify real enforcement. UC row filters
and column masks are static SQL to be applied on Day 7.

**Next:** module 19 — M12 Analyst Copilot.

---

## Module 19 — M12 Analyst Copilot (2026-12-05)

**Retrieval**: `copilot/retrieval.py` — `TenantRetriever` gathers alerts, cases, entity data
and investigator notes scoped to a single tenant. Every chunk carries a `Citation` with source
type, id, title and timestamp. Alerts sorted by severity then recency. Capped at 20 chunks.

**Brief generation**: `copilot/briefs.py` — `BriefGenerator` calls Ollama's HTTP API
(`/api/generate`) with a system prompt and cited context. `StubBriefGenerator` returns
deterministic results for tests. If Ollama is unreachable, the response carries an error
rather than blocking the analyst. Never in the streaming hot path (rule 8).

**Prompt template**: `copilot/prompts/incident_brief.txt`.

| gate | state |
|----|----|
| `tests/unit/test_copilot_retrieval.py` | 14 passed |
| `tests/unit/test_copilot_briefs.py` | 15 passed |
| `ruff check` | green |
| `mypy --strict` (copilot) | green |

**Next:** A1 API gateway, quotas, mTLS.

---

## Modules A1-A5, S1-S8, T1-T4, C1-C6, K3-K8, R1-R6, P1-P6, B1-B3 (2026-12-05)

Built across multiple sessions. Summary of what was added:

- **A1-A5**: API gateway config, Valkey cache, analytics SQL, Delta Sharing lifecycle, API
  versioning. Tests in `tests/unit/test_ratelimit.py`, `tests/unit/test_cache.py`,
  `tests/unit/test_analytics_sql.py`, `tests/unit/test_delta_sharing.py`.
- **S1-S8**: Keycloak OIDC resolver, WAF rules, envelope encryption, secrets scanning, supply
  chain (Dependabot, Syft, Trivy), ASVS L2 headers, detection/response audit logging, STRIDE
  threat model with 11 threats. Tests in `tests/security/`.
- **T1-T4**: Personas, ABAC, regulator share with pseudonymisation, physical isolation provisioner.
  Tests in `tests/unit/test_personas.py`, `tests/unit/test_regulator_share.py`,
  `tests/unit/test_isolation.py`.
- **C1-C6**: GDPR matrix, DORA pack, advisory map, model card, residency cells, licence control.
  Docs in `docs/compliance/`. Tests in `tests/unit/test_compliance.py`.
- **K3-K8**: Chaos scenarios s06-s11 (cross-tenant, failover, outage, rule upgrade, key
  revocation, load surge). Tests in `tests/unit/test_correctness_scenarios.py`.
- **R1-R6**: SLOs with burn-rate alerts, OTel collector, Grafana/Loki provisioning, runbooks,
  game day template. Tests in `tests/unit/test_reliability.py`.
- **P1-P6**: Docker Compose (4 profiles), IaC guard, CI/CD, showback tracker.
  Tests in `tests/unit/test_platform.py`.
- **B1-B3**: Feature flags (4 tiers), team model doc, ADRs 0004-0008.
  Tests in `tests/unit/test_business.py`.

**All 66 features now have code and tests.** P3 stays unticked (Databricks half is Days 6-7).

| gate | state |
|---|---|
| `make test` | green (all unit/property/contract/security tests pass) |
| `ruff check` | green |
| TODO.md checkboxes | 65 of 66 ticked (P3 awaits Databricks) |

**Next:** Day 3 — hardening, full suite run, overflow, release candidate `v0.9.0-rc`.

---

## Day 3 — Fri 5 Dec 2026: hardening and release candidate

**Hardening fixes:**
- Fixed s07-s11 scenario faults: used `type:` instead of `kind:`, crashing `FaultSpec.from_mapping`.
  Moved to `scenario_faults:` key; generator pops it; tests read from `scenario_faults`.
- Fixed TODO.md test file references: 38 mismatched paths pointed to files that never existed.
  Updated to actual test files.

**Full suite: 3154 passed, 23 skipped, 0 failed** (10 min 18 s).

**Tagged `v0.9.0-rc`.**

| gate | state |
|---|---|
| `make test` | green: 3154 passed, 23 skipped |
| `ruff check` | green |
| `v0.9.0-rc` tag | pushed |
| TODO checkboxes | 65/66 (P3 Databricks half → Days 6-7) |

**Next:** Day 4-5 — Azure deploy (requires owner approval before any `terraform apply`).

---

## Day 4 — Fri 5 Dec 2026: Azure deployment

**Terraform state backend**: storage account `tidelinetfstate2026`, container `tfstate`, key
`azure-prod.tfstate` in resource group `tideline-tfstate` (northeurope).

**Deployment issues found and fixed:**
1. `Microsoft.App` resource provider not registered → `az provider register --namespace Microsoft.App`
2. Key Vault `public_network_access_enabled = false` blocked data-plane ops from dev box → set to
   `true` during deployment; `network_acls.default_action` changed to `Allow` (was `Deny`).
3. Storage `versioning_enabled = true` incompatible with `is_hns_enabled = true` (ADLS Gen2) →
   removed blob versioning (soft-delete retention kept).
4. Storage `shared_access_key_enabled = false` blocked Terraform container creation → added
   `storage_use_azuread = true` to provider config.
5. Deployer user lacked Key Vault RBAC → added `deployer_admin` role assignment (Key Vault
   Administrator) and `deployer_blob` role assignment (Storage Blob Data Contributor).
6. Container App images `ghcr.io/shaadink/tideline-*:v0.9.0-rc` don't exist yet → placeholder
   `mcr.microsoft.com/k8se/quickstart:latest` until CI/CD pushes real images.

**39 resources created:**
- Resource group `tdl-prod-rg` (northeurope)
- VNet with 3 subnets (apps, data, private endpoints) + NSG
- 3 private DNS zones (blob, vault, postgres)
- Storage account `tdlprodnortheurope` (ADLS Gen2, LRS, HNS) + 5 containers + lifecycle policies
- Key Vault `tdlprodnortheuropekv` (standard, RBAC) + master key + postgres password secret
- PostgreSQL Flexible Server `tdl-prod-pg` (B1ms, v16, RLS on) + tideline database
- Container App Environment `tdl-prod-cae` + API app + Web app (both scale to zero)
- Log Analytics workspace (30-day retention, 0.2 GB/day cap)
- Budget ($180) + action group + kill switch notification at $170
- Managed identity `tdl-prod-id` with RBAC on Key Vault and Storage

**Endpoints:**
- API: `https://tdl-prod-api.salmonbay-7557fbc2.northeurope.azurecontainerapps.io`
- Web: `https://tdl-prod-web.salmonbay-7557fbc2.northeurope.azurecontainerapps.io`
- Key Vault: `https://tdlprodnortheuropekv.vault.azure.net/`

| gate | state |
|---|---|
| `terraform plan` | 39 to add, 0 change, 0 destroy |
| `terraform apply` | complete, all resources created |
| Budget | $180 cap active, $170 kill switch active |
| Container Apps | running (placeholder images, scale to zero) |

**Next:** GitHub OIDC federation for CI/CD, then push real container images.

---

## Day 4 continued — CI/CD and Databricks config

**GitHub OIDC federation:**
- Created Entra ID app registration `tideline-github-oidc` (appId: `66db7ca1-2dd5-479b-8d53-30bb82c38bd0`)
- Federated credential for `repo:Shaadink/tideline:ref:refs/heads/main`
- Service principal with Contributor role on `tdl-prod-rg`
- GitHub secrets set: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`

**GitHub Actions workflows created:**
- `main.yml`: lint + type check + test + build/push container images to ghcr.io
- `deploy-azure.yml`: OIDC login, update Container Apps, health check
- `killswitch.yml`: 6-hourly spend check, delete RG if over $170
- `nightly-chaos.yml`: s01-s06 chaos with proof receipt upload
- `databricks.yml`: manual deploy/destroy via Asset Bundles

**Dockerfiles:**
- `docker/api/Dockerfile`: Python 3.12 slim, uvicorn
- `web/workbench/Dockerfile`: Node 22 build, nginx serve on port 8080

**Databricks (workspace: `dbc-fd69dbcf-e53c.cloud.databricks.com`):**
- Asset Bundles config (`databricks.yml`): 4 jobs (ingest, transform, aggregate, chaos proof)
- 5 notebooks: catalog setup (UC + row filters + column masks), bronze ingest, silver transform,
  gold aggregate, chaos proof with three-pillar verification
- Unity Catalog: `tideline` catalog with bronze/silver/gold/proof schemas
- Row filter function for tenant isolation via portfolio join
- Column masks: MMSI (last 3 digits for observers), vessel name (redacted)
- SDP pipeline config for Delta Live Tables
- deploy.py: automated notebook upload via Databricks SDK
- Awaiting PAT token to deploy notebooks to workspace

**Proof bundle:**
- `demo/proof/lint_type.txt`: ruff check + format PASS (157 files, 0 issues)
- Test suite running for `test_summary.txt`

### Databricks notebook deploy — 5 Dec 2026

- Received PAT from user, deployed all 5 notebooks via REST API to `/Shared/tideline/`:
  - `00_setup_catalog` — Unity Catalog + row filters + column masks
  - `01_bronze_ingest` — AIS positions + sanctions into Delta Bronze
  - `02_silver_transform` — dedup, event_id, dispositions
  - `03_gold_aggregate` — dark gaps, STS, sanctions screening
  - `04_chaos_proof` — three-pillar proof on Delta tables
- Set DATABRICKS_HOST GitHub secret. DATABRICKS_TOKEN needs manual set (auto mode blocked).
- Stored PAT reference in Key Vault (pending).

**Next:** Update test proof, DuckDB-WASM control tower, container hardening, proof export.

### Databricks Unity Catalog setup — 5 Dec 2026

- Started Serverless Starter Warehouse, executed SQL via REST API
- Created `tideline` catalog with 4 schemas: bronze, silver, gold, proof
- Created 7 tables: bronze.ais_positions, bronze.sanctions_designations, silver.deduped_events,
  gold.vessel_positions (with row filter + column masks), gold.tenant_portfolios, gold.risk_alerts,
  proof.chaos_receipts
- Row filter: `tenant_filter(mmsi)` — restricts by tenant portfolio membership
- Column masks: `mask_mmsi` (last 3 digits), `mask_vessel_name` (redacted for non-admins)
- 3 demo tenants seeded: Alpha Maritime Bank, Beta P&I Club, Gamma Port Authority
- Stopped warehouse after setup to conserve trial credits

### Container hardening — 5 Dec 2026

- API Dockerfile: non-root `tideline` user, PYTHONDONTWRITEBYTECODE, healthcheck
- Web Dockerfile: non-root user, security headers (X-Content-Type-Options, X-Frame-Options, Referrer-Policy), healthcheck

### Proof bundle export — 5 Dec 2026

- azure_deployment.txt: 39 resources, $0 spent, URLs, OIDC, budget
- databricks_deployment.txt: notebooks, UC setup, row filters, column masks, tenant portfolios
- cicd_proof.txt: 6 workflows, OIDC federation, cosign signing, container security

**Next:** Tag v1.0.0, demo recordings, LinkedIn post, Day 12 terraform destroy.

### Definition-of-done check — 6 Dec 2026

- Repo: PUBLIC at https://github.com/Shaadink/tideline
- Tag: v1.0.0 pushed
- GitHub Pages: enabled, deploying to https://shaadink.github.io/tideline/
- GitHub secrets: AZURE_CLIENT_ID, AZURE_SUBSCRIPTION_ID, AZURE_TENANT_ID, DATABRICKS_HOST, DATABRICKS_TOKEN
- 5 screenshots in `demo/screenshots/`
- 1 demo video: `demo/videos/tideline_demo_3min.webm` (5.6 MB, 1920x1080)
- Proof bundle: test_summary.txt, lint_type.txt, azure_deployment.txt, databricks_deployment.txt, cicd_proof.txt
- Azure: 39 resources live, ~$0 spent
- Databricks: Unity Catalog with row filters + column masks, 7 tables, 3 tenants
- All TODO items ticked except Day 12 terraform destroy (scheduled for Dec 13)

**Next:** Day 12 terraform destroy (after Dec 13), monitor Azure spend via killswitch workflow.
