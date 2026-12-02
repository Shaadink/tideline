"""Contract tests: the YAML contracts, the compatibility gate, and the Python models.

Three things must stay in step:

1. the contract files themselves must be well formed;
2. the gate must actually refuse breaking changes (proven by constructing them);
3. the Pydantic envelope must agree with ``ais_position.v1.yaml``, otherwise the CI gate guards a
   file nothing enforces.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

import contracts.check_compat as gate
from tideline.common.errors import ContractError
from tideline.ingest.contracts import (
    ContractSpec,
    FieldType,
    QuarantineCause,
    available_contracts,
    clear_contract_cache,
    load_contract,
)
from tideline.ingest.envelope import AisPosition

pytestmark = pytest.mark.contract

CONTRACTS_DIR = Path(gate.CONTRACTS_DIR)
EXPECTED_CONTRACTS = {"ais_position.v1", "sanctions_assertion.v1", "tenant_portfolio.v1"}


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    """A copy of the contracts directory plus its baseline, safe to mutate."""
    target = tmp_path / "contracts"
    target.mkdir()
    for path in CONTRACTS_DIR.glob("*.v*.yaml"):
        shutil.copyfile(path, target / path.name)
    baseline = target / "baseline"
    baseline.mkdir()
    for path in (CONTRACTS_DIR / "baseline").glob("*.v*.yaml"):
        shutil.copyfile(path, baseline / path.name)
    return target


def _run_gate(directory: Path, **kwargs: Any) -> gate.Report:
    """Run the gate against *directory* by pointing its module globals at it."""
    original_dir, original_baseline = gate.CONTRACTS_DIR, gate.BASELINE_DIR
    gate.CONTRACTS_DIR = directory
    gate.BASELINE_DIR = directory / "baseline"
    try:
        return gate.check(**kwargs)
    finally:
        gate.CONTRACTS_DIR = original_dir
        gate.BASELINE_DIR = original_baseline


def _edit(path: Path, mutate: Any) -> None:
    """Load, mutate and rewrite a contract file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _field(data: dict[str, Any], name: str) -> dict[str, Any]:
    for entry in data["fields"]:
        if entry["name"] == name:
            return entry
    raise AssertionError(f"field {name} not found")


class TestContractFiles:
    def test_the_expected_contracts_exist(self) -> None:
        assert set(available_contracts()) == EXPECTED_CONTRACTS

    @pytest.mark.parametrize("name", sorted(EXPECTED_CONTRACTS))
    def test_each_contract_loads_and_is_well_formed(self, name: str) -> None:
        base, version = name.rsplit(".v", 1)
        spec = load_contract(base, int(version))
        assert spec.contract_id == name
        assert spec.fields
        problems = gate.validate_contract_shape(
            yaml.safe_load((CONTRACTS_DIR / f"{name}.yaml").read_text(encoding="utf-8")),
            CONTRACTS_DIR / f"{name}.yaml",
        )
        assert problems == []

    @pytest.mark.parametrize("name", sorted(EXPECTED_CONTRACTS))
    def test_every_contract_freezes_its_identity_fields(self, name: str) -> None:
        base, version = name.rsplit(".v", 1)
        spec = load_contract(base, int(version))
        assert spec.frozen_fields, "a contract with nothing frozen cannot be protected"
        assert spec.identity, "a contract must document how its ids are computed"

    def test_a_customer_facing_contract_rejects_unknown_fields(self) -> None:
        """Silently dropping a column the customer believes is screened would be worse than 400."""
        assert load_contract("tenant_portfolio", 1).rejects_unknown_fields is True

    def test_an_internal_contract_tolerates_unknown_fields(self) -> None:
        """So a producer can be upgraded independently of its consumers."""
        assert load_contract("ais_position", 1).rejects_unknown_fields is False

    def test_pii_fields_are_declared_so_masking_has_something_to_act_on(self) -> None:
        assert "date_of_birth" in load_contract("sanctions_assertion", 1).pii_names
        assert "uploaded_by" in load_contract("tenant_portfolio", 1).pii_names

    def test_a_missing_contract_is_a_build_failure(self) -> None:
        with pytest.raises(ContractError, match="not found"):
            load_contract("no_such_contract", 1)


