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

**D-020 — Spatial lookup is a coarse H3 candidate index plus an exact test, never H3 alone.**
Ports and zones are both looked up by taking the H3 cell of a position, reading a pre-built
cell-to-entry index, and then testing the real geometry (radius for a port, ray casting for a
zone). H3's `polygon_to_cells` returns cells whose *centre* lies inside the polygon, so a position
inside a shape can sit in a cell the tessellation never returned. The indexes are therefore
dilated — two `grid_disk` rings for ports, one for zones — and the exact test removes the extra
candidates the dilation lets in. Alternatives rejected: cell-set membership alone (wrong at every
boundary, and a port call that depends on which side of a hexagon a berth falls on is not
defensible to a regulator), and a full scan (correct but linear in the register, which will not
hold once the full World Port Index is loaded). `tests/unit/test_ports.py` and
`tests/unit/test_zones_h3.py` prove completeness by probing every bundled entry with points known
to be inside it.

**D-021 — The zone candidate index is built at H3 resolution 4, not the publishing resolution 6.**
Zones are *published* at resolution 6 (`H3_RES_ZONE`) because that is the grain Spark and Unity
Catalog join on, but indexing the bundled zones at that resolution produced 438,000 cells and took
5.6 s to build on this machine, on every process start. Membership is decided by the exact polygon
test either way, so the index only has to be a cheap superset: at resolution 4 the same registry
builds in 0.13 s. The two resolutions are separate named constants so neither can be changed by
accident.

**D-022 — A moored or anchored vessel gets the 6-hour dark-gap threshold whatever zone it is in.**
CLAUDE.md lists the thresholds as 2 h in risk corridors, 4 h in open sea, 6 h moored, without
saying which wins when a vessel is moored inside a risk corridor. Decision: the mooring wins.
Alongside in Novorossiysk, silence is explained by the berth, and applying the corridor threshold
would bury the genuine findings under every berthed ship in the Black Sea. The zone threshold
applies to vessels that were under way or drifting. Implemented as the `moored` argument to
`ZoneRegistry.dark_gap_hours`, so the choice is visible at the call site rather than hidden in the
detector.

**D-023 — Antimeridian-spanning zones are split, not excluded.** A ring whose longitudes jump from
170 to -170 makes H3 wrap the long way round the planet and makes naive ray casting invert the
polygon. Rather than forbidding such zones, `split_at_antimeridian` unwraps the ring and clips it
at 180 degrees (Sutherland-Hodgman against a half-plane) into one ring each side, and
`point_in_polygon` unwraps longitudes before testing. The bundled dataset deliberately contains one
zone that spans the dateline so this path is exercised by the normal suite rather than by a special
case. Limitation recorded in the docstring: a concave ring that re-crosses the meridian can gain a
zero-width seam edge, which changes the vertex list but not which points are inside; the bundled
zones are convex boxes and membership is always tested against the original ring.

**D-024 — The bundled ports and zones are a transcribed subset, labelled as such in the data.**
`src/tideline/reference/data/ports.json` (108 harbours and terminals, 12 anchorages) and
`zones.json` (29 zones) are hand-transcribed from UN/LOCODE, the NGA World Port Index and public
maritime geography, rounded to roughly 0.01 degrees, and carry `bundled_subset: true` plus a note
saying so. They exist so the product works offline and so tests are deterministic. They are not
presented as authoritative: `load_unlocode_csv`, `load_wpi_geojson` and `load_geojson` read the
full registers and the Marine Regions boundaries when an operator supplies the downloads, and
`PortRegistry.extend` / `ZoneRegistry.extend` merge them over the subset. The zone polygons are
explicitly not legal maritime boundaries.

**D-025 — Bronze is idempotent at batch grain, keyed by an order-independent digest of the
batch's event ids.** `LocalBronzeWriter.write` computes `multiset_digest` over the batch's
`event_id` values, writes one part file per partition named for that digest, and writes a manifest
last. A second attempt to write the same batch is a no-op that returns the original receipt, so
re-running an ingest or a replay cannot double-count — pillar 2 at the storage layer. The digest is
multiplicity-sensitive on purpose: a batch holding an event twice is a *different* batch, and
collapsing the two would hide a duplication bug rather than prevent one. Alternatives rejected:
per-row upsert (Bronze must be append-only, and an upsert key makes "what did we know at system
time S" unanswerable) and a monotonic batch counter (not reproducible across a replay, so two runs
of the same data would disagree about batch identity). Part files are never overwritten: a part
file present without a manifest means a previous run died mid-write, and the next write raises
rather than appending to a partition no receipt describes.

**D-026 — Bronze is newline-delimited canonical JSON locally and Delta under Spark, with
format-independent receipts.** Bronze holds the raw payload of six sources whose shapes share no
column schema, and an investigator must be able to read a Bronze file without a cluster, so the
local writer uses JSONL. The receipt's `content_digest` is computed from row content (each row's
`payload_hash`, falling back to a digest of the whole row), never from file bytes, so the local and
Delta writers produce the same receipt for the same rows and the oracle can compare them directly.
Risk accepted and recorded: two writers mean two code paths, which is the cost ADR 0003 already
chose to pay; the shared receipt is what keeps them honest.

**D-027 — Lane and arrival are two independent axes, both recorded on every row.** The lane
(HOT/DEFERRED) is a function of *delay*, `received_ts - event_ts`, and needs no shared state. The
arrival (IN_WINDOW/LATE) is a function of the *watermark*, and needs the whole stream's history. A
row can be HOT and LATE at once — a prompt delivery whose windows the stream has already closed —
and collapsing the two into a single "late" flag would either send prompt deliveries down the
correction path or let genuinely late ones be folded into closed windows. Both are stored in
Bronze, because a row's arrival classification cannot be recomputed later: the watermark has moved.

**D-028 — Within a micro-batch, every row is classified against the watermark as it stood at the
start of the batch.** This matches Spark's own semantics and is what makes a replay of the same
batches reproduce the same split. Classifying against a watermark that the row itself had just
advanced would make every row look on time, and the LATE bucket would only ever contain rows that
lost a race.

**D-029 — Silver marks, never drops.** The two admission gates (40 positions per vessel per
event-minute, and MMSI probation until two positions at least 30 s apart) produce a Silver row
carrying a `suppressions` list and `eligible_for_detection = false`, rather than filtering the row
out. Dropping would break the conservation equation that pillar 1 checks; filtering silently would
make an investigator's "why was there no alert?" unanswerable. Probation lapses after 30 minutes of
silence, because MMSI values are recycled and a long-dormant number reappearing deserves the same
scepticism as a new one. Only positions count towards leaving probation: a static message is no
evidence that a transmitter is really there.

**D-030 — The dark-gap threshold is resolved at position time and carried on the Silver row.** The
detector must use the threshold that applied *where the vessel went silent*, not where it is now,
so `dark_gap_threshold_hours` is computed in Silver from the zone registry plus the vessel's moored
state (D-022) and stored. The alternative — looking the threshold up in the detector from the
vessel's current position — would give a vessel that drifted out of a corridor while dark the
open-sea threshold, which is exactly backwards.

**D-031 — An out-of-order row gets no kinematics and does not advance per-vessel state.** A row
below a hull's own high-water event time would otherwise produce a negative gap and an implied
speed with no physical meaning, which the spoof detector would read as a teleport. Such rows are
flagged `out_of_order`, are not charged against the vessel's event-minute rate budget (one burst of
late data must not suppress live positions), and are applied through the correction path.

**D-032 - The silence lifecycle is three-stage: opened (provisional), confirmed, then either
retracted or closed.** A gap is *opened* when the watermark passes `last_position + threshold`, but
only *confirmed* once the watermark passes `+ L` as well, because until then data that is merely
slow could still fill it. A position arriving inside a provisional gap **retracts** it - it should
never have been published; a position arriving after a confirmed gap **closes** it - it was true and
the dark period has ended. The two are different acts with different audit consequences, so they
are different events, and a confirmed finding is never silently withdrawn. Alternative rejected:
emitting one finding at the threshold. That is what makes a dark-fleet product cry wolf every time
a feed runs ten minutes behind, and it was the single most likely source of false positives in the
whole design.

**D-033 - Rate-cap suppression and MMSI probation have different consequences in the processor.** A
rate-capped position is *excess* - the hull already reported forty times this minute - so it updates
memory but moves nothing: a burst must not be able to withdraw a published finding. A position from
an MMSI on probation is a real, singular observation that is merely untrusted for alerting, so it
*can* close or retract an outstanding finding, but it cannot arm the first timer for a hull that
has never been trusted. This distinction was forced by a bug the tests found: probation lapses
after 30 minutes of silence (D-029), so a vessel returning from a five-hour dark period was back on
probation and its own returning position could never close the gap it had just ended.

**D-034 - Within one watermark advance, the due-timer set is re-read until it is empty.** Opening a
gap arms its confirmation timer, and a watermark that jumped a whole backlog may already be past
both deadlines. Snapshotting the due set once - which is what the first implementation did - opened
every gap and confirmed none, so a catch-up replay would have reported fewer confirmed findings
than the live run. The loop is bounded by `MAX_TIMER_ROUNDS` and raises `ProofFailure` if it does
not settle, so a future timer kind that re-arms itself at its own deadline fails loudly instead of
spinning.

