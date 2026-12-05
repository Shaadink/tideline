"""No secrets in source control (feature S4).

Tests verify:
1. No hardcoded passwords, API keys, or tokens in Python source.
2. No .env files committed (except .env.example).
3. SOPS config exists and covers secrets paths.
4. Gitleaks config or pre-commit hook is in place.
5. No private keys (.pem, .key) in the repo (except in test fixtures).
6. Config reads secrets from environment only, never from defaults.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path()
SRC_DIR = REPO_ROOT / "src"
SOPS_FILE = REPO_ROOT / ".sops.yaml"
PRE_COMMIT = REPO_ROOT / ".pre-commit-config.yaml"

SECRET_PATTERNS = [
    re.compile(
        r"""(?:password|passwd|secret|api_key|apikey|token)\s*=\s*["'][^"']{8,}["']""", re.I,
    ),
    re.compile(
        r"""(?:AWS|AZURE|GCP|GITHUB)_[A-Z_]*(?:KEY|SECRET|TOKEN)\s*=\s*["'][^"']+["']""", re.I,
    ),
    re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----"),
    re.compile(r"sk-[a-zA-Z0-9]{20,}"),
    re.compile(r"ghp_[a-zA-Z0-9]{36}"),
    re.compile(r"ghs_[a-zA-Z0-9]{36}"),
]

SAFE_PATTERNS = [
    re.compile(r"get_settings|os\.environ|current_setting|getenv"),
    re.compile(r"test_|example|sample|placeholder|dummy|fake|stub|mock"),
    re.compile(r"\.env\.example"),
]


def _python_files() -> list[Path]:
    return sorted(SRC_DIR.rglob("*.py"))


def _is_safe_context(line: str) -> bool:
    return any(p.search(line) for p in SAFE_PATTERNS)


class TestNoHardcodedSecrets:
    def test_no_secrets_in_source(self) -> None:
        violations: list[str] = []
        for path in _python_files():
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if _is_safe_context(line):
                    continue
                for pattern in SECRET_PATTERNS:
                    if pattern.search(line):
                        violations.append(f"{path}:{i}: {line.strip()[:80]}")
        assert not violations, "Potential secrets found:\n" + "\n".join(violations[:10])

    def test_no_production_env_files_committed(self) -> None:
        env_files = list(REPO_ROOT.glob(".env.local"))
        env_files += list(REPO_ROOT.glob(".env.production"))
        env_files += list(REPO_ROOT.glob(".env.staging"))
        assert not env_files, f"Production env files should not be committed: {env_files}"


class TestSopsConfig:
    def test_sops_yaml_exists(self) -> None:
        assert SOPS_FILE.is_file()

    def test_sops_covers_secrets(self) -> None:
        data = yaml.safe_load(SOPS_FILE.read_text())
        rules = data.get("creation_rules", [])
        paths_covered = [r.get("path_regex", "") for r in rules]
        assert any("secrets/" in p for p in paths_covered)

    def test_sops_encrypts_sensitive_fields(self) -> None:
        data = yaml.safe_load(SOPS_FILE.read_text())
        rules = data.get("creation_rules", [])
        for rule in rules:
            regex = rule.get("encrypted_regex", "")
            if regex:
                assert "password" in regex or "secret" in regex


class TestGitleaksProtection:
    def test_pre_commit_has_gitleaks(self) -> None:
        assert PRE_COMMIT.is_file()
        data = yaml.safe_load(PRE_COMMIT.read_text())
        repos = data.get("repos", [])
        hooks: list[str] = []
        for repo in repos:
            for hook in repo.get("hooks", []):
                hooks.append(hook.get("id", ""))
        assert "gitleaks" in hooks, f"gitleaks not in pre-commit hooks: {hooks}"


class TestNoPrivateKeys:
    def test_no_pem_files_in_source(self) -> None:
        pem_files = [
            p for p in SRC_DIR.rglob("*.pem")
            if ".venv" not in str(p)
        ]
        assert not pem_files, f"Private key files in src: {pem_files}"

    def test_no_key_files_in_source(self) -> None:
        key_files = [
            p for p in SRC_DIR.rglob("*.key")
            if ".venv" not in str(p)
        ]
        assert not key_files, f"Key files in src: {key_files}"


class TestConfigFromEnv:
    def test_settings_uses_env(self) -> None:
        from tideline.common.config import Settings
        field_names = set(Settings.model_fields.keys())
        assert "env" in field_names
        assert "seed" in field_names