class TestEnvelopeMatchesContract:
    """The Python model and the YAML contract must describe the same shape."""

    def test_every_contract_field_exists_on_the_model(self) -> None:
        spec = load_contract("ais_position", 1)
        model_fields = set(AisPosition.model_fields)
        missing = set(spec.by_name) - model_fields
        assert missing == set(), f"contract fields absent from AisPosition: {sorted(missing)}"

    def test_the_model_declares_no_field_the_contract_does_not(self) -> None:
        spec = load_contract("ais_position", 1)
        extra = set(AisPosition.model_fields) - set(spec.by_name)
        assert extra == set(), f"model fields absent from the contract: {sorted(extra)}"

    def test_required_fields_agree(self) -> None:
        spec = load_contract("ais_position", 1)
        model_required = {
            name for name, info in AisPosition.model_fields.items() if info.is_required()
        }
        assert model_required == spec.required_names

    def test_numeric_bounds_agree(self) -> None:
        """A bound in the contract that the model does not enforce is a lie in CI."""
        spec = load_contract("ais_position", 1)
        for name in ("mmsi", "lat", "lon", "sog", "cog", "heading", "draught", "event_ts_ms"):
            field_spec = spec.by_name[name]
            rendered = repr(AisPosition.model_fields[name])
            if field_spec.minimum is not None:
                minimum = field_spec.minimum
                token = str(int(minimum)) if minimum == int(minimum) else str(minimum)
                assert token in rendered, f"{name} minimum {minimum} not enforced by the model"
            if field_spec.maximum is not None:
                maximum = field_spec.maximum
                token = str(int(maximum)) if maximum == int(maximum) else str(maximum)
                assert token in rendered, f"{name} maximum {maximum} not enforced by the model"


class TestValidation:
    def test_a_conforming_payload_passes(self) -> None:
        spec = load_contract("ais_position", 1)
        payload = {
            "event_id": "a" * 32,
            "payload_hash": "b" * 64,
            "source": "dma",
            "source_fidelity": "TERRESTRIAL_HISTORICAL",
            "licence": "dma-public",
            "event_ts_ms": 1_796_169_600_000,
            "received_ts_ms": 1_796_169_660_000,
            "mmsi": 219000001,
        }
        assert spec.validate(payload) == []

    def test_a_missing_required_field_is_a_schema_failure(self) -> None:
        spec = load_contract("ais_position", 1)
        failures = spec.validate({"source": "dma"})
        causes = {failure.cause for failure in failures}
        assert QuarantineCause.SCHEMA in causes
        assert any(failure.field_name == "mmsi" for failure in failures)

    def test_an_out_of_range_value_is_a_range_failure(self) -> None:
        spec = load_contract("ais_position", 1)
        failures = spec.validate(
            {
                "event_id": "a" * 32,
                "payload_hash": "b" * 64,
                "source": "dma",
                "source_fidelity": "TERRESTRIAL_HISTORICAL",
                "licence": "dma-public",
                "event_ts_ms": 1_796_169_600_000,
                "received_ts_ms": 1_796_169_660_000,
                "mmsi": 219000001,
                "lat": 120.0,
            }
        )
        assert [failure.cause for failure in failures] == [QuarantineCause.RANGE]

    def test_a_bad_pattern_is_a_range_failure(self) -> None:
        spec = load_contract("ais_position", 1)
        failures = spec.validate(
            {
                "event_id": "NOT-HEX",
                "payload_hash": "b" * 64,
                "source": "dma",
                "source_fidelity": "TERRESTRIAL_HISTORICAL",
                "licence": "dma-public",
                "event_ts_ms": 1_796_169_600_000,
                "received_ts_ms": 1_796_169_660_000,
                "mmsi": 219000001,
            }
        )
        assert any(failure.field_name == "event_id" for failure in failures)

    def test_an_unknown_field_is_rejected_only_where_declared(self) -> None:
        ais = load_contract("ais_position", 1)
        portfolio = load_contract("tenant_portfolio", 1)
        assert ais.unknown_fields({"surprise": 1}) == ["surprise"]
        assert not [f for f in ais.validate({"surprise": 1}) if f.field_name == "surprise"]
        failures = portfolio.validate({"surprise": 1})
        assert any(failure.field_name == "surprise" for failure in failures)

    def test_array_element_types_are_checked(self) -> None:
        spec = load_contract("sanctions_assertion", 1)
        failures = spec.by_name["subject_aliases"].validate(["ok", 7])
        assert failures and failures[0].field_name == "subject_aliases[1]"

    def test_defaults_are_applied_from_the_contract(self) -> None:
        spec = load_contract("sanctions_assertion", 1)
        filled = spec.apply_defaults({"list_id": "ofac_sdn"})
        assert filled["valid_to_ms"] == 253_402_214_400_000
        assert filled["system_to_ms"] == 253_402_214_400_000

    def test_a_field_cannot_be_both_required_and_nullable(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.v1.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "contract": "bad",
                    "version": 1,
                    "fields": [{"name": "x", "type": "string", "required": True, "nullable": True}],
                }
            ),
            encoding="utf-8",
        )
        problems = gate.validate_contract_shape(
            yaml.safe_load(path.read_text(encoding="utf-8")), path
        )
        assert any("required and nullable" in problem for problem in problems)

    def test_a_duplicate_field_is_refused(self) -> None:
        with pytest.raises(ContractError, match="duplicate field"):
            ContractSpec.from_mapping(
                {
                    "contract": "dup",
                    "version": 1,
                    "fields": [
                        {"name": "x", "type": "string"},
                        {"name": "x", "type": "integer"},
                    ],
                }
            )

    def test_an_array_without_items_is_refused(self) -> None:
        with pytest.raises(ContractError, match="items"):
            ContractSpec.from_mapping(
                {"contract": "a", "version": 1, "fields": [{"name": "x", "type": "array"}]}
            )

    def test_an_unsupported_type_is_refused(self) -> None:
        with pytest.raises(ContractError, match="unsupported type"):
            ContractSpec.from_mapping(
                {"contract": "a", "version": 1, "fields": [{"name": "x", "type": "blob"}]}
            )

    def test_field_types_cover_the_declared_set(self) -> None:
        assert {str(member) for member in FieldType} == {
            "string",
            "integer",
            "number",
            "boolean",
            "array",
            "object",
        }