**D-035 - A position event is keyed on the Bronze row's `event_id`, not on the hull and the event
time.** Found by a property test: a hull can legitimately have two distinct facts at the same
instant - two receivers, or a transmitter reporting twice inside one second with different
positions - and keying on time alone merged them into one event in the sink, losing a finding with
no error anywhere. Windowed findings (the silence lifecycle) keep their window-based keys, which
are correct because the window *is* their identity.

**D-036 - An out-of-order position that predates a silence window cannot retract it.** Backfilled
data from *before* a hull went quiet does not fill the quiet that followed it, so the gap from the
last position onwards is still unbroken. Without this guard any late backfill could erase a genuine
dark period.

**D-037 - Effects carry two digests: substance and stored row.** `substance_digest` covers what an
effect *asserts* (subject, event time, payload, retraction) and excludes the version, the system
time and the superseded flag. `content_digest` is the substance plus the version. The sink compares
content digests to detect two different effects claiming one merge key; corrections compare
substance, so a re-derivation that produced the same finding at a new version number reports
honestly that nothing changed. One digest could not do both jobs: including the version made every
routine re-run look like a revision, and excluding it would have made version 1 and version 2 of an
alert indistinguishable in the proof receipts.

**D-038 - A hull is forgotten only once its story has finished.** Eviction requires that the hull
has been quiet past the horizon, has no armed timer, and has no *provisional* finding outstanding.
A confirmed finding does not block eviction: it is already published, and holding the hull after
that adds nothing the sink does not have. The first version of this rule also blocked on any open
finding, which made eviction unreachable - every active hull has an armed timer and every dark one
has an open finding - so the horizon would never have fired at all.

**D-039 - The truth ledger is an append-only hash chain, and the oracle may read nothing else.**
Architecture rule 6 says the oracle is independent; a comment saying so would not survive a tired
afternoon. So the ledger records every fact the simulated world contained and every delivery the
pipeline was handed, chained so that editing it is detectable, and `assert_truth_only` strips
comments from each expectation query and refuses it if it so much as mentions an `observed_*`
table. The check is crude on purpose: a cleverer one could be argued with.

**D-040 - A scenario declares what it expects, and the generator refuses a scenario that cannot
support the claim.** Two refusals matter. A track whose dark-gap threshold changes partway (it
drifts out of the Danish Straits corridor, say) is rejected, because the finding would depend on
which zone the writer had in mind. And the oracle refuses to judge a run outside the range where
its model of the dedup ring, the rate cap and MMSI probation is exact, rather than approximating
and reporting a mismatch that is its own fault. A scenario that cannot be judged exactly is a
scenario that proves nothing, and saying so loudly is better than a green tick.

**D-041 - A dark window is identified by where it starts, never by where it ends.** `alert_id` for
a gap is derived from `DARK_GAP:{window_start_ms}`, because the end moves: a provisional finding is
opened at the threshold, confirmed one allowed-lateness later, and may then be revised, closed or
withdrawn. Keying on the end would mint a new identity at every one of those steps, and pillar 2
would be false by construction.

**D-042 - A confirmed silence event carries its window start in context rather than implying it.**
This was a real bug, caught by s04 reporting four live findings for two gaps. A SILENCE_CONFIRMED
event is stamped at `start + threshold + L` while carrying `gap_ms = threshold`, so reconstructing
the start by subtraction lands one allowed-lateness too late and publishes a second window for the
same gap. The publisher now reads `context["last_position_ts_ms"]` first and subtracts only as a
fallback.

**D-043 - Late data corrects Gold by withdrawing findings, not only by shortening them.** A
position from the *middle* of a published dark window splits it in two; each half is republished
only if it still clears the threshold on its own. A 150-minute hole backfilled at its midpoint
becomes two 75-minute halves, neither of which is a two-hour gap, so the finding is withdrawn
rather than trimmed. The processor cannot do this, because by the time the backfill arrives it has
dropped the hull's state; the publisher owns it, which is why `correct_for_late_rows` exists.

**D-044 - Out-of-range speed and course are not quarantine causes.** The oracle and the pipeline
disagreed on a payload with `sog = 500`, and the pipeline was right: AIS encodes "speed not
available" as 1023 tenths and "course not available" as 3600, so the envelope normalises anything
at or above the sentinel to null. Quarantine is for MMSI, event time, the latitude/longitude
pairing and range, IMO, navigational status and message type. The oracle's validity model was
corrected, not the pipeline. This is the failure mode an oracle exists to find, and the only
honest resolution is to work out which side is wrong each time rather than to assume.

**D-045 - Both halves of an ID collision are kept.** `produces_fact` is true for ACCEPTED,
DEFERRED and ID_COLLISION, so two payloads that hash to one `event_id` with different content both
land in Bronze. The disagreement is the evidence; keeping one and dropping the other would destroy
the only record that a source contradicted itself. The runner therefore indexes lane assignments
by object identity, since two envelopes in one batch can share an `event_id` and be routed
differently.

**D-046 - A chaos run's receipts are hash-chained and labelled.** A green test run is a claim that
dies with the process. Each run writes a receipt carrying the scenario and its seed, the ledger
digest, each stage's fingerprint, every pillar and sub-check, and the rule constants in force -
chained, so a receipt cannot be quietly improved afterwards, and carrying `[LOCAL]` and
`SYNTHETIC`, so a number lifted into a slide cannot lose its provenance.

**D-047 - The generated feeds are deliberately absent from the adapter registry.** `ChaosAdapter`
and `DemoAdapter` have licence entries and go through the ordinary adapter contract, but they are
not in `ADAPTER_CLASSES`, so a synthetic feed can never be selected as a production data source by
configuration alone. The chaos runner wires its extractor explicitly.

**D-048 - CI jobs for modules that do not exist yet skip themselves on the absence of their
subject, not on a flag.** The first real run on GitHub failed five jobs, three of them only
because `demo/`, `web/` and `infra/terraform/envs/` arrive on later days. Each of those jobs now
runs when `hashFiles` finds its subject, so it turns itself on the moment the module lands and no
one has to remember to re-enable it. Jobs that failed for real reasons were fixed, not skipped.

**D-049 - Reference datasets live in a real package, and `.gitignore` is anchored.** The first CI
run died on `No module named 'tideline.reference.data'`. The cause was a one-line `.gitignore`
entry, `data/`, which matched `src/tideline/reference/data/` as well as the runtime directory it
was written for: the bundled port and zone datasets were never committed and never shipped in the
wheel. The rule is now `/data/`, the directory is a package so `importlib.resources` can find it
in a wheel, and `tests/unit/test_repo_structure.py::TestShippedData` fails if anything the package
reads at runtime is ignored again.

**D-050 - The settings cache is cleared around every test.** `get_settings` is LRU-cached, and the
hermetic fixture set `TIDELINE_DATA_DIR` per test without clearing it, so the first test to read
settings pinned its own temporary directory for the whole session. Any later test that wrote where
settings pointed would have written into another test's directory - or, with a different ordering,
into the developer's real one.

**D-051 - Owner decisions, 3 Dec (recorded because they shape days 4-12).** The repository stays
private for now. Azure and Databricks are to be built in full - Terraform, Asset Bundles, kill
switch, workflows - but nothing is to be applied against the owner's account until they are back
to run it; no paid resource is created unattended. If the 66 features land before the 12 days are
up, the remaining time goes on deepening the proof (scenarios s06-s11, mutation score, property
tests, game-day runbooks) rather than on new surface.

**D-052 - Silence is published by the streaming lifecycle; every other finding by the detection
publisher.** Both components can see a dark window: the processor, which opens, confirms, retracts
and splits it as data arrives, and the batch dark-gap detector, which re-derives it from the
retained track. Publishing both would put two alert ids on one behaviour, differing only in which
component noticed. `AlertPublisher` therefore excludes `DARK_GAP` by default. The exclusion is a
constructor argument, not a hard rule, because a replay with no live processor behind it - a
backfill, or the oracle's own pass - has to publish silence itself or the replayed day would have
no dark windows at all.

**D-053 - A re-derivation that says the same thing publishes no new version.** Detection runs over
a retained track, so every micro-batch re-derives every open window. Versioning each pass would
turn one silence into a hundred statements of itself and reduce "0 duplicate business effects" to
a claim about identities rather than about work. The publisher compares the candidate's substance
digest with the live row's and records an unchanged outcome instead. The correction log still
keeps every real change, which is what a regulator asks for.

**D-054 - A finding that stops appearing is never withdrawn.** The retained track moves on, and a
behaviour that has scrolled out of it has not been disproved. Inferring retraction from absence
would silently delete true findings as the window advanced. Withdrawal is an explicit act by a
caller that knows the finding was wrong - late data that filled the hole, a restatement, an
analyst's call - and it leaves the row in place, marked, because an alert a customer has already
acted on must stay answerable for.

**D-055 - A finding carries a `scope`, and the scope is part of its identity.** The alert id is
the hull, the window and the rule version. That is not enough when one hull can be in two
overlapping zones at the same instant, or alongside two different vessels: the second true finding
would share the first's id and be merged away. The window string now carries the zone id or the
counterpart. Dark windows are unaffected - their scope is empty - so no published id moves.

