#!/usr/bin/env python3
"""Contract compatibility gate (feature M1).

Contracts are code: a schema change that breaks a consumer must fail the build, not a customer's
integration. This script compares every ``contracts/<name>.v<N>.yaml`` against the frozen copy in
``contracts/baseline/`` and classifies the difference.

**Compatible** (allowed within a major version)

* adding an **optional** field;
* widening a numeric range;
* adding a value to an enum that is only ever *produced* by us and *ignored* by consumers
  (declared per contract as ``compatibility.unknown_fields: ignore``);
* relaxing ``required`` to optional;
* documentation-only changes (``description``, ``owner``, ``status``, ``note``);
* adding a value to ``restatement_reason``-style open enums marked ``open: true``.

**Breaking** (requires a new major version file, for example ``ais_position.v2.yaml``)

* removing a field, or renaming one;
* adding a **required** field;
* changing a field's type;
* making a nullable field non-nullable, or an optional field required;
* narrowing a numeric range, a length or a pattern;
* removing an enum value, or adding one to a contract whose consumers ``reject`` unknowns;
* changing anything listed under ``compatibility.frozen``;
* changing the ``identity`` block, because that would change computed ids retroactively.

Usage::

    python contracts/check_compat.py --all
    python contracts/check_compat.py --contract ais_position
    python contracts/check_compat.py --all --update-baseline   # after a deliberate major bump

Exit code 0 means every contract is compatible with its baseline.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CONTRACTS_DIR = Path(__file__).resolve().parent
BASELINE_DIR = CONTRACTS_DIR / "baseline"

DOC_ONLY_KEYS = frozenset({"description", "owner", "status", "note", "notes", "unit", "pii"})
NUMERIC_LOWER_KEYS = ("minimum", "min_length")
NUMERIC_UPPER_KEYS = ("maximum", "max_length", "length")


@dataclass(slots=True)
class Finding:
    """One difference between a contract and its baseline."""

    contract: str
    field_name: str
    kind: str
    detail: str
    breaking: bool

    def render(self) -> str:
        """Return a single-line, human-readable form."""
        mark = "BREAKING" if self.breaking else "ok      "
        where = f"{self.contract}.{self.field_name}" if self.field_name else self.contract
        return f"  [{mark}] {where}: {self.kind} — {self.detail}"


@dataclass(slots=True)
class Report:
    """The result of comparing one or more contracts."""

    findings: list[Finding] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    missing_baselines: list[str] = field(default_factory=list)

    @property
    def breaking(self) -> list[Finding]:
        """Only the breaking findings."""
        return [f for f in self.findings if f.breaking]

    @property
    def ok(self) -> bool:
        """True when nothing breaking was found."""
        return not self.breaking


def load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML contract file.

    Raises:
        ValueError: if the document is not a mapping.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: contract must be a YAML mapping")
    return data


def contract_files(directory: Path) -> list[Path]:
    """Return every contract file in *directory*, sorted, excluding the baseline folder."""
    return sorted(
        path
        for path in directory.glob("*.v*.yaml")
        if path.is_file() and path.parent.name != "baseline"
    )


def fields_by_name(contract: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index a contract's field definitions by field name.

    Raises:
        ValueError: if a field has no name or a name is duplicated.
    """
    result: dict[str, dict[str, Any]] = {}
    for entry in contract.get("fields") or []:
        if not isinstance(entry, dict) or "name" not in entry:
            raise ValueError(f"{contract.get('contract')}: field entry without a name: {entry!r}")
        name = str(entry["name"])
        if name in result:
            raise ValueError(f"{contract.get('contract')}: duplicate field {name}")
        result[name] = entry
    return result


def _is_required(spec: dict[str, Any]) -> bool:
    return bool(spec.get("required", False))


def _is_nullable(spec: dict[str, Any]) -> bool:
    return bool(spec.get("nullable", False))


def _enum(spec: dict[str, Any]) -> set[str] | None:
    values = spec.get("enum")
    if values is None:
        return None
    return {str(value) for value in values}


def _rejects_unknown(contract: dict[str, Any]) -> bool:
    policy = (contract.get("compatibility") or {}).get("unknown_fields", "ignore")
    return str(policy) == "reject"


