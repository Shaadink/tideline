# Model card — TIDELINE risk scoring (feature M6)

Two things produce a number in this package, and they are not equally trustworthy. This card
describes both, and says plainly which one a decision may rest on.

| | Composite score | Assisting model |
|---|---|---|
| Identifier | `composite/1` (`weights.yaml`) | LightGBM binary classifier (`train.py`) |
| Status | **Decision of record** | **Advisory only** |
| Published to API / UI / evidence packs | Yes | Only as a labelled second opinion |
| Fitted to data | No — a declared policy | Yes — to `SYNTHETIC` labels |
| Explanation | Contributions that sum to the score exactly | SHAP (`pred_contrib`), exact for the tree |

Architecture rule 8 is the reason for that split: no model decides anything in TIDELINE. Rules
detect, a declared policy scores, and the model exists to help an analyst choose which of two
hundred elevated hulls to open first.

## 1. The composite score

### What it is

A deterministic weighted sum over 17 factors drawn from a 36-feature vector
(`features.py`), scaled to 0–100 and banded. Version, weights, bands and shaping constants all
live in `src/tideline/scoring/weights.yaml`; nothing is hard-coded in Python. Total weight is
142.0.

| Band | From |
|---|---|
| minimal | 0 |
| low | 25 |
| elevated | 50 |
| high | 70 |
| severe | 85 |

### Factors and weights (`composite/1`)

| Factor | Weight | Feature |
|---|---|---|
| direct_designation | 34.0 | `designations_direct` |
| going_dark | 12.0 | `count_dark_gap` |
| vessel_measure | 10.0 | `vessel_specific_measures` |
| position_spoofing | 10.0 | `count_spoof_jump` |
| identity_clone | 9.0 | `count_identity_clone` |
| ownership_exposure | 8.0 | `linked_designations` |
| ship_to_ship | 8.0 | `count_sts_meeting` |
| identity_change | 7.0 | `count_identity_change` |
| detentions | 7.0 | `psc_detentions` |
| corroborating_lists | 6.0 | `designation_lists` |
| dark_radar_contact | 6.0 | `count_dark_sar` |
| behaviour_variety | 6.0 | `distinct_behaviours` |
| draught_shift | 5.0 | `count_draught_shift` |
| regional_ban | 5.0 | `psc_banned` |
| identity_doubt | 4.0 | `identity_doubt` |
| loitering | 3.0 | `count_loitering` |
| zone_entry | 2.0 | `count_zone_entry` |

A direct designation dominates deliberately: it is a legal fact published by a government, and
no amount of inferred behaviour should outrank it. An ownership path, by contrast, is a lead —
it is weighted at 8.0, multiplied by the path confidence, and never counted as a designation.

### Shaping

- `saturate(v, full_at) = 1 - exp(-v / full_at)` — the second dark gap matters less than the
  first, and no single factor can be driven to dominance by repetition.
- `decay(age, half_life) = 0.5 ** (age / half_life)` with a 120-day half-life on behaviour —
  a gap from last March is not today's gap.
- Counting window: 365 days by default, closed at both ends in valid time.

### Unknown is not zero

A factor whose feature is unknown contributes `unknown_share` (0.35) of its weight: neutral, not
absent. Scoring a hull nobody ever inspected as if it were inspected and clean would reward
precisely the fleet this product exists to find. Every score carries its `unknown_features` list
and a note saying so, so a low score built on ignorance cannot be mistaken for a low score built
on evidence.

### Bitemporality

A score is computed *as at* a moment in valid time and *known at* a moment in system time, and
both travel on the row. Re-asking the same question with the same two timestamps returns the same
score for ever, which is what makes a score re-provable after a restatement.

### Reconciliation

`RiskScore.reconciles(policy)` is true when the contributions add to the published score within
1e-9. A breakdown that does not reconcile is worse than no breakdown, because it invites the
reader to trust it. The property is asserted in the tests, not merely offered.

### Intended use / out of scope

Intended: triage and prioritisation of hulls for human review; an input to a screening decision
a person signs. **Out of scope:** automatic refusal of business, automatic reporting to an
authority, any legal conclusion about ownership or control, and any use of a `severe` band as
proof of sanctions breach. A designation hit is evidence; a composite score is an opinion with
its arithmetic shown.