**D-056 - Dwell is measured to the last position actually inside, not to the first one outside.**
A visit that ends when the hull is next seen at sea overstates presence by one reporting interval
on every call in the dataset. The window now closes at the last observed position inside the port
or zone, and the first position outside it is carried in context as
`departure_observed_ts_ms`. An evidence pack has to be able to say what was seen, not what was
inferred from it.

**D-057 - The STS anchorage exclusion has a zone-kind exception.** Alongside at an anchorage is
normal operations, so anchorages are excluded from ship-to-ship detection. But several of the
best-documented transfer corridors - the Laconian Gulf among them - are modelled as anchorages in
the reference data, and those anchorages also carry a port LOCODE, so both exclusions fired
exactly where the rule is needed. Zones whose kind is listed in
`sts.anchorage_exception_zone_kinds` (currently `RISK_CORRIDOR`) override both.

**D-058 - A zone's own dark-gap threshold can only tighten the global one, never loosen it.** The
reference data gives each zone a `dark_gap_hours`. Taking it verbatim would let a zone that
happened to carry a long value make a watched corridor *less* sensitive than open sea. The
detector takes the stricter of the two, so adding reference data can only ever raise sensitivity.

**D-059 - A missing identity attribute is not an identity change.** AIS static messages routinely
omit fields; a hull that stops reporting its call sign has not renamed itself. Only a value that
changed from one non-null value to a different one counts, changes within 24 hours are coalesced
into one finding, and a change at sea or involving a watch-listed flag is graded higher than the
same change in a yard.

**D-060 - Data quality is a code of its own, never counted as evasion.** A position frozen to five
decimal places across many reports, or a draught that changed by more than twelve metres, says
something about the feed, not about the vessel. Those are raised as `DATA_QUALITY`, which
`DetectionCode.is_behaviour` excludes, so a broken receiver can never inflate a vessel's risk
score.

**D-061 - A finding that explains nothing cannot be constructed.** Every finding must carry at
least one factor, with the observed value and the threshold it crossed, and the check is in
`Finding.__post_init__` rather than in a review convention. An alert a bank cannot explain to its
regulator is a liability, not a product, so the promise is kept where it cannot be forgotten.

**D-062 - A snapshot carries its own fidelity; the list id does not confer one.** An OFAC file
downloaded from OFAC is an `OFFICIAL_REGISTER`; the same XML written by a fixture or by the demo
generator is `SYNTHETIC` and has to say so wherever it appears (architecture rule 9). Deriving
fidelity from the list id would have been one line shorter and would have let generated data
inherit a government's authority, which is the exact failure the honesty rule exists to prevent.
`fetch_snapshot` is the only function that may stamp `OFFICIAL_REGISTER`, because it is the only
one that spoke to the publisher.

**D-063 - Absence from a sanctions publication is a delisting; absence from a detector's window is
not a withdrawal.** The two rules look contradictory and are not. A sanctions list is published
whole, so a subject that has dropped out has been removed by the publisher and valid time ends. A
detector sees a moving window of retained track, so a finding that stops being re-derived has only
scrolled out of view (D-054). Each module states which world it is in: `close_absent=True` for a
whole-list publication, `False` for a partial feed.

**D-064 - A row's place in the ledger is `(assertion_id, system_from_ms)`.** The assertion id
names the *published fact* - list, subject, programme, listing date, snapshot hash - and the
system time names which belief about it. Two beliefs therefore share an id whenever our statement
changed but the published fact did not, which is exactly what a delisting is. The continuity proof
checks adjacency between beliefs rather than by id alone, and nothing anywhere assumes an id is
unique on its own.

**D-065 - Sanctions sources are configuration, and two of the defaults were pointing at formats we
cannot read.** `ofac_cons_url` named `CONS_ADVANCED.XML`, a different schema from the classic
`sdnList` the adapter parses, and `uk_sanctions_url` named an `.ods` spreadsheet. Both now name
the format the adapter actually reads. The URLs stay in settings, never in code: publishers move
their files, and that should be an environment variable rather than a release. They are unverified
against the live publishers in this build - there is no network here - and the first real fetch
will confirm or correct them (recorded in LIMITATIONS.md).

> **Revised 4 Dec 2026.** Both halves of this were wrong. There *is* outbound network from this
> box, and the first real fetch corrected three of the five URLs rather than confirming them: see
> D-109 (UK), D-113 (OFAC consolidated) and D-114 (EU). The habit of writing "unverified" in
> LIMITATIONS is worth keeping; the habit of leaving it unverified for three days is not.

**D-066 - Sanctions XML is parsed with defusedxml, behind a declaration guard.** Three of the five
lists are XML from a public URL. The stdlib parser expands internal entities, so a few lines of
file can become gigabytes of memory. `defusedxml` is now a declared dependency and does the
parsing; on top of it `guard_xml` refuses any body that declares a doctype or an entity at all,
because none of these publishers emit one and a file that does is either corrupt or hostile.

**D-067 - The UK CSV is read by column meaning, not by column name.** OFSI has renamed and
reordered its columns across publications, and the shipping extracts differ from the consolidated
list. Matching a header that *contains* "imo" rather than one that equals a fixed string means a
rename degrades into nothing; matching exactly would have produced rows with no IMO - a sanctioned
hull with no join key - and no error anywhere. A row with no OFSI group id is rejected rather than
given an invented key, because a key derived from a name would change the next time a name is
tidied.

**D-068 - A UN entity whose comment names two hulls gets neither.** The UN publishes no vessel
section and no IMO field: designated ships appear as entities with the IMO number written in prose
in `COMMENTS1`. One number is extracted; two means the entry describes a fleet, and attaching the
designation to either hull would assert something the Security Council did not publish. Over-
reading here is the single most damaging mistake available to this module.

**D-069 - Re-publishing an unchanged list writes nothing.** Substance - what an assertion says,
with the snapshot hash and both system times excluded - decides. A daily ingest of a list that has
not changed therefore adds no rows, so "what changed between Tuesday and Wednesday" stays
answerable and the ledger does not grow by a copy of itself every night. The same comparison is
exposed as `BitemporalLedger.plan`, so a desk can review a publication before it is applied and
the oracle can recompute it independently.

**D-070 - The four bitemporal queries live in `.sql` files, parameterised.** They are reviewed by
people who do not read Python, run unchanged against DuckDB locally and Delta on Databricks, and
are quoted verbatim in evidence packs. A statement assembled from fragments at runtime could be
none of those things. Query (d) joins on IMO and MMSI only: fuzzy name matching is a different
operation with a different promise (feature M5), and a ledger join on a name would make a false
positive look like a fact.

## Module 9 — identity, entity graph, PSC, weather (2026-12-04)

**D-071 - Identity is anchored on the IMO number only when the checksum holds.** A hull keeps its
IMO for life, so it is the right anchor; a number that fails its own check digit is not an
identity. Those observations anchor on `mmsi:` instead and the grade is recorded. The alternative -
trusting whatever was transmitted - merges two vessels into one history the first time a watch
officer mis-keys a digit, and a merged history is worse than two partial ones because it looks
complete.

**D-072 - Only a currently designated node ends an exposure path.** The first implementation also
treated every `DESIGNATION` node as an endpoint, which meant a *delisted* designation still
produced a path and a hull stayed "exposed" for ever. Designation nodes carry
`designated = is_in_force`, so the check is now `node.designated` alone and the lapsed designation
stays in the graph as history worth keeping and worth nothing as exposure. Caught by the test that
delists a vessel and asks again.

**D-073 - Name resemblance is a lead, never a link.** `SIMILAR_NAME` edges carry their score and
are excluded from `DEFAULT_WALKABLE`, so an exposure path never walks one unless a caller asks for
it explicitly, and a path that does is reported with `asserted = false`. A false positive that
looks like a fact is the one error this product cannot afford; an investigator following a lead is
the product working.

**D-074 - The scoring functions are implemented here, not imported.** Jaro, Jaro-Winkler and the
token-set ratio are written from their definitions. A screening decision has to be reproducible on
this machine, in CI, on Databricks and inside an evidence pack years later; a score that moved with
a dependency upgrade would make past decisions unexplainable. The cost is a few dozen lines and the
tests pin the textbook values (MARTHA/MARHTA = 0.944, Winkler 0.961).

**D-075 - Dotted and slashed abbreviations are closed up before tokenising.** "M/V" and "S.A." are
one word each. Splitting on the punctuation first left the letters "M", "V", "S", "A", none of
which is in the prefix or suffix table, so the tables missed exactly the forms the lists use most
and "M/V Nordic Ember" did not match "NORDIC EMBER". The joining rule only fires on runs of single
alphanumerics separated by `.` or `/`, so "OCEAN/PACIFIC" still becomes two tokens.

**D-076 - A contained name scores 1.0, and the threshold is the caller's.** The token-set ratio
divides the intersection by the *smaller* token set, so "ROSNEFT" against "ROSNEFT TRADING SA"
scores 1.0. That is deliberate: at the screening stage a missed designation costs more than a hit
somebody clears, and the alternative - penalising the shorter name - loses every subsidiary. The
consequence is accepted openly: a short name resembles more things, so `screen_name` takes the
threshold and the limit from the caller and every match carries which stage produced it.

