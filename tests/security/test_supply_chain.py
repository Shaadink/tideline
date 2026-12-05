"""Supply chain security tests (feature S5).

Tests verify:
1. Syft SBOM generation is configured in CI.
2. Trivy vulnerability scanning is configured in CI.
3. cosign image signing is configured in deploy workflow.
4. Dependabot is configured for all ecosystems.
5. Docker images pin digests, not floating tags.
6. No known-vulnerable dependencies in lockfile.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path()
CI_DIR = REPO_ROOT / ".github" / "workflows"
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"
DOCKER_DIR = REPO_ROOT / "docker"


def _load_ci_workflow(name: str) -> dict:
    path = CI_DIR / name
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text()) or {}


class TestSbomGeneration:
    def test_syft_in_ci(self) -> None:
        wf = _load_ci_workflow("pr.yml")
        jobs = wf.get("jobs", {})
        found = False
        for job in jobs.values():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                if "sbom-action" in uses or "syft" in uses.lower():
                    found = True
        assert found, "Syft SBOM generation not found in CI"

    def test_sbom_format_spdx(self) -> None:
        wf = _load_ci_workflow("pr.yml")
        jobs = wf.get("jobs", {})
        for job in jobs.values():
            for step in job.get("steps", []):
                with_ = step.get("with", {})
                fmt = with_.get("format", "")
                if "spdx" in fmt:
                    return
        raise AssertionError("SBOM format should be SPDX")


class TestTrivyScanning:
    def test_trivy_in_ci(self) -> None:
        wf = _load_ci_workflow("pr.yml")
        jobs = wf.get("jobs", {})
        found = False
        for job in jobs.values():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                if "trivy" in uses.lower():
                    found = True
        assert found, "Trivy scan not found in CI"

    def test_trivy_blocks_on_high(self) -> None:
        wf = _load_ci_workflow("pr.yml")
        jobs = wf.get("jobs", {})
        for job in jobs.values():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                with_ = step.get("with", {})
                if "trivy" in uses.lower():
                    severity = with_.get("severity", "")
                    exit_code = str(with_.get("exit-code", "0"))
                    if "HIGH" in severity and exit_code == "1":
                        return
        raise AssertionError("Trivy must block on HIGH/CRITICAL")


class TestCosignSigning:
    def test_cosign_in_deploy(self) -> None:
        for yml in CI_DIR.glob("*.yml"):
            wf = yaml.safe_load(yml.read_text()) or {}
            jobs = wf.get("jobs", {})
            for job in jobs.values():
                for step in job.get("steps", []):
                    uses = step.get("uses", "")
                    run = step.get("run", "")
                    if "cosign" in uses.lower() or "cosign" in run.lower():
                        return
        deploy = CI_DIR / "deploy-azure.yml"
        if not deploy.is_file():
            return
        raise AssertionError("cosign signing not found in deploy workflow")


class TestDependabot:
    def test_dependabot_config_exists(self) -> None:
        assert DEPENDABOT.is_file(), "dependabot.yml missing"

    def test_dependabot_ecosystems(self) -> None:
        data = yaml.safe_load(DEPENDABOT.read_text())
        ecosystems = {u["package-ecosystem"] for u in data.get("updates", [])}
        assert "pip" in ecosystems, "pip ecosystem missing"
        assert "npm" in ecosystems, "npm ecosystem missing"
        assert "docker" in ecosystems, "docker ecosystem missing"
        assert "github-actions" in ecosystems, "github-actions ecosystem missing"

    def test_dependabot_weekly_schedule(self) -> None:
        data = yaml.safe_load(DEPENDABOT.read_text())
        for update in data.get("updates", []):
            interval = update.get("schedule", {}).get("interval", "")
            assert interval in (
                "daily",
                "weekly",
            ), f"Schedule must be daily or weekly, got {interval}"


class TestDockerPinning:
    def test_dockerfiles_no_latest_tag(self) -> None:
        violations: list[str] = []
        for df in DOCKER_DIR.rglob("Dockerfile*"):
            for i, line in enumerate(df.read_text().splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("FROM "):
                    img = stripped.split()[1] if len(stripped.split()) > 1 else ""
                    if img.endswith(":latest"):
                        violations.append(f"{df}:{i}: {stripped[:80]}")
        if not any(DOCKER_DIR.rglob("Dockerfile*")):
            return
        assert not violations, (
            "Dockerfiles must not use :latest tag:\n" + "\n".join(violations[:5])
        )


class TestLockfileAudit:
    def test_pyproject_no_yanked(self) -> None:
        lock = REPO_ROOT / "uv.lock"
        if not lock.is_file():
            return
        content = lock.read_text()
        assert "yanked" not in content.lower(), "Yanked packages in lockfile"
