"""Module 1: the repository skeleton itself is under test.

These are cheap structural guards that stop the build drifting away from the agreed layout
(master prompt section 8) and from the honesty rules. They are deliberately not clever: a missing
directory or an untracked profile should fail here rather than on day 8.
"""

from __future__ import annotations

import json
import re
import subprocess
from importlib import resources
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REQUIRED_ROOT_FILES = (
    "CLAUDE.md",
    "TODO.md",
    "PROGRESS.md",
    "DECISIONS.md",
    "README.md",
    "LIMITATIONS.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "pyproject.toml",
    "Makefile",
    ".pre-commit-config.yaml",
    ".env.example",
    ".sops.yaml",
    ".gitignore",
)

REQUIRED_PACKAGES = (
    "common",
    "ingest",
    "reference",
    "streaming",
    "detect",
    "ledger",
    "entity",
    "scoring",
    "copilot",
    "chaos",
    "oracle",
    "tenancy",
    "evidence",
    "api",
    "finops",
)

REQUIRED_TEST_DIRS = (
    "unit",
    "property",
    "contract",
    "integration",
    "clock_advance",
    "chaos",
    "security",
    "e2e",
    "api",
    "load/k6",
)

REQUIRED_TOP_DIRS = (
    "contracts",
    "docker",
    "web",
    "databricks",
    "infra/terraform",
    "ops",
    "demo",
    "docs",
    ".github/workflows",
)

COMPOSE_PROFILES = {"core", "app", "obs", "ml"}


def test_required_root_files_exist(repo_root: Path) -> None:
    missing = [name for name in REQUIRED_ROOT_FILES if not (repo_root / name).is_file()]
    assert missing == [], f"missing root files: {missing}"


def test_required_top_level_directories_exist(repo_root: Path) -> None:
    missing = [name for name in REQUIRED_TOP_DIRS if not (repo_root / name).is_dir()]
    assert missing == [], f"missing directories: {missing}"


def test_every_source_package_exists_and_is_importable(repo_root: Path) -> None:
    missing = [
        name
        for name in REQUIRED_PACKAGES
        if not (repo_root / "src" / "tideline" / name / "__init__.py").is_file()
    ]
    assert missing == [], f"packages without __init__.py: {missing}"


def test_test_directories_exist(repo_root: Path) -> None:
    missing = [name for name in REQUIRED_TEST_DIRS if not (repo_root / "tests" / name).is_dir()]
    assert missing == [], f"missing test directories: {missing}"


def test_version_is_importable() -> None:
    import tideline

    assert tideline.__version__


class TestCompose:
    """The local stack must stay split into four additive profiles (D-013)."""

    @staticmethod
    def _compose(repo_root: Path) -> dict[str, object]:
        text = (repo_root / "docker" / "compose.yml").read_text(encoding="utf-8")
        loaded = yaml.safe_load(text)
        assert isinstance(loaded, dict)
        return loaded

    def test_services_declare_exactly_the_known_profiles(self, repo_root: Path) -> None:
        compose = self._compose(repo_root)
        services = compose["services"]
        assert isinstance(services, dict)
        seen: set[str] = set()
        for name, spec in services.items():
            assert isinstance(spec, dict), name
            profiles = spec.get("profiles")
            assert profiles, f"service {name} declares no profile; it would always start"
            unknown = set(profiles) - COMPOSE_PROFILES
            assert not unknown, f"service {name} uses unknown profile(s) {unknown}"
            seen.update(profiles)
        assert seen == COMPOSE_PROFILES, f"unused profiles: {COMPOSE_PROFILES - seen}"

    def test_core_profile_has_the_four_day_one_services(self, repo_root: Path) -> None:
        compose = self._compose(repo_root)
        services = compose["services"]
        assert isinstance(services, dict)
        core = {
            name
            for name, spec in services.items()
            if isinstance(spec, dict) and "core" in (spec.get("profiles") or [])
        }
        for required in ("redpanda", "seaweedfs", "postgres", "spark"):
            assert required in core, f"{required} must be in the core profile"

    def test_every_service_caps_its_memory(self, repo_root: Path) -> None:
        """A 16 GB laptop cannot absorb an unbounded container (D-013)."""
        compose = self._compose(repo_root)
        services = compose["services"]
        assert isinstance(services, dict)
        uncapped: list[str] = []
        for name, spec in services.items():
            assert isinstance(spec, dict)
            # One-shot init containers exit immediately and need no cap.
            if name.endswith("-init"):
                continue
            limits = (((spec.get("deploy") or {}).get("resources") or {}).get("limits")) or {}
            if "memory" not in limits:
                uncapped.append(name)
        assert uncapped == [], f"services without a memory limit: {uncapped}"