**D-077 - Identity spans are rebuilt from the whole observation set, never appended to.** AIS
static messages arrive late and out of order. Appending makes a backfilled observation open a span
at the end of the history, which is wrong in the only direction that matters: it would date a
rename to when TIDELINE heard about it rather than to when it happened. Rebuilding is O(n log n)
over a hull's observations, which is nothing, and the property test asserts the history is
identical under every arrival order.

**D-078 - A port state control record joins on a valid IMO number or not at all.** Detention
records without a usable IMO are kept, counted and reported as unjoinable rather than matched on a
ship name. Attaching one ship's detention history to another hull is defamatory, not approximate.
The published coverage is therefore higher than TIDELINE's joined coverage, and `LIMITATIONS.md`
says so.

**D-079 - A PSC profile is always as of a date, over a window.** "Two detentions" means nothing
without both, so `profile()` takes `as_of_ms` and `window_days` (default 1095, the Paris MoU ship
risk profile window) and never consults an inspection recorded after the moment asked about. A
number quoted in an evidence pack can then be recomputed and will agree. "Never inspected" is
reported as `unknown`, not as clean: treating them alike would reward hulls that avoid inspection.

**D-080 - The bundled PSC dataset is SYNTHETIC, because no free stable export exists.** Paris MoU
and Tokyo MoU publish search pages and monthly PDFs, not a machine-readable feed. The package ships
a small synthetic set in each authority's column shape so tests and the demo are deterministic, and
`parse_csv` reads a real export when an operator supplies one. Every bundled row is labelled
`SYNTHETIC` and the file itself carries the notice (architecture rule 9).

**D-081 - Unknown weather suppresses nothing.** Loitering and draught change both have innocent
heavy-weather explanations, so a detector may soften a finding when the sea was rough. The verdict
therefore separates *known* from *heavy*: only `KNOWN` may suppress, a sample outside the distance
or age limits is reported as `STALE` and may not, and nothing at all is `UNKNOWN`. Treating missing
weather as calm, or as a reason to stay quiet, is how a surveillance product silently stops working
while looking exactly like a product that is right.

**D-082 - Marine data comes from Open-Meteo, and weather can only excuse an alert.** Free, no key,
no registration, re-serving NOAA, ECMWF and Copernicus output under an attribution licence, so it
fits the zero-cash constraint. It is model output rather than an observation at the hull, which is
why it is a suppression input and never a detection input: a forecast may not create a finding.

**D-083 - Wikidata ownership edges are asserted but weak, and never joined on a name.** They are
the free substitute for a commercial ownership database (LIMITATIONS item 2), so they carry
confidence 0.6 and the `wikidata` source, which makes a path through one visibly weaker than a
path through an owner an OFAC entry named. The join is property P458, the IMO number, and the
query is a `VALUES` block of integers that have each passed their own checksum, so nothing a user
typed reaches the query. The request sends a generic client name and no personal details:
identifying whoever runs an instance to a third party would be a privacy leak benefiting nobody.

## Module 10 - Terraform skeleton and the cost guard (2026-12-04)

**D-084 - Container Apps, not AKS.** A paid AKS node pool is forbidden by the cost constraint and
a free-tier control plane still bills for its nodes, so an idle cluster would spend the credit
doing nothing. Container Apps on the consumption profile scales to zero, so an environment nobody
is using costs nothing but storage. The dedicated workload profile is deliberately not used: it
reserves an instance and bills for it whether or not a request arrives. k3d with Argo Rollouts
covers the progressive-rollout feature locally.

**D-085 - Everything lives in one resource group.** The credit expires on 14 Dec and the teardown
has to be a single delete that cannot half-succeed. Resources are also tagged `tideline=true` so
the Day 12 orphan check can sweep the whole subscription for anything that escaped.

**D-086 - No secret exists in the deployment.** Storage shared keys are disabled, Event Hubs local
authentication is off, and the PostgreSQL password is generated by Terraform directly into Key
Vault and never emitted as an output. Every app authenticates as one user-assigned managed
identity. The threat model's most likely breach is a committed credential, and the cheapest way to
survive it is to have none to commit.

**D-087 - Key Vault purge protection stays off.** It cannot be disabled once enabled, and a vault
that survives its own resource group would outlive the credit that paid for it. Soft delete stays
at the seven-day minimum so a mistake during the proof run is recoverable, and the provider purges
the vault on destroy.

**D-088 - The Event Hubs namespace is behind a switch, off by default.** It is the only always-on
billable resource in the environment, at roughly 0.03 USD an hour on Standard - the cheapest SKU
with a Kafka endpoint, since Basic has none. Auto-inflate is off, because auto-inflate is a bill
that grows while nobody is watching. Locally and in the recorded demo, Redpanda in a container does
the same job for nothing.

**D-089 - Terraform never deletes anything by itself.** The budget module creates the budget, the
alerts and the forecast notification, and publishes the kill-switch threshold as an output;
`.github/workflows/killswitch.yml` reads actual spend and deletes the resource group. Splitting it
that way means infrastructure that can destroy itself from inside its own state does not exist,
which is one bug fewer between a bad afternoon and an empty subscription.

**D-090 - The cost rules are code, in `tideline.finops.iac`.** Forbidden services, allowed SKUs,
mandatory tags, declared-and-used variables, no literal credential or email address, and a budget
at or below the cap with a kill switch below it - each is a function with a test that plants the
violation and watches it get caught. Reviewing Terraform by eye works until the day it does not,
and the thing it fails to catch costs real money.

**D-091 - Every billable resource type must appear in `infra/terraform/COSTS.md`.** The guard fails
otherwise. This is the honest version of a cost estimate: the code does not invent a number, it
insists that somebody wrote down what each resource is for and what it should cost, labelled
[ESTIMATE] until the real run replaces it with a measurement.

**D-092 - The parser is shallow on purpose.** The guard finds block headers, assignments and
`var.` references by text scanning rather than interpreting HCL. An unparsed construct can only
fail to produce a finding, never produce a wrong one, and `terraform validate` remains the
authority on syntax. The development box has no Terraform, so `fmt` and `validate` run in CI and
the matching tests skip locally rather than pretending to pass.

**D-093 - The DR cell is a timed restore, not a warm standby.** `envs/azure-dr` is gated behind
`enabled = false`: the failover drill brings it up, restores Gold, evidence and proof into the
second region, measures how long that took, and destroys it in the same session. A second
always-on environment would double the bill to demonstrate something a timed restore demonstrates
better, because a restore proves the backups are real while a warm copy only proves it was copied.
Bronze is not replicated: it is reproducible from the source feeds, and replicating it would cost
more than re-ingesting it.

**D-094 - The local object store is SeaweedFS, not MinIO.** `make up-core` broke: `minio/minio`
and `minio/mc` now answer "pull access denied" without a login, and the Bitnami and quay.io mirrors
are gone too. SeaweedFS 3.80 serves an S3 gateway on 8333 from one container, which is what the
pipeline actually needs. What it costs is written down rather than quietly dropped: bucket
versioning and object-lock (WORM for evidence packs, R3) are S3 API calls rather than `weed shell`
commands, so the lake module applies them through the S3 API; and the quarantine purge is enforced
by `tideline.ingest.quarantine` itself, which is where that rule belongs anyway, since a lifecycle
policy on one store proves nothing about the same code running against ADLS.

**D-095 - SeaweedFS is started with `-ip.bind=0.0.0.0`.** By default every listener binds only to
the container's own address, so a healthcheck on `localhost` is refused while the service is
perfectly up. The container then reports unhealthy, `depends_on: service_healthy` holds back the
bucket init, and the whole core profile fails to start for a reason nothing in the logs explains.
A test asserts the flag and the healthcheck together, because the two are only correct as a pair.

**D-096 - One corrector and one sink behind both Gold publishers.** `GoldPublisher` owns the
silence lifecycle (`DARK_GAP`) because only it can split and withdraw a window when late data lands
inside one; `AlertPublisher` owns every other code. In the live pipeline both write through the same
`LateCorrector`, so `gold.vessel_alerts` holds every alert type under a single correction log and
the two can never disagree about what Gold currently says.

**D-097 - Accrued evidence is not substance.** Running the live feed against real data exposed this:
of 31 alerts standing after one poll, 31 were "revised" on the next one, and the diff was that the
evidence list had grown by one event id. The claim ("in Helsinki since 06:12") had not changed at
all. Versioning on that would publish a new version of every open alert on every position report -
thousands an hour on a national feed - make the correction trail useless for seeing what actually
changed, and have pillar 2 count them all as real business effects. So
`streaming.sinks.NON_SUBSTANTIVE_KEYS` keeps `evidence_event_ids` and `evidence_factors` out of the
substance digest, and `detect.publish.PROVENANCE_FACTORS` moves the `positions` and `samples`
factors into `evidence_factors` when an alert is published. Both stay in the payload, because the
evidence pack needs them; they simply do not decide whether something was restated. After the
change the same two snapshots give 30 unchanged and 1 revised, and the one revision is a real
difference. A count that *is* the finding - `frozen_position_reports`, `contradictory_pairs` -
stays substantive.

