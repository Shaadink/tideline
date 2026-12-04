"""Shared pytest fixtures for TIDELINE.

Determinism rules (CONTRIBUTING.md): no wall-clock reads in business logic, no ``sleep`` in tests.
Anything that needs "now" takes a clock; anything random takes a seed.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tideline.common.config import reset_settings

REPO_ROOT = Path(__file__).resolve().parents[1]

# A fixed reference instant used across the suite: 2026-12-02T00:00:00Z.
T0 = datetime(2026, 12, 2, tzinfo=UTC)

# The project-wide deterministic seed (mirrors TIDELINE_SEED in .env.example).
SEED = 20261202


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """Absolute path of the repository root."""
    return REPO_ROOT


@pytest.fixture(scope="session")
def t0() -> datetime:
    """The fixed reference instant used by deterministic tests."""
    return T0


@pytest.fixture(scope="session")
def seed() -> int:
    """The project-wide deterministic seed."""
    return SEED


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Keep tests off the developer's real configuration and data directory.

    Every ``TIDELINE_*`` variable from the ambient environment is removed, then a minimal,
    fully deterministic set is injected pointing at a per-test temporary directory.

    The settings cache is cleared on the way in and on the way out. Without that, the first test
    to read settings would pin its own temporary directory for the whole session, and a later test
    that writes where settings say would quietly write into another test's directory - or, worse,
    into the real one.
    """
    for key in list(os.environ):
        if key.startswith("TIDELINE_"):
            monkeypatch.delenv(key, raising=False)

    # Point the settings at a dotenv that does not exist. Stripping TIDELINE_* from the
    # environment is not enough on its own: `Settings` also reads the repository's `.env`, which
    # on a developer's machine holds real values - and, since the EU list needed one, a real
    # credential (D-118).
    monkeypatch.setenv("TIDELINE_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("TIDELINE_ENV", "test")
    monkeypatch.setenv("TIDELINE_SEED", str(SEED))
    monkeypatch.setenv("TIDELINE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TIDELINE_DUCKDB_PATH", str(tmp_path / "data" / "oracle" / "test.duckdb"))
    monkeypatch.setenv("TIDELINE_EVIDENCE_SIGNING_KEY_PATH", str(tmp_path / "keys" / "ed.pem"))
    monkeypatch.setenv("TIDELINE_LOG_JSON", "false")
    monkeypatch.setenv("TIDELINE_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("TIDELINE_OTEL_ENABLED", "false")
    monkeypatch.setenv("TIDELINE_LATENESS_MINUTES", "15")
    monkeypatch.setenv("TIDELINE_TRIGGER_SECONDS", "30")
    monkeypatch.setenv("TIDELINE_HOT_LANE_MINUTES", "14")
    monkeypatch.setenv("TIDELINE_TENANT_PSEUDONYM_SALT", "test-salt")
    reset_settings()
    yield
    reset_settings()
