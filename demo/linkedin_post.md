# LinkedIn Post — TIDELINE Launch

## Post text (max 3,000 chars)

I built a maritime sanctions intelligence platform in 12 days. Solo. Here's what it does and how I proved it works.

**The problem**
Banks, insurers and ports screen thousands of vessels against sanctions lists every day. Most tools check a name against a list and call it done. That misses the vessels that go dark, change identity, transfer cargo at sea, or get designated after a payment was already cleared.

**What TIDELINE does**
- Ingests live AIS positions from 4 free feeds and 4 government sanctions lists (OFAC, UK, EU, UN)
- Detects 11 suspicious behaviours: going dark, spoofing, STS transfers, draught changes, identity cloning and more
- Keeps a bitemporal sanctions ledger — answers "what did we know then about what was true then"
- Scores vessel and voyage risk with full factor breakdown
- Serves an investigator workbench, screening API, signed evidence packs and a control tower

**How I proved it works**
Not "it passes tests". It proves itself:
- 3,154 tests (unit, property, contract, security, API, chaos, e2e)
- 11 chaos scenarios including 6-hour blackouts, identity collisions and 5x load surges
- Three-pillar proof on every run: 0 unaccounted events, 0 duplicate effects, oracle parity
- Independent DuckDB oracle reads only the truth ledger, never pipeline output
- Hash-chained proof receipts — tamper-evident, not tamper-proof (honestly labelled)

**Measured, not claimed** [LOCAL]
- Chaos scenario s04 (blackout + retraction): run 0.52s, prove 5.45s
- 4 sanctions lists fetched live, 8,738 designated subjects parsed with 0 rejected
- Every number labelled: [LOCAL] for measured locally, SYNTHETIC for generated data, [TARGET] for not yet measured

**What it cost**
$0 so far. Free AIS feeds, free sanctions lists, open-source everything. Azure deployment budget: $180 hard cap with a $170 kill switch.

**The stack**
Python 3.12, FastAPI, Spark 4, Delta Lake, PostgreSQL + RLS, Valkey, Keycloak, Redpanda, DuckDB, LightGBM, React + TypeScript (en/ar), Terraform, GitHub Actions, OTel + Grafana. Full list in the repo.

**What's honest about it**
- 5 paid capabilities replaced by free substitutes behind switchable adapters (see LIMITATIONS.md)
- Synthetic data is labelled SYNTHETIC everywhere it appears
- Port state detentions use a sample, not a live feed (the MoU publishes HTML, not data)
- The model is trained on synthetic labels and says so in every output
- No ML in the streaming hot path — rules decide, models assist async

Built with Claude Code as my implementation partner.

Demo + repo link in comments.

---

#sanctions #maritime #compliance #fintech #aml #shipping #darkfleet #python #opensource #solofounder

## Carousel slides (5 images, text overlay)

**Slide 1** (Fleet Map)
> "Watching 400K vessels for 11 suspicious behaviours"

**Slide 2** (Vessel 360)
> "Risk score 78/100 — every factor explained"

**Slide 3** (Time Machine)
> "What did we know then? Bitemporal sanctions lookback"

**Slide 4** (Chaos Console)
> "Break My Pipeline: 0 unaccounted, 0 duplicates, oracle PASS"

**Slide 5** (Evidence Pack)
> "Signed, reproducible, byte-identical on rebuild"