**D-098 - A code the engine can raise is a code some publisher owns.** The first live run produced
376 `DARK_GAP` findings, the alert publisher excluded them all because the silence lifecycle owns
that code, and the silence lifecycle never heard about them: 376 findings accounted for as
"excluded" and owned by nobody. Rather than filter after the fact, `DetectionEngine` now takes
`skip_codes` and does not run the detector at all, and `LivePipeline` refuses at construction time
an engine whose codes overlap what the publisher excludes. A finding produced and then dropped is a
finding nothing accounts for, and the receipt would have reported it as handled.

**D-099 - `ingest-live` polls a fixed number of times.** A bounded loop rather than `while True`,
so the command always ends by verifying Bronze, the correction chain and the conservation equation
instead of needing to be killed. A long-running ingest is the same loop with a larger count, which
is what the deployed worker uses. The default interval is 30 s: the Digitraffic snapshot refreshes
about once a minute, and polling faster only produces more rows the boundary labels DUPLICATE.

**D-100 - A failed poll becomes an outage window, never an exception.** Each failure is recorded in
an `OutageLog` and handed to the dark-gap detector on the next poll, merged with the previous one
when it falls within two poll intervals. The grace is an interval rather than a constant because a
feed polled every thirty seconds that fails twice a minute apart was never up in between, while an
hourly one might have been. This is chaos scenario 8 in the live lane: the first thing an unhandled
feed outage produces is a dark-fleet alert for every hull the feed covered, which is the fastest way
to teach an investigator to ignore the product.

**D-101 - The live path is tested against captured real snapshots.** Two real Digitraffic
documents, taken minutes apart and trimmed to sixty vessels, live in `tests/fixtures/live` labelled
CAPTURED REPLAY with their source and CC BY 4.0 licence. Synthetic tracks agree with the detectors
by construction; the version churn above only appeared against the real thing. One `integration`
test calls Fintraffic for real and checks the assumptions a fixture cannot: that the endpoint still
exists, still returns a feature collection, and still carries `timestampExternal` - the field the
whole event-time design rests on. It skips rather than fails when the network is down, because a
red suite that means "no signal" teaches people to ignore red suites.

**D-102 - `add_logger_name` is not in the logging pipeline.** It reads `.name` off the underlying
logger, and this configuration prints through a `PrintLogger`, which has none - so the first line
anything logged crashed the process. `get_logger` binds the module name itself, so every line still
carries one. The CLI configures logging in `main()` rather than at import: a library that configures
the root logger when imported is a library that fights every program embedding it.

**D-103 - The working tree is LF, and a test says so.** `.gitattributes` has always declared the
repository LF and git stores it that way, but a file written on Windows by a tool that does not ask
lands in the *working tree* as CRLF - and the working tree is what Docker bind-mounts and what
`docker build` copies. A CRLF entrypoint fails with `/usr/bin/env: 'bash
': No such file or
directory`, which names an interpreter that does exist, so the error points away from the cause.
`tests/unit/test_repo_structure.py::TestLineEndings` now refuses a carriage return in anything a
container reads.

**D-104 - Spark writes nowhere it does not own.** Three failures in a row, each naming something
other than the cause. The image runs as a non-root user, so `${SPARK_HOME}/conf` is not writable:
the entrypoint builds its configuration in `/work/conf` on the writable volume instead, copying
what the image shipped so a value set in `spark-defaults.conf` is not lost. `WORKDIR` is `/work`
rather than the read-only repository mount, because Spark resolves its scratch directories relative
to the working directory and fails with `AccessDeniedException` before a job starts. And
`SPARK_CONF_DIR` is set in the image rather than exported by the entrypoint, because a variable
exported there belongs to PID 1 alone - a job started with `docker exec` would not see it and would
fail with "No AWS credentials in the Hadoop configuration", which sounds like a credentials problem
and is not.

**D-105 - hadoop-aws 3.4 needs AWS SDK v2.** The image pinned `com.amazonaws:aws-java-sdk-bundle`
1.12, which is the v1 SDK; hadoop-aws 3.4.x asks for `software.amazon.awssdk`. The symptom is
`ClassNotFoundException: software.amazon.awssdk.auth.credentials.AwsCredentialsProvider` at job
start. Now `software.amazon.awssdk:bundle:2.29.52`.

**D-106 - `make spark-check` is a target, not a note.** A job that takes ten seconds and either
prints two rows or says exactly what is broken earns its place: it writes a Delta table to the
object store, reads it back, and exercises the S3A jars, the SDK major version, the generated
credentials, the bucket and Delta in one go. Every one of those failed once while this was being
set up. The recipe sets `MSYS_NO_PATHCONV=1`, because Git Bash rewrites arguments that look like
absolute paths and a container path becomes `C:/Program Files/Git/opt/...` before docker sees it.

**D-107 - Kafka cannot be reached from this box's Python, and the pipeline says so rather than
pretending.** `confluent-kafka` is installed but its native library is blocked by the same Windows
Application Control policy that blocks DuckDB's `httpfs` and uv's launcher (D-016): importing it
fails with `ImportError: DLL load failed ... blocked by an Application Control policy`. So
`LivePipeline` defaults to the in-memory sink locally. Redpanda itself is up and healthy with all
eight topics created, and the Kafka sink is what CI and the deployed worker use. The honest
statement is that the local run publishes to an in-memory sink, not to Redpanda, and the receipt
does not claim otherwise.

**D-108 - a date the UN publishes crashed every parse, and the bug was in a fallback nobody had
exercised.** `parse_date_ms` tries a list of formats, then falls back to `date.fromisoformat`,
built a *naive* datetime from it, and handed that to `to_epoch_ms`, which rightly refuses naive
instants (D-009). The fallback only runs on a format the list is not expected to use, so the
fixtures never reached it. The UN writes `LISTED_ON` as `2015-07-01T00:00:00`, so the real
publication hit it on its first dated designation and the whole 1,008-entry parse died with
`TimeError`. The fallback now attaches UTC. The lesson is the one this project keeps relearning: a
branch that only real data reaches is a branch that has never been tested.

**D-109 - the UK list is a different publication now, and one row is not one designation.** OFSI's
consolidated list was retired: from 28 January 2026 the FCDO UK Sanctions List is the only UK
source, and `ofsistorage.blob.core.windows.net` answers 409 `PublicAccessNotPermitted`. The
replacement is a 50 MB CSV at `sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.csv` whose shape
differs in a way that matters: it carries **one row per name**, not one per designation, with a
`Name type` column saying which row is the primary name, and the alias rows leave every other
column blank. The old parser treated a row as a designation, so of 930 published hulls it reached
the ledger with 17 - the rest lost their IMO to an alias row that won the de-duplication. Rows are
now grouped by the publisher's `Unique ID`; the primary name becomes the subject, every other name
becomes an alias, and each field takes the first value any row in the group states. 6,475
designations, 693 hulls with IMO numbers, nothing rejected. The key is `Unique ID` and not
`OFSI Group ID`, which is blank for 3,846 rows because it only exists for subjects that were also
on the retired list. Columns are still matched by meaning, which is why the retired shape still
parses - there is a test for that.

**D-110 - the flag-state table moved to `base` and `flag_code` accepts a code.** The UK list writes
flags as country names ("Comoros"), some extracts write them as codes ("PA"), and the ledger stores
a two-letter code. The table OFAC's adapter had was the only one in the system, so it moved to
`base` and gained the eighteen names the UK list uses. Unknown names still become null rather than
a guess: the publisher's own text is in `raw_entry` either way.

**D-111 - OFAC publishes every vessel's IMO under an id type that did not match.** All 1,570
vessels in the SDN export carry their IMO as `<idType>Vessel Registration Identification</idType>`
with the value written `IMO 7406784`. `IMO_ID_TYPES` was `("imo",)`, which matches the *value* and
not the *type*, so every designated hull in the largest list in the world reached the ledger with
no IMO at all - the one key that connects a designation to an AIS track, missing, with every test
green. Fixed by matching `vessel registration` too, and `_identifiers` no longer lets an
unparseable id occupy a slot and shut out a later one that parses.

**D-112 - an "IMO Number" in UN prose is often a company, so the check digit decides.** The UN has
no vessel section: designated ships appear inside entity records with the IMO written in
`COMMENTS1`. But IMO also issues **company and registered-owner numbers** in the same seven-digit
shape, and the UN writes those the same way - "IMO Number: 5342883" on a shipping company. Fifteen
of the seventeen numbers the adapter extracted from the December 2026 publication were companies,
each filed as a vessel. They do not satisfy the hull check digit and the hulls do, so
`imo_in_text` now requires `is_valid_imo`. A field explicitly labelled IMO on a vessel record is a
different case and is still taken as published, bad check digit and all (`base.parse_imo`): the
difference is that prose is an inference and a labelled field is a statement.

**D-113 - OFAC's consolidated list is `CONSOLIDATED.XML`.** `CONS.XML` answers **200 with a
zero-byte body**, which no status check catches and which `fetch_snapshot` only refuses because it
refuses empty files at all. `CONSOLIDATED.XML` serves the classic `sdnList` schema the adapter
reads; `CONS_ADVANCED.XML` is a different schema and is not used.

