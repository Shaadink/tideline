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