## 2. The assisting model

- **Algorithm:** LightGBM, binary objective, 120 rounds, 31 leaves, learning rate 0.05.
- **Determinism:** `deterministic`, `force_row_wise`, `num_threads: 1`, seed 20261202. Two runs
  over the same rows produce the same model string.
- **Inputs:** the same 36-feature vector; unknown features are NaN, never 0.0, so the library
  learns a split for "we do not know".
- **Labels:** `SYNTHETIC`. Dispositions planted by the chaos generator (`label_from_findings`
  and the scenario truth ledger). **TIDELINE has no real closed cases: nobody has used it yet.**
- **Metrics:** in-sample AUC only, on generated rows. It is reported because a collapse in it
  means the features never reached the model, and for no other reason. It is not a measure of
  real-world performance, and no held-out generalisation claim is made or implied.
- **Registry:** MLflow, optional. Training works with no server; a logging failure never fails a
  run that has produced a model. MLflow 3 refuses the old `./mlruns` file store, so local runs use
  a SQLite backend (`sqlite:///mlflow.db`); the `ml` compose profile already serves that.

### What the model may and may not be used for

May: rank a queue; raise a flag when it disagrees with the composite by two bands or more, which
is a prompt for an analyst, not a finding.

May not: appear as a score anywhere a person could mistake it for the composite; appear in an
evidence pack as a reason; be cited to a customer or a regulator; run in the streaming hot path.
`SecondOpinion.is_advisory_only` is true for as long as `label_fidelity is SYNTHETIC`, and
`score_rows()` — what the API and evidence packs publish — contains no model output at all.

### Known biases and failure modes

1. **It learns the generator.** Fitted to chaos labels, it reproduces the generator's idea of a
   suspicious hull, including its gaps. This is the dominant limitation and no amount of tuning
   touches it.
2. **Reporting bias in the features.** Detections require reception. Hulls in well-covered
   waters accumulate findings faster than identical hulls off West Africa, so both methods
   under-score where terrestrial AIS coverage is thin. Satellite AIS would narrow this and is
   licensed (LIMITATIONS.md item 1).
3. **Inspection bias.** `psc_detentions` exists only for hulls that were inspected. The unknown
   path is neutral rather than clean, which limits but does not remove the effect.
4. **Flag and ownership opacity.** Ownership exposure depends on a free graph; a hull behind a
   nominee chain looks clean to both methods.
5. **No calibration claim.** The model's probability is a ranking signal. It is not a probability
   of sanctions breach and must not be rendered as one.

## 3. Replacing synthetic labels with real ones

When analyst dispositions exist, `build_dataset` refuses to mix provenances — a model fitted to
both generated and real labels is a model nobody could describe. The path is: train on
`OFFICIAL_REGISTER`/reviewed labels only, then `is_synthetic` becomes false, `is_advisory_only`
becomes false of its own accord, and this card is rewritten with a held-out evaluation. Until
then every artefact says `SYNTHETIC`, loudly and in several places, by design.

## 3b. Drift

`drift.py` compares a current population against a reference one and reports, never acts:

- **Feature drift** by population stability index over the reference sample's own quantile bins
  (`stable` < 0.10, `moving` < 0.25, `shifted` at or above). PSI rather than a hypothesis test,
  because the question is whether the shape moved enough to matter, not whether a larger sample
  can detect a difference.
- **Unknown-rate drift**, reported separately. A feature can hold its distribution while the
  share of hulls for which it is unknown doubles: that is coverage loss, it moves every score
  towards the neutral unknown contribution without moving a value, and it is a reason to inspect
  a feed rather than to re-read the weights. The report says which.
- **Band mix**, the output side: a `severe` share that triples has either found a fleet or
  stopped discriminating, and only a person can say which.

PSI is computed in-repo so a number in a report does not depend on which library version was
installed that day. Evidently stays in the environment for exploratory notebooks and is
deliberately not on this code path.

## 4. Tests

`tests/unit/test_features.py`, `tests/unit/test_composite_score.py`,
`tests/unit/test_train_smoke.py`, `tests/unit/test_explain.py`,
`tests/unit/test_drift.py`.