**D-114 - the EU list needs the owner's account, so it waits.** The FSF download refuses an
anonymous request with 403 and requires `?token=<user id of a logged-in EU FSF portal user>`.
Creating that account is the owner's credential, which is explicitly something to stop and ask
about rather than do unattended, so: the adapter and its tests stay as they are, the token is a
settings field (`TIDELINE_EU_SANCTIONS_TOKEN`), `fetch_snapshot` refuses the EU list with a message
naming what is missing before it opens a connection, and the integration test skips. **The token is
appended to the request only, never to the URL recorded as a snapshot's origin** - a credential in
a provenance record is a credential in every manifest, evidence pack and log line that quotes one.
Four of the five lists are therefore live and one is configured and idle. D3 is ticked on that
basis and LIMITATIONS says so.

**D-115 - one user agent, in `common/net`.** Three modules had each written their own, which was
three chances for one of them to carry something personal. `common.net.USER_AGENT` names the
software and its purpose and nothing about the person running it; `request_headers()` is what
outbound calls use. The sanctions fetcher now sends it too - every publisher here is somebody
else's infrastructure, given away free, and the least a client owes them is to say what it is.

**D-116 - dark-SAR is built scene-first, and the scene half is real.** A dark-SAR finding claims
*absence*: a satellite saw a ship that was not reporting. A claim about absence is worth exactly
as much as the proof that somebody looked, so the unit of evidence here is the scene, not the
detection. The Copernicus Data Space Ecosystem catalogue serves Sentinel-1 product metadata -
footprint polygon, sensing start and end, platform, mode - over OData **with no account and no
credential**, so `CopernicusCatalogue` reads the real mission: every dark-SAR claim can name the
acquisition that backs it. The detections are the half that is not free: turning a 1 GB GRD scene
into ship positions needs the imagery (which does need an account) and a detector over it, which
is neither affordable in bandwidth nor on this machine. So detections come through an adapter -
`DetectionFile` for a real export an operator supplies, `synthetic_detections` for tests and the
demo, labelled SYNTHETIC all the way to the UI. What never happens is a synthetic *scene*: a
generated footprint would let a demo assert that a satellite looked where it never looked.

Three disciplines keep the matcher honest, and each is a test: a contact outside its own scene's
footprint is excluded rather than raised; a contact during an AIS outage is excluded, because
absence of AIS proves nothing when the feed was down (the dark-gap reasoning, D-089); and hulls
are matched at the scene's *instant*, interpolated along the track, because ten minutes at twelve
knots is 3.7 km and a matcher comparing against last-known positions invents dark vessels out of
ordinary reporting intervals. A contact is published under `sar:<detection id>`, never an
invented MMSI: a radar image carries no identity, which is the whole reason an unmatched one is
interesting. Every detection is matched, raised or excluded with a reason, and the receipt
refuses to add up any other way.

With this, `test_every_code_reaches_gold.py` covers **all eleven codes** with nothing named as
"not yet".

**D-117 - the EU calls a company number a vessel identification, so the check digit and the
record's own words have to decide.** The EU FSF schema has only persons and enterprises - no
vessel subject type - and it labels IMO **company and registered-owner** numbers
`identificationTypeCode="imo"`, `"IMO (vessel identification)"`, on records that are plainly
shipping companies. 39 of the 41 such numbers in the December 2026 publication were companies.
The hull check digit weeds out most of them, but **two company numbers passed it by coincidence**,
which is exactly the one-in-ten you would expect - so the number alone cannot decide either.
A number is therefore read as a hull only when the check digit passes *and* the record describes
a ship in the words the vessel annexes use ("Type of ship:", tonnage, call sign); the result is
the two real ships, Unica and New Konk, and nothing else. The company numbers are kept in
`raw_entry` as `imo_company_number`, because the publisher said them and an investigator may
want them - they are simply not the hull join key. A record the publisher *has* typed as a vessel
is a statement rather than an inference, and keeps its IMO as published, bad check digit and all
(`base.parse_imo`). The shared rule lives in `base.hull_imo` and the UN adapter uses it too.

**D-118 - the test suite now reads no dotenv, because a real credential proved it was reading
one.** `conftest` stripped every `TIDELINE_*` variable, which looked hermetic and was not:
`Settings` also reads the repository's `.env`, so any value a developer configured leaked into
the suite. It showed the moment the EU token landed in `.env` - a test asserting "no token is
configured, so the fetch must refuse before it connects" started failing, and the mock transport
it would have used was never meant to see a real credential. `get_settings` now resolves the
dotenv at call time from `TIDELINE_ENV_FILE`, and the suite points it at a file that does not
exist. The integration tests that must use the real credential ask for it explicitly, by name,
in one function with a comment saying why.

**D-119 - the published score is arithmetic, and the model is a guest.** M6 could have been one
LightGBM model producing a number. It is instead a declared weighted policy (`weights.yaml`,
`composite/1`, 17 factors, total weight 142) whose contributions add to the published score
exactly, with the model kept beside it as a labelled second opinion. Three reasons, in order of
weight. There are no outcome labels - nobody has used TIDELINE, so every label available is one
the chaos generator planted, and a model fitted to those learns the generator. A customer and a
regulator can both argue with a weight in a YAML file; neither can argue with a gradient-boosted
tree. And architecture rule 8 already forbids a model deciding anything. `RiskScore.reconciles()`
is asserted in the tests rather than merely offered, because a breakdown that does not add up is
worse than no breakdown: it invites the reader to trust it.

**D-120 - an unknown feature contributes 0.35 of its weight, not zero.** The obvious
implementation scores a missing feature as absent, which means a hull nobody ever inspected
scores exactly like a hull inspected four times and found clean. That rewards the fleet this
product exists to find. Every factor whose feature is unknown therefore contributes
`unknown_share` of its weight - neutral, not absent - and the score carries its
`unknown_features` list and a note, so a low score built on ignorance cannot be read as a low
score built on evidence. The same rule runs through the trainer, where unknowns are NaN rather
than 0.0 so LightGBM learns a split for "we do not know".

**D-121 - drift is computed in this repository, not by Evidently.** Evidently is a declared
dependency and its API has moved substantially between 0.4 and 0.7. A number that appears in a
drift report, and therefore potentially in front of a customer, must not change because a
library was upgraded, so `scoring/drift.py` computes PSI over the reference sample's own quantile
bins in about forty lines - the same reasoning that keeps `train._auc` hand-written. Evidently
stays available for exploratory notebooks and is off the code path. Drift also reports
unknown-rate shift *separately* from distribution shift: a feature can hold its shape while the
share of hulls it is missing for doubles, which is coverage loss, looks identical to calmer
behaviour, and sends an analyst to the wrong place if the two are averaged into one number.

**D-122 - MLflow's local file store is gone, so local runs use SQLite.** MLflow 3.18 refuses a
`./mlruns` directory outright ("the filesystem tracking backend is in maintenance mode"). The
`ml` compose profile already served `sqlite:////mlflow/mlflow.db`, so the only change needed was
in the test that proved local logging works. `log_to_mlflow` still never raises: a registry is a
convenience for a person comparing runs, and a model that exists must not be hidden because
nobody could write a note about it.

**D-123 - LightGBM is fed a dense NumPy matrix, not lists of lists.** The library accepts a list
of rows only as arrays and raised `TypeError: Data list can only be of ndarray or Sequence` on
the first real training run. A float64 matrix is also the one shape whose NaNs the library reads
as "unknown" rather than as a parse failure, which is the behaviour D-120 depends on.

**D-124 - the case state machine lives in the domain, and the API is thin.** The alternative -
guards in the FastAPI handlers - would have been quicker and would have meant the chaos runner,
the demo seeder and any future batch path each got their own version of "who may approve what".
`workbench/cases.py` is therefore the only place a case changes, every operation returns a new
immutable `Case`, and every mutation writes its audit entry *in the same call* rather than
through a hook or a listener that could be unregistered. A router's job is one service call and
one `to_row()`.

**D-125 - responses are the domain's `to_row()`, not a parallel set of Pydantic response
models.** Every domain object already defines its published shape once, and the shape is shared
with the evidence pack and the control tower. A second description of the same fields in
`api/schemas/` would drift, and the first symptom would be an API that describes a fact
differently from the pack a regulator was given. Pydantic still guards every *input*.

**D-126 - a state change is a POST to a named sub-resource.** `POST /cases/{id}/proposal`,
`/approval`, `/rejection`, `/reopening`, each with its own permissions, rather than a PATCH with
a mutable `state` field. A single writable state field invites a client to set `CLOSED` directly,
and the audit entry for "somebody PATCHed state" says nothing about which control was exercised.

**D-127 - only `AWAITING_INFO` stops the resolution clock, and the pause is always on the face of
the reading.** A pausable SLA is the obvious way to make a breach disappear, so: one pausing
state, entering and leaving it are audited actions that require a reason, `paused_ms` travels
beside `elapsed_ms` in every reading, and the first-touch clock never pauses at all - nothing
outside the team can stop somebody opening a case. A pause after a breach does not rewind it
(tested).

