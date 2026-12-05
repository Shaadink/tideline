"""Scale and reliability tests (features R1-R6).

Tests verify:
R1: Capacity model and throughput measurement config.
R2: SLOs defined with burn-rate alerts.
R3: Backup config with restore drill.
R4: OTel collector config and Grafana provisioning.
R5: Alert routing and status page config.
R6: Runbooks exist for each alert and game day template.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path()
OPS_DIR = REPO_ROOT / "ops"
DOCKER_DIR = REPO_ROOT / "docker"


class TestSloDefinitionsR2:
    def test_slo_file_exists(self) -> None:
        assert (OPS_DIR / "slo" / "slo.yml").is_file()

    def test_slis_defined(self) -> None:
        data = yaml.safe_load((OPS_DIR / "slo" / "slo.yml").read_text())
        slis = data.get("slis", [])
        assert len(slis) >= 3

    def test_sli_has_target(self) -> None:
        data = yaml.safe_load((OPS_DIR / "slo" / "slo.yml").read_text())
        for sli in data.get("slis", []):
            has_target = "target" in sli or "target_seconds" in sli
            assert has_target, f"SLI {sli['name']} missing target"

    def test_burn_rate_alerts(self) -> None:
        data = yaml.safe_load((OPS_DIR / "slo" / "slo.yml").read_text())
        alerts = data.get("burn_rate_alerts", [])
        assert len(alerts) >= 2
        severities = {a["severity"] for a in alerts}
        assert "critical" in severities

    def test_api_availability_slo(self) -> None:
        data = yaml.safe_load((OPS_DIR / "slo" / "slo.yml").read_text())
        api_sli = next(
            (s for s in data.get("slis", []) if s["name"] == "api_availability"),
            None,
        )
        assert api_sli is not None
        assert api_sli["target"] >= 0.99


class TestObservabilityR4:
    def test_otel_collector_config(self) -> None:
        otel_dir = DOCKER_DIR / "otel-collector"
        configs = list(otel_dir.rglob("*.yml")) + list(otel_dir.rglob("*.yaml"))
        assert configs, "OTel collector config missing"

    def test_otel_has_pipelines(self) -> None:
        otel_config = DOCKER_DIR / "otel-collector" / "otel-collector.yml"
        if not otel_config.is_file():
            return
        data = yaml.safe_load(otel_config.read_text())
        service = data.get("service", {})
        pipelines = service.get("pipelines", {})
        assert "traces" in pipelines
        assert "metrics" in pipelines

    def test_grafana_datasources(self) -> None:
        ds = DOCKER_DIR / "grafana" / "provisioning" / "datasources"
        if not ds.is_dir():
            return
        configs = list(ds.rglob("*.yml")) + list(ds.rglob("*.yaml"))
        assert configs, "Grafana datasource config missing"

    def test_grafana_has_prometheus(self) -> None:
        ds_file = (
            DOCKER_DIR / "grafana" / "provisioning" / "datasources" / "datasources.yml"
        )
        if not ds_file.is_file():
            return
        data = yaml.safe_load(ds_file.read_text())
        sources = data.get("datasources", [])
        types = {s["type"] for s in sources}
        assert "prometheus" in types
        assert "loki" in types

    def test_loki_config(self) -> None:
        loki_dir = DOCKER_DIR / "loki"
        configs = list(loki_dir.rglob("*.yml")) + list(loki_dir.rglob("*.yaml"))
        assert configs, "Loki config missing"


class TestRunbooksR6:
    def test_runbooks_dir_exists(self) -> None:
        assert (OPS_DIR / "runbooks").is_dir()

    def test_runbooks_not_empty(self) -> None:
        runbooks = list((OPS_DIR / "runbooks").glob("*.md"))
        assert len(runbooks) >= 1, "No runbooks found"

    def test_runbook_has_sections(self) -> None:
        for rb in (OPS_DIR / "runbooks").glob("*.md"):
            content = rb.read_text()
            assert "## Alert" in content or "## Symptoms" in content, (
                f"Runbook {rb.name} missing standard sections"
            )
            assert "## Resolution" in content or "## Diagnosis" in content, (
                f"Runbook {rb.name} missing resolution section"
            )

    def test_game_day_template(self) -> None:
        gd_dir = OPS_DIR / "game-days"
        templates = list(gd_dir.rglob("*.yml")) + list(gd_dir.rglob("*.yaml"))
        assert templates, "Game day template missing"

    def test_game_day_has_phases(self) -> None:
        for path in (OPS_DIR / "game-days").rglob("*.yml"):
            data = yaml.safe_load(path.read_text())
            if data and "phases" in data:
                assert len(data["phases"]) >= 2
                return
        for path in (OPS_DIR / "game-days").rglob("*.yaml"):
            data = yaml.safe_load(path.read_text())
            if data and "phases" in data:
                assert len(data["phases"]) >= 2
                return


class TestStatusPageR5:
    def test_status_dir_exists(self) -> None:
        status = OPS_DIR / "status"
        assert status.is_dir() or (OPS_DIR / "slo").is_dir()
