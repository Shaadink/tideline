# TIDELINE Makefile — every target is free and local.
SHELL := /bin/bash
.DEFAULT_GOAL := help
COMPOSE := docker compose -f docker/compose.yml
UV := uv
# This machine's Application Control policy blocks uv's own venv launcher (D-016), so the
# virtualenv is created with the stdlib `venv` module and uv only installs into it.
VENV := .venv
VPY := $(VENV)/Scripts/python
PY := $(VPY)
PYTEST := $(VPY) -m pytest
RUFF := $(VPY) -m ruff
MYPY := $(VPY) -m mypy
EXTRAS := dev,api,otel,kafka,ml,spark

.PHONY: help install lint fmt type test test-unit test-fast test-chaos test-security test-api \
	cov mutate up-core up-app up-obs up-ml down nuke ps logs ingest-live replay chaos proof \
	oracle bootstrap contracts hooks sbom scan web-install web-build web-dev e2e load clean \
	day-gate guard-iac spark-check

help:
	@echo "TIDELINE targets:"
	@grep -hE '^[a-zA-Z_-]+:' $(MAKEFILE_LIST) | cut -d: -f1 | sort -u | sed 's/^/  make /'

install:
	python -m venv $(VENV)
	$(UV) pip install --python $(VPY) -e ".[$(EXTRAS)]"
	-$(VPY) -m pre_commit install

hooks:
	$(VPY) -m pre_commit install

lint:
	$(RUFF) check src tests demo scripts
	$(RUFF) format --check src tests demo scripts

fmt:
	$(RUFF) format src tests demo scripts
	$(RUFF) check --fix src tests demo scripts

type:
	$(MYPY)

test:
	$(PYTEST) -m "not integration and not e2e and not spark and not slow"

test-unit:
	$(PYTEST) tests/unit tests/property tests/clock_advance

test-fast:
	$(PYTEST) tests/unit

test-chaos:
	$(PYTEST) tests/chaos

test-security:
	$(PYTEST) tests/security

test-api:
	$(PYTEST) tests/api

cov:
	$(PYTEST) -m "not integration and not e2e and not spark and not slow" \
		--cov=src/tideline --cov-report=term-missing --cov-report=xml --cov-report=html

mutate:
	$(VPY) scripts/mutation_gate.py --paths src/tideline/detect --min-score 70

contracts:
	$(PY) contracts/check_compat.py --all

bootstrap:
	$(PY) -m tideline.cli bootstrap

up-core:
	$(COMPOSE) --profile core up -d
	@$(MAKE) --no-print-directory ps

up-app:
	$(COMPOSE) --profile core --profile app up -d
	@$(MAKE) --no-print-directory ps

up-obs:
	$(COMPOSE) --profile obs up -d

up-ml:
	$(COMPOSE) --profile ml up -d

down:
	$(COMPOSE) --profile core --profile app --profile obs --profile ml down

nuke:
	$(COMPOSE) --profile core --profile app --profile obs --profile ml down -v

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f $(S)

ingest-live:
	$(PY) -m tideline.cli ingest-live --source $(or $(SRC),digitraffic)

replay:
	$(PY) -m tideline.cli replay --source $(or $(SRC),dma) --speed $(or $(SPEED),1)

# MSYS_NO_PATHCONV: Git Bash rewrites arguments that look like absolute paths, so a container
# path becomes C:/Program Files/Git/opt/... before docker ever sees it (D-106).
spark-check:
	MSYS_NO_PATHCONV=1 docker exec tideline-spark /opt/spark/bin/spark-submit 	  --master "local[1]" /opt/tideline/healthcheck.py

chaos:
	$(PY) -m tideline.cli chaos --scenario $(or $(S),s01)

proof:
	$(PY) -m tideline.cli proof

oracle:
	$(PY) -m tideline.cli oracle

guard-iac:
	$(PY) scripts/check_iac_cost_guard.py

sbom:
	syft dir:. -o spdx-json=demo/proof/sbom.spdx.json

scan:
	-trivy fs --severity HIGH,CRITICAL .
	-gitleaks detect --no-banner
	-semgrep --config auto --error

web-install:
	cd web/workbench && npm install
	cd web/control-tower && npm install

web-build:
	cd web/workbench && npm run build
	cd web/control-tower && npm run build

web-dev:
	cd web/workbench && npm run dev

e2e:
	cd web/workbench && npx playwright test

load:
	k6 run tests/load/k6/screening_smoke.js

day-gate:
	@$(MAKE) --no-print-directory lint
	@$(MAKE) --no-print-directory type
	@$(MAKE) --no-print-directory contracts
	@$(MAKE) --no-print-directory test

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage coverage.xml dist build
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