def compare_field(
    contract_name: str,
    name: str,
    old: dict[str, Any],
    new: dict[str, Any],
    *,
    frozen: bool,
    rejects_unknown: bool,
) -> list[Finding]:
    """Compare one field against its baseline definition."""
    findings: list[Finding] = []

    def add(kind: str, detail: str, *, breaking: bool) -> None:
        findings.append(
            Finding(
                contract=contract_name,
                field_name=name,
                kind=kind,
                detail=detail,
                breaking=breaking,
            )
        )

    if old.get("type") != new.get("type"):
        add("type changed", f"{old.get('type')} -> {new.get('type')}", breaking=True)

    if not _is_required(old) and _is_required(new):
        add("optional became required", "existing producers would now fail", breaking=True)
    elif _is_required(old) and not _is_required(new):
        add(
            "required became optional",
            "consumers tolerating absence is the safe direction",
            breaking=False,
        )

    if _is_nullable(old) and not _is_nullable(new):
        add("nullable became non-nullable", "existing null rows would be rejected", breaking=True)

    old_enum, new_enum = _enum(old), _enum(new)
    if old_enum is not None and new_enum is not None:
        removed = old_enum - new_enum
        added = new_enum - old_enum
        if removed:
            add("enum value removed", f"removed {sorted(removed)}", breaking=True)
        if added:
            add(
                "enum value added",
                f"added {sorted(added)}"
                + (" and this contract's consumers reject unknowns" if rejects_unknown else ""),
                breaking=rejects_unknown,
            )
    elif old_enum is not None and new_enum is None:
        add("enum removed", "widening to free text", breaking=False)
    elif old_enum is None and new_enum is not None:
        add("enum introduced", f"values restricted to {sorted(new_enum)}", breaking=True)

    for key in NUMERIC_LOWER_KEYS:
        if key in old and key in new and new[key] > old[key]:
            add(f"{key} raised", f"{old[key]} -> {new[key]} narrows accepted values", breaking=True)
    for key in NUMERIC_UPPER_KEYS:
        if key in old and key in new and new[key] < old[key]:
            add(
                f"{key} lowered", f"{old[key]} -> {new[key]} narrows accepted values", breaking=True
            )
    for key in (*NUMERIC_LOWER_KEYS, *NUMERIC_UPPER_KEYS):
        if key not in old and key in new:
            add(f"{key} introduced", f"new bound {new[key]} narrows accepted values", breaking=True)

    if old.get("pattern") != new.get("pattern"):
        had, has = old.get("pattern"), new.get("pattern")
        add(
            "pattern changed",
            f"{had!r} -> {has!r}",
            breaking=has is not None,
        )

    if old.get("items") != new.get("items"):
        add("array item type changed", f"{old.get('items')} -> {new.get('items')}", breaking=True)

    if frozen:
        meaningful_old = {k: v for k, v in old.items() if k not in DOC_ONLY_KEYS}
        meaningful_new = {k: v for k, v in new.items() if k not in DOC_ONLY_KEYS}
        if meaningful_old != meaningful_new:
            add(
                "frozen field changed",
                "listed under compatibility.frozen; any change needs a major version",
                breaking=True,
            )

    return findings


def compare_contract(old: dict[str, Any], new: dict[str, Any]) -> list[Finding]:
    """Compare a contract with its baseline and return every finding."""
    name = str(new.get("contract", "<unnamed>"))
    findings: list[Finding] = []

    if old.get("version") != new.get("version"):
        findings.append(
            Finding(
                contract=name,
                field_name="",
                kind="version changed in place",
                detail=(
                    f"baseline is v{old.get('version')} but the file declares "
                    f"v{new.get('version')}; a new version needs a new file, and the baseline is "
                    "updated with --update-baseline"
                ),
                breaking=True,
            )
        )

    if old.get("identity") != new.get("identity"):
        findings.append(
            Finding(
                contract=name,
                field_name="identity",
                kind="identity definition changed",
                detail=(
                    "ids computed before this change would no longer reproduce; this is always a "
                    "major version"
                ),
                breaking=True,
            )
        )

    frozen = set((new.get("compatibility") or {}).get("frozen") or [])
    baseline_frozen = set((old.get("compatibility") or {}).get("frozen") or [])
    if baseline_frozen - frozen:
        findings.append(
            Finding(
                contract=name,
                field_name="compatibility.frozen",
                kind="field removed from the frozen set",
                detail=f"no longer frozen: {sorted(baseline_frozen - frozen)}",
                breaking=True,
            )
        )

    rejects_unknown = _rejects_unknown(new)
    old_fields = fields_by_name(old)
    new_fields = fields_by_name(new)

    for removed in sorted(set(old_fields) - set(new_fields)):
        findings.append(
            Finding(
                contract=name,
                field_name=removed,
                kind="field removed",
                detail="a consumer may still read it",
                breaking=True,
            )
        )

    for added in sorted(set(new_fields) - set(old_fields)):
        spec = new_fields[added]
        required = _is_required(spec)
        findings.append(
            Finding(
                contract=name,
                field_name=added,
                kind="field added",
                detail="required: existing producers would fail" if required else "optional",
                breaking=required,
            )
        )

    for shared in sorted(set(old_fields) & set(new_fields)):
        findings.extend(
            compare_field(
                name,
                shared,
                old_fields[shared],
                new_fields[shared],
                frozen=shared in frozen or shared in baseline_frozen,
                rejects_unknown=rejects_unknown,
            )
        )

    return findings