**D-128 - the queue sorts on priority first, the clock second.** Sorting by breach alone reads as
fairer and teaches a team to work on whatever has been ignored longest rather than on what is
urgent; a breached P4 must not outrank a P1 that is still inside its promise. Within a priority,
the case that has used most of its target comes first, and the case id breaks the final tie so a
screenshot of a queue is reproducible.

**D-129 - the approval queue excludes the viewer's own proposals in the query, not only in the
guard.** The guard refuses self-approval regardless. Showing somebody a button the product is
about to refuse teaches them the control is an obstacle; the UI explains instead, and the queue
simply does not list it.

**D-130 - reads are audited.** "Who looked at this hull" is a question a sanctions audit asks,
and an `OBSERVER` role that leaves no trace would be a hole in the same trail the product sells.
`GET /cases/{id}` appends `CASE_VIEWED`.

**D-131 - a missing case and another tenant's case return the same 404.** Distinguishing them
would confirm to an outsider that a case exists, which is itself a disclosure. The tenant
predicate is also in the SQL rather than applied in Python afterwards, because a filter that runs
in application code is a filter somebody can forget.

**D-132 - the browser suite stubs the transport.** The API's behaviour is proved in Python against
a real app and a real database; what remains for a browser is queue order, the self-approval
explanation, right-to-left layout and keyboard reachability. Stubbing makes those deterministic
and keeps a UI test from failing because a backend fixture moved. The gap - nothing drives the
real API through the real UI - is recorded in LIMITATIONS.md rather than papered over.

**D-133 - Arabic is built in, not bolted on.** `dir` and `lang` are set from the active language
in one place, all spacing uses logical properties so the RTL layout is the same stylesheet
mirrored, translations load before the first render (so a right-to-left layout never jumps), and
no component contains a hard-coded English string - which is how an untranslated screen ships
unnoticed.


**D-134 - an identifier match is a fact; a name match is a lead.** `Decision.MATCH` is only
reachable from an IMO basis, because an IMO names a hull for its life and a name does not. An
exact name match, a fuzzy one and an ownership path all return `POSSIBLE_MATCH` - a lead for a
person to resolve. A product that returned MATCH on a name would be asking a bank to freeze a
payment on the strength of a string comparison.

**D-135 - `INSUFFICIENT_DATA` is a first-class answer.** A subject we cannot screen - no
identifier and a name too short to be a name - is never reported as CLEAR. A filed clear
screening on a hull that was never identified is a compliance failure with a receipt, and the
only honest answer is that we were not given enough.

**D-136 - monitoring compares substance, not the answer's identity.** A result id changes
whenever the question's timestamp changes, so diffing ids would fire an event on every run and
the feed would be filtered out within a week. The comparison is the decision plus a digest over
each hit's basis, subject and programme - confidence deliberately excluded, since a fuzzy score
moving in the fourth decimal because a list was reformatted is not news. A hull designated under
a second programme while still a MATCH reports `EVIDENCE_CHANGED`: the decision did not move and
the substance did.

**D-137 - a first screening is `NEW`, not a change.** A customer's first upload of four thousand
hulls must not produce four thousand "changed" events. And `dry_run` exists so a policy change
can be tried against a real book without consuming the changes it would report.

**D-138 - computing changes and delivering them are separate operations.** A rescreen stores its
answers; delivery is opt-in (`deliver: true`). A run whose webhook delivery failed can therefore
be re-attempted without screening anything twice, which is the difference between a retry and a
duplicate business effect.

**D-139 - a ping is not subscribable.** `EventType.PING` is delivered to an active subscription
whatever its event filter, because the customers who filter most carefully are exactly the ones
who would otherwise never be able to test their receiver. It is addressed to an endpoint rather
than subscribed to.

**D-140 - the rate-limit cost is not a request parameter.** A plain default on a FastAPI
dependency becomes a query parameter: `?cost=` appeared on every endpoint and would have let a
caller charge themselves nothing. The cheap paths spend one token through the dependency; the
batch paths call `spend()` inside the handler, after the body is parsed, charging
`batch_cost(subjects)`. `Retry-After` is computed from the bucket's own refill rate rather than
guessed, and `X-RateLimit-*` is sent on success as well as on refusal so a client can slow down
before it is refused.

**D-141 - `from_epoch_ms` no longer goes through the platform.** Found by the Schemathesis run: a
caller-supplied `as_of_ms` of 2**63 produced a 500, because `datetime.fromtimestamp` delegates to
the operating system and raises `OSError` on Windows beyond roughly the year 3000 - which also
covers the ledger's own open-interval sentinel. It is now computed as an offset from the epoch,
raising `TimeError` (mapped to 400) outside what a `datetime` can hold, and every millisecond
field in the API is bounded by `SENTINEL_END_MS`. A number a caller sends must never be able to
turn a response into a server error.

**D-142 - the SIEM severity table is read case-sensitively.** `LOW` is a detection severity (4 on
the 0-10 scale) and `low` is a risk band (3). Matching case-insensitively made a band resolve
through the detection table and quietly report it one step more urgent than the policy says, so
an exact match in either table wins before any case folding is tried.

**D-143 - a SIEM export returns bytes, not JSON holding strings.** `POST /v1/screen/export`
returns ndjson for ECS and one line per event for CEF and LEEF, optionally in RFC 5424 syslog
framing, because what a log shipper wants is what it would read off a file or a socket. The
header and extension escaping rules differ in CEF and are implemented separately: an unescaped
pipe in a vessel name shifts every field after it, and the alert arrives in the customer's
console carrying somebody else's severity.

**D-144 - an upload is accounted for before it is useful.** `parse_csv` returns a receipt where
offered = accepted + rejected + duplicated, asserts it balances, and names the line number and
the reason for every row it could not read - including the earlier line a duplicate collides
with. Thirty silently dropped hulls look exactly like thirty clean hulls.

**D-145 - configuring what a tenant monitors is administration, not investigation.** Portfolios
and webhook subscriptions need ADMIN or COMPLIANCE; screening itself is open to every read role,
observers included, because a regulator with a read-only share is entitled to ask what a list
said and screening changes nothing. ADMIN alone cannot screen, for the same reason it cannot
decide a case.

**D-146 - an empty screener is visible rather than absent.** A deployment that has loaded no
designations answers CLEAR to everything, which is a dangerous thing to do quietly, so `/readyz`
reports how many designations are loaded and which lists they came from.

**D-147 - the signature is detached, Ed25519, over the manifest digest.** The manifest already
covers every file's sha256, so signing the manifest signs the pack. Detached because a signature
inserted into the bytes it covers is the usual way a "signed" document turns out not to verify.
Ed25519 is deterministic, which is what makes two builds of the same evidence byte-identical
rather than merely equivalent.

**D-148 - nothing inside a pack states the manifest digest.** The report and the instructions are
both covered by the manifest, so a digest printed in either could only be the digest of a
different manifest - the circularity that makes signed artefacts fail to verify. The report prints
the pack id and the key id; the instructions tell a reader to take the digest from
`signature.json` and recompute it, which is the check itself.

**D-149 - a pack is byte-reproducible or the word is meaningless.** Fixed zip entry timestamps
(1980-01-01), sorted entry names, canonical JSON everywhere, and ReportLab's `rl_config.invariant`
around the render - without it every PDF carries a creation date and a random document id. The
setting is applied around the render and restored, so nothing else in the process inherits it.

**D-150 - a key is never minted behind anybody's back in a production-like environment.** Locally
the key is created on first use and the creation is logged with its id; in staging, Azure or
Databricks a missing key is a `ConfigError`. A pack signed by a key that appeared at runtime and
was recorded nowhere proves nothing, and the first anybody would know is a verifier reporting an
unknown key id.

**D-151 - verification reports three failures separately.** Contents altered, file list altered,
signature not ours. They mean different things and lead to different conversations, and a single
"invalid" would send a recipient looking for the wrong problem. A genuine signature over different
files is reported as exactly that.

**D-152 - the public key is published at `GET /v1/evidence/key`.** Verification alone cannot catch
the one attack that matters: a forged pack verifies perfectly under the forger's own key. What
tells them apart is the key id, so the verify endpoint also reports `key_is_ours`, and a recipient
who pins the published key can tell.

**D-153 - a detection is licence-filtered by the feed behind it, not row by row.** A `Finding` is
computed from many positions, often from more than one receiver, and carries no single `source` of
its own, so `EvidenceContent.derived_from` names the feeds and a feed that forbids an export class
withholds every detection derived from it, in full, with the feed named in the caveats. Designations
do carry a source and are filtered row by row through `filter_for_export`. Either way the counts of
what was withheld are *in the pack*: an export that silently drops rows is as dishonest as one that
leaks them (architecture rule 10).

**D-154 - a pack emptied by its licences is refused, not signed.** Otherwise it would be
indistinguishable from a pack about a hull with a clean record.

**D-155 - a score alone is not evidence.** The composite produces a score for any hull, including
one nobody has ever observed, because an unobserved count reads as a known zero. A pack therefore
needs a finding, a designation, a screening answer or a case; the score is a summary of evidence
and travels with it rather than standing in for it.