class TestObjectStore:
    """The local S3 store, which is SeaweedFS rather than MinIO (D-094)."""

    @staticmethod
    def _compose(repo_root: Path) -> dict[str, object]:
        return TestCompose._compose(repo_root)

    def test_nothing_still_points_at_minio(self, repo_root: Path) -> None:
        """MinIO's images stopped being pullable without a login, so it is gone (D-094).

        A leftover reference is worse than none: it would send one component at a host that does
        not exist while the rest of the stack came up healthy. Prose that explains the switch is
        fine and wanted; what must not survive is a hostname, an image or an environment variable.
        """
        live = ("minio:", "minio/", "MINIO_", "minio.", "@minio")
        offenders: list[str] = []
        candidates = [*sorted(repo_root.glob("docker/**/*")), repo_root / ".env.example"]
        for path in candidates:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if any(marker in text for marker in live):
                offenders.append(str(path.relative_to(repo_root)))
        assert offenders == [], f"these still reach for MinIO: {offenders}"

    def test_the_object_store_binds_where_its_healthcheck_looks(self, repo_root: Path) -> None:
        """SeaweedFS binds to the container's own address unless told otherwise (D-095).

        Without `-ip.bind`, every listener refuses a connection on localhost, so the container
        reports unhealthy while being perfectly up - and `depends_on: service_healthy` then stops
        the rest of the core profile from starting at all.
        """
        services = self._compose(repo_root)["services"]
        assert isinstance(services, dict)
        store = services["seaweedfs"]
        assert isinstance(store, dict)
        command = [str(item) for item in store["command"]]
        assert "-ip.bind=0.0.0.0" in command
        test = store["healthcheck"]["test"]
        assert any("localhost" in str(item) for item in test)

    def test_the_bucket_script_creates_every_bucket_the_code_expects(self, repo_root: Path) -> None:
        from tideline.common.config import Settings

        script = (repo_root / "docker" / "seaweedfs" / "create-buckets.sh").read_text(
            encoding="utf-8"
        )
        settings = Settings()
        for bucket in (
            settings.s3_bucket_lake,
            settings.s3_bucket_evidence,
            settings.s3_bucket_quarantine,
            settings.s3_bucket_proof,
        ):
            assert bucket in script, f"{bucket} is configured but never created"

    def test_the_local_credentials_say_they_are_local(self, repo_root: Path) -> None:
        """The dev store has keys; the cloud has a managed identity and no key at all.

        Committed strings that look like credentials have to say why they are harmless, or the
        next person to read them cannot tell this from a leak.
        """
        config = json.loads(
            (repo_root / "docker" / "seaweedfs" / "s3.json").read_text(encoding="utf-8")
        )
        assert "local" in config["_comment"].lower()
        assert "managed identity" in config["_comment"].lower()
        # Anonymous access is deliberately absent: the pipeline should fail locally the same way
        # it would in Azure if it forgot to authenticate.
        names = {identity["name"] for identity in config["identities"]}
        assert "anonymous" not in names


class TestLineEndings:
    """Everything a container reads must be LF in the working tree, not only in git."""

    def test_no_file_a_container_executes_carries_a_carriage_return(self, repo_root: Path) -> None:
        """A CRLF shell script dies on an interpreter that does exist (D-103).

        The error is `/usr/bin/env: 'bash\r': No such file or directory`, which names bash.
        `.gitattributes` says the repository is LF and git stores it that way, but a file written
        on Windows by a tool that does not ask lands in the working tree as CRLF - and the
        working tree is what Docker bind-mounts and what `docker build` copies.
        """
        patterns = (
            "docker/**/*.sh",
            "docker/**/*.conf",
            "docker/**/Dockerfile",
            "scripts/**/*.sh",
        )
        offenders: list[str] = []
        for pattern in patterns:
            for path in sorted(repo_root.glob(pattern)):
                if path.is_file() and b"\r" in path.read_bytes():
                    offenders.append(str(path.relative_to(repo_root)))
        assert offenders == [], f"CRLF in files a container reads: {offenders}"

    def test_gitattributes_pins_line_endings_for_the_whole_repository(
        self, repo_root: Path
    ) -> None:
        text = (repo_root / ".gitattributes").read_text(encoding="utf-8")
        assert "* text=auto eol=lf" in text
        assert "*.sh text eol=lf" in text