def validate_contract_shape(contract: dict[str, Any], path: Path) -> list[str]:
    """Return structural problems in a contract file, independent of any baseline."""
    problems: list[str] = []
    for key in ("contract", "version", "fields"):
        if key not in contract:
            problems.append(f"{path.name}: missing top-level key {key!r}")
    expected_stem = f"{contract.get('contract')}.v{contract.get('version')}"
    if path.stem != expected_stem:
        problems.append(
            f"{path.name}: file name must be {expected_stem}.yaml to match its declared "
            "contract and version"
        )
    try:
        specs = fields_by_name(contract)
    except ValueError as exc:
        problems.append(str(exc))
        return problems

    allowed_types = {"string", "integer", "number", "boolean", "array", "object"}
    for field_name, spec in specs.items():
        field_type = spec.get("type")
        if field_type not in allowed_types:
            problems.append(f"{path.name}: {field_name} has unsupported type {field_type!r}")
        if field_type == "array" and "items" not in spec:
            problems.append(f"{path.name}: {field_name} is an array without an items type")
        if _is_required(spec) and _is_nullable(spec):
            problems.append(
                f"{path.name}: {field_name} is both required and nullable, which is ambiguous; "
                "use required with a sentinel, or optional"
            )
        if spec.get("enum") is not None and field_type not in ("string", "integer"):
            problems.append(f"{path.name}: {field_name} has an enum but is {field_type!r}")
    return problems


def check(
    *,
    only: str | None = None,
    update_baseline: bool = False,
) -> Report:
    """Run the gate over every contract (or one named contract)."""
    report = Report()
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)

    for path in contract_files(CONTRACTS_DIR):
        contract = load_yaml(path)
        name = str(contract.get("contract"))
        if only and name != only:
            continue

        shape_problems = validate_contract_shape(contract, path)
        for problem in shape_problems:
            report.findings.append(
                Finding(
                    contract=name,
                    field_name="",
                    kind="invalid contract",
                    detail=problem,
                    breaking=True,
                )
            )
        report.checked.append(path.name)

        baseline_path = BASELINE_DIR / path.name
        if update_baseline:
            shutil.copyfile(path, baseline_path)
            continue
        if not baseline_path.exists():
            report.missing_baselines.append(path.name)
            shutil.copyfile(path, baseline_path)
            continue

        if shape_problems:
            continue
        baseline = load_yaml(baseline_path)
        report.findings.extend(compare_contract(baseline, contract))

    return report


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="check every contract")
    parser.add_argument("--contract", help="check only this contract name")
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="freeze the current contracts as the new baseline (deliberate major bump only)",
    )
    args = parser.parse_args(argv)

    if not args.all and not args.contract and not args.update_baseline:
        parser.error("pass --all or --contract NAME")

    report = check(only=args.contract, update_baseline=args.update_baseline)

    if args.update_baseline:
        print(
            f"baseline updated for {len(report.checked)} contract(s): {', '.join(report.checked)}"
        )
        return 0

    print(f"contract compatibility gate: checked {len(report.checked)} contract(s)")
    for name in report.missing_baselines:
        print(f"  [new     ] {name}: no baseline existed; frozen now as the baseline")

    informational = [f for f in report.findings if not f.breaking]
    for finding in informational:
        print(finding.render())

    if report.breaking:
        print("\nBREAKING CHANGES — a new major contract version is required:", file=sys.stderr)
        for finding in report.breaking:
            print(finding.render(), file=sys.stderr)
        print(
            "\nEither revert the change, or copy the file to <contract>.v<N+1>.yaml, keep v<N> "
            "with status: deprecated, and run --update-baseline.",
            file=sys.stderr,
        )
        return 1

    print("all contracts are backward compatible with their baseline")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