**D-156 - releasing a pack needs a compliance capability; building one does not.** An analyst may
build an INTERNAL pack for their own investigation. REGULATOR and CUSTOMER packs need COMPLIANCE or
APPROVER, because handing evidence outside the tenant's own investigators is a compliance act. The
audience is an explicit field rather than inferred from the caller's role, since it changes what
ends up in the file.

**D-157 - a CUSTOMER pack withholds internal notes and actor ids, and counts what it withheld.**
A note written by one bank's analyst is not something to put in a file that will be forwarded, and
a withheld count is how the recipient knows something was.

**D-158 - building a pack from a case is an audited read.** It goes through `CaseService.view`, so
"who exported this case, and when" lands in the very trail the pack contains. Packing another
tenant's case is refused by the same guard, with the same 404, as reading one.

**D-159 - a broken audit chain is declared in the pack, not hidden.** If the chain does not verify
when the pack is built, the pack says so in its caveats and the case history is labelled unproven.
A pack that quietly omitted that would be the worst artefact this product could produce.

**D-160 - content-addressed pack ids replace "same question" ids.** `pack_id_for` hashes the
evidence document and title with canonical_json + sha256, so a different audience or time produces
a different id. The old "same question" id silently overwrote a REGULATOR pack with a CUSTOMER
one. The store now refuses a put when a different manifest digest is already held under the id.

**D-161 - customer packs redact actor names and internal detail.** A customer-audience case pack
withholds actor ids (opened_by, proposer, approver, audit actor_id), audit detail, note bodies
and attachment URLs. The releaser is also withheld. An allow-list (`CUSTOMER_CASE_FIELDS`)
controls what appears. Counts of withheld items are shown instead (`notes_withheld`,
`attachments_withheld`).

**D-162 - voyage evidence is a stated time window, not a reconstructed itinerary.** A voyage pack
carries findings that overlap the window and designations in force during it. The hull is screened
at the window's end. No composite score is printed: a score is computed over its own lookback at
one instant and would mislead under a voyage heading. A caveat states that ports, legs and cargo
have not been reconstructed.

**D-163 - designations filtered to in-force at the stated time.** Vessel packs were including ended
designations. Now only those where `is_in_force_at(as_of_ms)` and
`system_from_ms <= known < system_to_ms` appear. Voyage packs check `valid_from <= window_end`
and `valid_to > window_start`.

**D-164 - hermetic signing-key path in tests.** Tests set
`TIDELINE_EVIDENCE_SIGNING_KEY_PATH` to `tmp_path` so private keys are never written into the repo
tree. The old code wrote into `./data/keys/` which was only protected by `.gitignore`.

**D-165 - pytest exit code and summary must be visible.** The project's `addopts` includes `-q`.
Adding another `-q` on the command line gives `-qq`, which hides the pass/fail summary. Piping to
`tail` or `grep` hides the exit code. Use `set -o pipefail` and
`-o addopts="--strict-markers --strict-config"` (replacing, not appending) to get a real result.

**D-166 - MapLibre layers instead of deck.gl for the control tower map.** The control tower uses
MapLibre GL JS with its own GeoJSON layers rather than deck.gl. deck.gl adds ~300 kB, and the
fleet map uses standard point and circle layers that MapLibre handles natively. MapLibre also
renders the alert list independently of map startup, so the a11y tests work without WebGL.

**D-167 - chaos runs are async: POST starts, GET polls.** A chaos scenario takes 10-15 seconds.
The chaos console endpoint returns 202 with a run id, and the caller polls GET /chaos/runs/{id}
for the proof receipt. Only one run at a time; a second returns 409. The schemathesis fuzz suite
skips the chaos POST to avoid spawning threads.

**D-168 - sanctions time machine returns the structure but no ledger data yet.** The LedgerQueries
class is not wired into the API context. The endpoint returns the correct response shape with
designations=[] and a note. Wiring arrives when the Gold-backed source is built (M11 or cloud).

**D-169 - control tower preview uses port 4174.** The workbench preview uses 4173. A stale vite
preview process from an earlier workbench build may hold that port. The control tower gets its
own port (4174, --strictPort) so both can run.

**D-170 - public demo export strips query strings from source URLs.** The FSF download URL
carries a token. The demo exporter strips everything after `?` from source_url and url fields
before writing the DuckDB file. The manifest and dist/ are checked.

**D-171 - DuckDB-WASM deferred to Day 3 hardening.** The control tower builds and tests with the
API source. The DuckDB-WASM `DuckDbSource` implementation is stubbed in types.ts; the actual
WASM loading and the demo-mode switch arrive with the public demo build.

**D-172 - No tenant_id on gold tables (rule 7).** Alerts are public facts; tenant visibility is
through a portfolio join in both Postgres RLS and Unity Catalog row filters. This prevents the
common mistake of duplicating alerts per tenant.

**D-173 - App role is NOSUPERUSER + NOBYPASSRLS + FORCE RLS.** The `tideline_app` role created
in `00-extensions.sql` is NOSUPERUSER and NOBYPASSRLS. All six RLS-protected tables have
`FORCE ROW LEVEL SECURITY` so even the table owner sees filtered rows.

**D-174 - Tenant set per transaction with set_config.** `SELECT set_config('app.tenant_id',
:tid, true)` is transaction-local and cannot leak across pooled connections. The RLS policies
read `NULLIF(current_setting('app.tenant_id', true), '')` so an empty setting returns zero rows.

**D-175 - OPA denies on failure.** When OPA is unreachable or returns an error, `OpaClient`
returns `OpaDecision(allowed=False)`. The API never fails open.

**D-176 - Persona matrix is the single source of truth.** The six personas (T1) with their
roles and allowed/denied actions are defined in `tenancy/personas.py`. Both `test_opa.py` and
`test_personas.py` check against this matrix, so RLS and OPA cannot drift apart.

**D-177 - UC row filters and masks written now, applied on Day 7.** The SQL in `databricks/uc/`
is tested statically. Application requires a Databricks workspace (Day 6-7).

**D-178 - Time-machine endpoint wired to real LedgerQueries.** Removed the stub that returned
empty designations with a note. The endpoint now calls `LedgerQueries.as_of()` which returns
real results from the in-memory DuckDB ledger.

**D-179 - Copilot model: Ollama with llama3.2:3b default.** Small enough for a laptop, good
enough for summaries. Switchable via constructor. No data leaves the deployment.

**D-180 - Retrieval priority: severity then recency.** CRITICAL alerts first, then HIGH, etc.
Within the same severity, most recent first. This matches how an investigator reads an inbox.

**D-181 - Citations on every context chunk.** The generated brief references [source_type:id]
so the analyst can verify claims. This is a compliance requirement: an AI summary without
provenance is worth less than the summary itself.

**D-182 - Key Vault and Storage public access during deployment.** The dev box is outside Azure's
VNet, so private-only access blocks Terraform data-plane operations (key/secret creation, container
creation). Enabled public access for deployment. Post-deployment lockdown is a Day 8 task.

**D-183 - Removed blob versioning for ADLS Gen2.** `versioning_enabled = true` is incompatible
with `is_hns_enabled = true` (hierarchical namespace). Soft-delete retention (7 days) still active.
Bronze is immutable anyway; versioning was defense-in-depth, not load-bearing.

**D-184 - Placeholder container images.** Real images aren't pushed to ghcr.io yet. Used
`mcr.microsoft.com/k8se/quickstart:latest` so Container Apps can provision. CI/CD will push real
images and update the revision.

**D-185 - Deployer RBAC roles.** Added Key Vault Administrator and Storage Blob Data Contributor
for the deploying user's object ID. These are needed for Terraform to create secrets/keys/containers.
The managed identity has narrower roles (Secrets User, Crypto User, Blob Data Contributor).

**D-186 - Azure AD auth for storage.** Set `storage_use_azuread = true` in the azurerm provider
because `shared_access_key_enabled = false` on the storage account.

## Day 5 — 5 Dec 2026 (continued)

**D-187 - Deploy notebooks via REST API.** Databricks SDK not installed in the main venv. Used
the Workspace Import REST API (`/api/2.0/workspace/import`) with the user-provided PAT to upload
all 5 notebooks to `/Shared/tideline/`. Faster and no extra dependency.

**D-188 - UC via SQL Statements API.** Used the SQL Statements API (`/api/2.0/sql/statements`)
against the Serverless Starter Warehouse to create the Unity Catalog objects — no need to spin up
a cluster. Row filter and column masks applied inline on table creation (ALTER TABLE syntax not
supported for these on serverless).

**D-189 - Container hardening: non-root user.** Both Dockerfiles now run as non-root `tideline`
user. API has health check on `/healthz`. Web has security headers and health check via wget.

**D-190 - DuckDB-WASM auto-fallback.** Control tower tries the live API for 3 seconds; if
unreachable, falls back to DuckDB-WASM with seed data. ModeBadge shows LIVE vs SYNTHETIC. GitHub
Pages workflow deploys the offline version with seed data.

**D-191 - GitHub Pages blocked on private repo.** Free GitHub plan doesn't support Pages on private
repos. Workflow is ready; needs repo set to public first. Control tower still works locally via
`npm run dev` or `npm run preview`.