class TestTodo:
    """TODO.md is the honest status of the build, so its shape is enforced."""

    @staticmethod
    def _todo(repo_root: Path) -> str:
        return (repo_root / "TODO.md").read_text(encoding="utf-8")

    def test_all_sixty_six_feature_ids_are_present(self, repo_root: Path) -> None:
        text = self._todo(repo_root)
        feature_ids = (
            [f"M{i}" for i in range(1, 13)]
            + ["M3-SAR"]
            + [f"D{i}" for i in range(1, 8)]
            + [f"A{i}" for i in range(1, 6)]
            + [f"S{i}" for i in range(1, 9)]
            + [f"T{i}" for i in range(1, 5)]
            + [f"C{i}" for i in range(1, 7)]
            + [f"K{i}" for i in range(1, 9)]
            + [f"R{i}" for i in range(1, 7)]
            + [f"P{i}" for i in range(1, 7)]
            + [f"B{i}" for i in range(1, 4)]
        )
        assert len(feature_ids) == 66, "the feature list itself must contain 66 ids"
        missing = [fid for fid in feature_ids if f"**{fid}**" not in text]
        assert missing == [], f"features absent from TODO.md: {missing}"

    def test_every_ticked_feature_names_its_tests(self, repo_root: Path) -> None:
        """Architecture rule: a tick means code *and* tests. The proof must be named."""
        offenders: list[str] = []
        # Entries wrap across lines and carry "Tests:" on a continuation line, so the unit of
        # inspection is the whole checkbox block, not the line the tick sits on.
        text = self._todo(repo_root)
        blocks = text.split("- [")
        for block in blocks:
            if not block.startswith("x]"):
                continue
            head = block.splitlines()[0][:90]
            is_feature = "**" in block.split("\n")[0]
            if is_feature and "Tests:" not in block:
                offenders.append(head)
        assert offenders == [], f"ticked features with no named tests: {offenders}"

    def test_every_test_file_a_ticked_feature_names_exists(self, repo_root: Path) -> None:
        """Naming a test file that does not exist is a tick with nothing behind it."""
        missing: list[str] = []
        for block in self._todo(repo_root).split("- ["):
            if not block.startswith("x]") or "**" not in block.split("\n")[0]:
                continue
            feature = block.split("**")[1]
            for quoted in re.findall(r"`([^`]+)`", block):
                if not quoted.startswith("tests/"):
                    continue
                path = quoted.split("::")[0]
                if not (repo_root / path).is_file():
                    missing.append(f"{feature} -> {path}")
        assert missing == [], f"ticked features naming absent test files: {missing}"


def test_pyproject_enforces_strict_typing_on_core_packages(repo_root: Path) -> None:
    text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    for package in ("ingest", "streaming", "detect", "ledger", "oracle", "tenancy"):
        assert f'"tideline.{package}.*"' in text, f"{package} missing from the strict mypy override"
    assert "strict = true" in text


def test_pre_commit_blocks_secrets_and_checks_contracts(repo_root: Path) -> None:
    config = yaml.safe_load((repo_root / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    repos = {repo.get("repo", "") for repo in config["repos"]}
    assert any("gitleaks" in repo for repo in repos), "gitleaks must run in pre-commit"
    hook_ids = {
        hook["id"] for repo in config["repos"] for hook in repo.get("hooks", []) if "id" in hook
    }
    assert "detect-private-key" in hook_ids
    assert "contract-compat" in hook_ids
    assert "no-target-without-label" in hook_ids


class TestShippedData:
    """Files the package reads at runtime must survive packaging.

    This class exists because they once did not. A root-relative ``data/`` line in ``.gitignore``
    matched ``src/tideline/reference/data/`` as well, so the bundled port and zone datasets were
    never committed and never made it into the wheel. Everything passed on the machine that
    generated them and nothing worked anywhere else.
    """

    DATA_PACKAGES = ("tideline.reference.data",)
    DATA_FILES = (
        "src/tideline/reference/data/ports.json",
        "src/tideline/reference/data/zones.json",
        "src/tideline/reference/data/psc_detentions.json",
        "src/tideline/oracle/sql/expect_dispositions.sql",
        "src/tideline/chaos/scenarios/s01.yaml",
        "src/tideline/detect/rules.yaml",
        "src/tideline/ledger/sql/query_a_as_of.sql",
        "tests/fixtures/sanctions/ofac_sdn_sample.xml",
    )

    def test_every_data_directory_is_a_package(self, repo_root: Path) -> None:
        # importlib.resources needs a package, not a bare directory, to find a file in a wheel.
        for package in self.DATA_PACKAGES:
            directory = repo_root / "src" / Path(*package.split("."))
            assert (directory / "__init__.py").is_file(), f"{package} is not a package"

    def test_bundled_data_loads_through_importlib_resources(self) -> None:
        text = resources.files("tideline.reference.data").joinpath("ports.json").read_text("utf-8")
        assert json.loads(text)

    def test_no_file_the_package_reads_is_git_ignored(self, repo_root: Path) -> None:
        ignored = subprocess.run(
            ["git", "check-ignore", "--", *self.DATA_FILES],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ignored.stdout == "", f"git ignores files the package needs:\n{ignored.stdout}"

    def test_nothing_under_src_is_ignored_except_caches(self, repo_root: Path) -> None:
        listed = subprocess.run(
            ["git", "status", "--porcelain", "--ignored", "--", "src", "tests"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        offenders = [
            line[3:]
            for line in listed.stdout.splitlines()
            if line.startswith("!!") and "__pycache__" not in line
        ]
        assert offenders == [], f"ignored source files: {offenders}"
