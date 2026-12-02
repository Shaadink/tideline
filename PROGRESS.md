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

**Next:** finish module 1 (compose with 4 profiles, service configs, `pr.yml`, docs skeleton,
git init + first commit), then module 2 (contracts, envelope, validate, quarantine, licences).

**Blockers:** none.
