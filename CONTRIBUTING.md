# Contributing to TIDELINE

## Ground rules

1. **Never stub, fake or mock in production code.** A feature is not done until its tests pass.
   `TODO.md` records the test files that prove each feature; add yours there.
2. **Honesty labels are mandatory.** Generated data is `SYNTHETIC`. An unmeasured number is
   `[TARGET]`. A number measured on a laptop is `[LOCAL]`; in Azure, `[AZURE]`; on Databricks,
   `[DATABRICKS]`; arithmetic on top of those is `[EXTRAPOLATED]`. CI enforces this
   (`scripts/check_honesty_labels.py`).
3. **Business logic is pure.** Put decisions in pure functions over plain models; keep Spark,
   Kafka, HTTP and SQL at the edges. That is what lets the whole correctness suite run without a
   JVM (see `docs/adr/0003-pure-python-core.md`).
4. **Never overwrite data.** Corrections are new versions with `valid_*` and `system_*` times.
5. **Never drop a row silently.** Every delivery gets exactly one disposition.
6. **Determinism.** Seed everything. No `datetime.now()` in business logic — take a clock
   parameter. No `sleep()` in tests — advance the clock.

## Setting up

```bash
cp .env.example .env
make install          # uv sync --all-extras + pre-commit install
make up-core          # Redpanda, MinIO, Postgres, Spark
make bootstrap
make test
```

## Before you push

```bash
make lint             # ruff check + format check
make type             # mypy (strict on ingest|streaming|detect|ledger|oracle|tenancy)
make contracts        # contract compatibility gate
make test             # JVM-free suite
```

`make day-gate` runs all four. Pre-commit runs ruff, mypy, gitleaks, the contract gate and the
honesty check on staged files.

## Quality gates (CI blocks on these)

| Gate | Threshold |
|---|---|
| core package coverage (`ingest`, `streaming`, `detect`, `ledger`, `oracle`, `tenancy`) | >= 90% |
| overall coverage | >= 80% |
| mutation score on `src/tideline/detect` | >= 70% |
| Trivy / Semgrep high + critical findings | 0 |
| chaos scenarios 1–11 | green, 3 consecutive runs |

## Test layout

| Directory | Mark | What belongs there |
|---|---|---|
| `tests/unit` | `unit` | pure functions, one module each, no I/O |
| `tests/property` | `property` | Hypothesis: hashing, dedup, conservation, interval algebra |
| `tests/clock_advance` | `clock` | timers driven by an injected clock, never `sleep` |
| `tests/contract` | `contract` | envelope schemas and the compatibility gate |
| `tests/integration` | `integration` | testcontainers (Postgres, Redpanda, MinIO) |
| `tests/chaos` | `chaos` | scenarios with three-pillar proofs and receipts |
| `tests/security` | `security` | one negative test per persona, per boundary |
| `tests/api` | `api` | FastAPI + Schemathesis |
| `tests/e2e` | `e2e` | Playwright, including the Arabic RTL path |
| `tests/load/k6` | — | k6 scripts |

## Commits and branches

Conventional commits, one logical module per commit:

```
feat(ingest): canonical envelope with deterministic event_id
fix(detect): dark-gap retraction must not reopen a closed window
test(chaos): scenario 4 spoof flood hot-key proof
docs(adr): 0004 bitemporal ledger model
```

Types: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `build`, `ci`, `chore`.
Scopes follow the package names. Tag day ends (`day-1`), releases (`v0.9.0-rc`, `v1.0.0`).

## Architecture decisions

Anything structural gets an ADR in `docs/adr/` using the existing template, including a
**revisit trigger**. Smaller autonomous choices go in `DECISIONS.md` as a `D-nnn` line.

## Code style

Python 3.12, full type hints, Pydantic at every boundary, no bare `except`, structured logs with
trace ids, config only from environment or config files. SQL lives in `.sql` files and is always
parameterised. TypeScript strict mode; every user-visible string goes through i18n (English and
Arabic); UI must meet WCAG 2.1 AA. Every public function has a one-line docstring; every module
gets a line in the relevant `docs/` page.

## Reviewers

Design partners review product behaviour and UI wording, not infrastructure. Give them the
workbench and the control tower, the storyline in `demo/storyline.md`, and ask for the three
things that confused them most.