class TestGate:
    """The gate must actually refuse breaking changes, so each one is constructed here."""

    def test_the_repository_is_currently_compatible(self) -> None:
        report = _run_gate(CONTRACTS_DIR, only=None)
        assert report.ok, [finding.render() for finding in report.breaking]

    def test_adding_an_optional_field_is_allowed(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: data["fields"].append(
                {"name": "extra_note", "type": "string", "required": False, "nullable": True}
            ),
        )
        report = _run_gate(sandbox)
        assert report.ok
        assert any(finding.kind == "field added" for finding in report.findings)

    def test_adding_a_required_field_is_breaking(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: data["fields"].append(
                {"name": "must_have", "type": "string", "required": True}
            ),
        )
        assert not _run_gate(sandbox).ok

    def test_removing_a_field_is_breaking(self, sandbox: Path) -> None:
        def drop(data: dict[str, Any]) -> None:
            data["fields"] = [f for f in data["fields"] if f["name"] != "destination"]

        _edit(sandbox / "ais_position.v1.yaml", drop)
        report = _run_gate(sandbox)
        assert not report.ok
        assert any(finding.kind == "field removed" for finding in report.breaking)

    def test_changing_a_type_is_breaking(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "draught").update({"type": "string"}),
        )
        assert not _run_gate(sandbox).ok

    def test_making_an_optional_field_required_is_breaking(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "imo").update({"required": True, "nullable": False}),
        )
        assert not _run_gate(sandbox).ok

    def test_relaxing_required_to_optional_is_allowed(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "receiver").update({"required": False}),
        )
        assert _run_gate(sandbox).ok

    def test_narrowing_a_numeric_range_is_breaking(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "lat").update({"maximum": 60.0}),
        )
        assert not _run_gate(sandbox).ok

    def test_widening_a_numeric_range_is_allowed(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "destination").update({"max_length": 80}),
        )
        assert _run_gate(sandbox).ok

    def test_removing_an_enum_value_is_breaking(self, sandbox: Path) -> None:
        def shrink(data: dict[str, Any]) -> None:
            spec = _field(data, "source")
            spec["enum"] = [value for value in spec["enum"] if value != "aishub"]

        _edit(sandbox / "ais_position.v1.yaml", shrink)
        assert not _run_gate(sandbox).ok

    def test_adding_an_enum_value_is_allowed_where_unknowns_are_ignored(
        self, sandbox: Path
    ) -> None:
        """A non-frozen enum on an internally consumed contract may grow."""
        _edit(
            sandbox / "sanctions_assertion.v1.yaml",
            lambda data: _field(data, "measure")["enum"].append("FLAG_REVOCATION"),
        )
        report = _run_gate(sandbox)
        assert report.ok, [finding.render() for finding in report.breaking]
        assert any(finding.kind == "enum value added" for finding in report.findings)

    def test_adding_an_enum_value_to_a_frozen_field_is_breaking(self, sandbox: Path) -> None:
        """``source`` is frozen: widening it would change what identity means."""
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "source")["enum"].append("newfeed"),
        )
        assert not _run_gate(sandbox).ok

    def test_adding_an_enum_value_is_breaking_where_unknowns_are_rejected(
        self, sandbox: Path
    ) -> None:
        _edit(
            sandbox / "tenant_portfolio.v1.yaml",
            lambda data: _field(data, "subject_kind")["enum"].append("VESSEL_CALLSIGN"),
        )
        assert not _run_gate(sandbox).ok

    def test_touching_a_frozen_field_is_breaking(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "mmsi").update({"minimum": 100}),
        )
        report = _run_gate(sandbox)
        assert not report.ok
        assert any("frozen" in finding.kind for finding in report.breaking)

    def test_a_documentation_change_to_a_frozen_field_is_allowed(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "mmsi").update({"description": "clarified wording"}),
        )
        assert _run_gate(sandbox).ok

    def test_changing_the_identity_definition_is_breaking(self, sandbox: Path) -> None:
        """Ids computed before the change would stop reproducing, which breaks every proof."""

        def retune(data: dict[str, Any]) -> None:
            data["identity"]["event_id"]["inputs"].append({"field": "receiver"})

        _edit(sandbox / "ais_position.v1.yaml", retune)
        report = _run_gate(sandbox)
        assert not report.ok
        assert any("identity" in finding.kind for finding in report.breaking)

    def test_bumping_the_version_in_place_is_breaking(self, sandbox: Path) -> None:
        _edit(sandbox / "ais_position.v1.yaml", lambda data: data.update({"version": 2}))
        assert not _run_gate(sandbox).ok

    def test_unfreezing_a_field_is_breaking(self, sandbox: Path) -> None:
        def unfreeze(data: dict[str, Any]) -> None:
            data["compatibility"]["frozen"] = [
                name for name in data["compatibility"]["frozen"] if name != "event_id"
            ]

        _edit(sandbox / "ais_position.v1.yaml", unfreeze)
        assert not _run_gate(sandbox).ok

    def test_updating_the_baseline_accepts_a_deliberate_change(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: _field(data, "lat").update({"maximum": 60.0}),
        )
        assert not _run_gate(sandbox).ok
        _run_gate(sandbox, update_baseline=True)
        assert _run_gate(sandbox).ok

    def test_the_cli_returns_nonzero_on_a_breaking_change(self, sandbox: Path) -> None:
        _edit(
            sandbox / "ais_position.v1.yaml",
            lambda data: data["fields"].append(
                {"name": "boom", "type": "string", "required": True}
            ),
        )
        original_dir, original_baseline = gate.CONTRACTS_DIR, gate.BASELINE_DIR
        gate.CONTRACTS_DIR = sandbox
        gate.BASELINE_DIR = sandbox / "baseline"
        try:
            assert gate.main(["--all"]) == 1
        finally:
            gate.CONTRACTS_DIR = original_dir
            gate.BASELINE_DIR = original_baseline

    def test_the_cli_returns_zero_when_compatible(self) -> None:
        assert gate.main(["--all"]) == 0


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    """Contracts are cached by name; tests that write temporary files must not poison it."""
    clear_contract_cache()
