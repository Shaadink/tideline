"""Load and apply the YAML contracts in ``contracts/`` (feature M1).

The contract files are the single source of truth for what a delivery may contain. This module
loads them once and turns them into pure validators, so there is no second copy of the rules in
Python that could drift from the file the CI gate checks.

Validation returns **structured failures**, never exceptions for ordinary bad data: the caller
needs a quarantine cause (``schema``, ``range``, ``parse``, ``identity``, ``policy``), not a stack
trace, because every delivery must receive exactly one disposition (architecture rule 3).
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import yaml

from tideline.common.errors import ContractError

#: Directory holding the contract files. Resolved from this file so it works in a container too.
CONTRACTS_DIR: Final[Path] = Path(__file__).resolve().parents[3] / "contracts"


class FieldType(StrEnum):
    """The six field types a contract may declare."""

    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    ARRAY = "array"
    OBJECT = "object"


class QuarantineCause(StrEnum):
    """Why a delivery was quarantined. Also the quarantine partition name (D-009)."""

    #: The delivery did not match the contract's shape: missing field, wrong type, unknown field.
    SCHEMA = "schema"
    #: A value was outside the contract's declared range, length, pattern or enum.
    RANGE = "range"
    #: The bytes could not be parsed into a mapping at all.
    PARSE = "parse"
    #: Identity fields were inconsistent, for example a recomputed event_id that does not match.
    IDENTITY = "identity"
    #: Refused by policy rather than by shape: unregistered source, forbidden licence.
    POLICY = "policy"


@dataclass(frozen=True, slots=True)
class FieldFailure:
    """One field-level validation failure."""

    field_name: str
    cause: QuarantineCause
    detail: str
    value: Any = None

    def render(self) -> str:
        """Return a compact human-readable form."""
        return f"{self.field_name}: {self.detail}"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable form for the quarantine record."""
        return {
            "field": self.field_name,
            "cause": str(self.cause),
            "detail": self.detail,
            "value": None if self.value is None else repr(self.value)[:200],
        }


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """One field of a contract."""

    name: str
    type: FieldType
    required: bool = False
    nullable: bool = False
    enum: frozenset[str] | None = None
    minimum: float | None = None
    maximum: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    exact_length: int | None = None
    pattern: re.Pattern[str] | None = None
    items: FieldType | None = None
    unit: str | None = None
    pii: bool = False
    default: Any = None
    description: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, contract: str) -> FieldSpec:
        """Build a :class:`FieldSpec` from a contract file entry.

        Raises:
            ContractError: if the entry is malformed. A malformed contract is a build failure,
                not a data problem.
        """
        try:
            name = str(raw["name"])
        except KeyError as exc:
            raise ContractError("field entry without a name", contract=contract) from exc
        try:
            field_type = FieldType(str(raw["type"]))
        except (KeyError, ValueError) as exc:
            raise ContractError(
                "field with a missing or unsupported type",
                contract=contract,
                field=name,
                type=raw.get("type"),
            ) from exc

        items: FieldType | None = None
        if field_type is FieldType.ARRAY:
            try:
                items = FieldType(str(raw["items"]))
            except (KeyError, ValueError) as exc:
                raise ContractError(
                    "array field without a valid items type", contract=contract, field=name
                ) from exc

        enum_values = raw.get("enum")
        pattern_text = raw.get("pattern")
        return cls(
            name=name,
            type=field_type,
            required=bool(raw.get("required", False)),
            nullable=bool(raw.get("nullable", False)),
            enum=frozenset(str(value) for value in enum_values) if enum_values else None,
            minimum=float(raw["minimum"]) if "minimum" in raw else None,
            maximum=float(raw["maximum"]) if "maximum" in raw else None,
            min_length=int(raw["min_length"]) if "min_length" in raw else None,
            max_length=int(raw["max_length"]) if "max_length" in raw else None,
            exact_length=int(raw["length"]) if "length" in raw else None,
            pattern=re.compile(str(pattern_text)) if pattern_text else None,
            items=items,
            unit=str(raw["unit"]) if "unit" in raw else None,
            pii=bool(raw.get("pii", False)),
            default=raw.get("default"),
            description=str(raw.get("description", "")).strip(),
        )

    def validate(self, value: Any) -> list[FieldFailure]:
        """Validate one value against this field, returning zero or more failures."""
        if value is None:
            if self.required and self.default is None:
                return [
                    FieldFailure(self.name, QuarantineCause.SCHEMA, "required field is missing")
                ]
            if not self.nullable and not self.required:
                # Optional and not explicitly nullable: absence is fine, an explicit null is fine
                # too, because absence and null are indistinguishable after canonicalisation.
                return []
            return []

        failures: list[FieldFailure] = []
        coerced = value

        if self.type is FieldType.BOOLEAN:
            if not isinstance(value, bool):
                failures.append(
                    FieldFailure(self.name, QuarantineCause.SCHEMA, "expected a boolean", value)
                )
        elif self.type is FieldType.INTEGER:
            if isinstance(value, bool) or not isinstance(value, int):
                failures.append(
                    FieldFailure(self.name, QuarantineCause.SCHEMA, "expected an integer", value)
                )
        elif self.type is FieldType.NUMBER:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                failures.append(
                    FieldFailure(self.name, QuarantineCause.SCHEMA, "expected a number", value)
                )
        elif self.type is FieldType.STRING:
            if not isinstance(value, str):
                failures.append(
                    FieldFailure(self.name, QuarantineCause.SCHEMA, "expected a string", value)
                )
        elif self.type is FieldType.ARRAY:
            if not isinstance(value, (list, tuple)):
                failures.append(
                    FieldFailure(self.name, QuarantineCause.SCHEMA, "expected an array", value)
                )
            else:
                failures.extend(self._validate_items(value))
        elif self.type is FieldType.OBJECT and not isinstance(value, Mapping):
            failures.append(
                FieldFailure(self.name, QuarantineCause.SCHEMA, "expected an object", value)
            )

        if failures:
            return failures

        if self.type in (FieldType.INTEGER, FieldType.NUMBER):
            numeric = float(coerced)
            if self.minimum is not None and numeric < self.minimum:
                failures.append(
                    FieldFailure(
                        self.name, QuarantineCause.RANGE, f"below minimum {self.minimum}", value
                    )
                )
            if self.maximum is not None and numeric > self.maximum:
                failures.append(
                    FieldFailure(
                        self.name, QuarantineCause.RANGE, f"above maximum {self.maximum}", value
                    )
                )
            if self.enum is not None and str(coerced) not in self.enum:
                failures.append(
                    FieldFailure(
                        self.name, QuarantineCause.RANGE, "not one of the permitted values", value
                    )
                )

        if self.type is FieldType.STRING:
            text = str(coerced)
            if self.exact_length is not None and len(text) != self.exact_length:
                failures.append(
                    FieldFailure(
                        self.name,
                        QuarantineCause.RANGE,
                        f"length must be exactly {self.exact_length}, got {len(text)}",
                        value,
                    )
                )
            if self.min_length is not None and len(text) < self.min_length:
                failures.append(
                    FieldFailure(
                        self.name, QuarantineCause.RANGE, f"shorter than {self.min_length}", value
                    )
                )
            if self.max_length is not None and len(text) > self.max_length:
                failures.append(
                    FieldFailure(
                        self.name, QuarantineCause.RANGE, f"longer than {self.max_length}", value
                    )
                )
            if self.pattern is not None and not self.pattern.fullmatch(text):
                failures.append(
                    FieldFailure(
                        self.name,
                        QuarantineCause.RANGE,
                        f"does not match {self.pattern.pattern}",
                        value,
                    )
                )
            if self.enum is not None and text not in self.enum:
                failures.append(
                    FieldFailure(
                        self.name,
                        QuarantineCause.RANGE,
                        f"not one of {sorted(self.enum)}",
                        value,
                    )
                )
        return failures

    def _validate_items(self, values: Sequence[Any]) -> list[FieldFailure]:
        """Validate the element type of an array field."""
        if self.items is None:
            return []
        expected: dict[FieldType, type | tuple[type, ...]] = {
            FieldType.STRING: str,
            FieldType.INTEGER: int,
            FieldType.NUMBER: (int, float),
            FieldType.BOOLEAN: bool,
            FieldType.OBJECT: Mapping,
        }
        checker = expected.get(self.items)
        if checker is None:
            return []
        failures: list[FieldFailure] = []
        for index, item in enumerate(values):
            if (isinstance(item, bool) and self.items is not FieldType.BOOLEAN) or not isinstance(
                item, checker
            ):
                failures.append(
                    FieldFailure(
                        f"{self.name}[{index}]",
                        QuarantineCause.SCHEMA,
                        f"expected {self.items}",
                        item,
                    )
                )
        return failures


# No `slots=True` here: the cached_property indexes below need a __dict__. The spec is created
# once per contract and cached, so the memory cost is three objects per process.
@dataclass(frozen=True)
class ContractSpec:
    """A loaded contract: its version, fields and compatibility policy."""

    name: str
    version: int
    status: str
    fields: tuple[FieldSpec, ...]
    frozen_fields: frozenset[str]
    rejects_unknown_fields: bool
    identity: Mapping[str, Any] = field(default_factory=dict)
    description: str = ""

    @functools.cached_property
    def by_name(self) -> Mapping[str, FieldSpec]:
        """Field specs indexed by name."""
        return {spec.name: spec for spec in self.fields}

    @functools.cached_property
    def required_names(self) -> frozenset[str]:
        """Names of required fields."""
        return frozenset(spec.name for spec in self.fields if spec.required)

    @functools.cached_property
    def pii_names(self) -> frozenset[str]:
        """Names of fields marked as personal data, for masking policies (feature M11)."""
        return frozenset(spec.name for spec in self.fields if spec.pii)

    @property
    def contract_id(self) -> str:
        """The contract id used on the wire, for example ``ais_position.v1``."""
        return f"{self.name}.v{self.version}"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ContractSpec:
        """Build a spec from a parsed contract file.

        Raises:
            ContractError: if the document is missing required keys.
        """
        for key in ("contract", "version", "fields"):
            if key not in raw:
                raise ContractError("contract file missing key", key=key)
        name = str(raw["contract"])
        compatibility = raw.get("compatibility") or {}
        specs = tuple(FieldSpec.from_mapping(entry, contract=name) for entry in raw["fields"] or [])
        seen: set[str] = set()
        for spec in specs:
            if spec.name in seen:
                raise ContractError("duplicate field in contract", contract=name, field=spec.name)
            seen.add(spec.name)
        return cls(
            name=name,
            version=int(raw["version"]),
            status=str(raw.get("status", "active")),
            fields=specs,
            frozen_fields=frozenset(str(item) for item in compatibility.get("frozen") or []),
            rejects_unknown_fields=str(compatibility.get("unknown_fields", "ignore")) == "reject",
            identity=raw.get("identity") or {},
            description=str(raw.get("description", "")).strip(),
        )

    def validate(self, payload: Mapping[str, Any]) -> list[FieldFailure]:
        """Validate a whole payload, returning every failure found.

        All failures are collected rather than short-circuiting, because a quarantine record that
        lists one problem at a time makes an operator fix a malformed feed one round trip at a
        time.
        """
        failures: list[FieldFailure] = []
        for spec in self.fields:
            failures.extend(spec.validate(payload.get(spec.name)))

        if self.rejects_unknown_fields:
            unknown = sorted(set(payload) - set(self.by_name))
            failures.extend(
                FieldFailure(
                    name,
                    QuarantineCause.SCHEMA,
                    "unknown field, and this contract rejects unknown fields",
                    payload[name],
                )
                for name in unknown
            )
        return failures

    def unknown_fields(self, payload: Mapping[str, Any]) -> list[str]:
        """Return payload keys this contract does not declare, whether or not they are allowed."""
        return sorted(set(payload) - set(self.by_name))

    def apply_defaults(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Return a copy of *payload* with contract defaults filled in for absent fields."""
        result = dict(payload)
        for spec in self.fields:
            if spec.default is not None and result.get(spec.name) is None:
                result[spec.name] = spec.default
        return result


@functools.lru_cache(maxsize=16)
def load_contract(name: str, version: int = 1, *, directory: Path | None = None) -> ContractSpec:
    """Load and cache one contract by name and version.

    Args:
        name: the contract name, for example ``ais_position``.
        version: the major version.
        directory: override the contracts directory (used by tests).

    Raises:
        ContractError: if the file is absent or malformed.
    """
    base = directory or CONTRACTS_DIR
    path = base / f"{name}.v{version}.yaml"
    if not path.is_file():
        raise ContractError(
            "contract file not found", contract=name, version=version, path=str(path)
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ContractError("contract file is not valid YAML", path=str(path)) from exc
    if not isinstance(raw, Mapping):
        raise ContractError("contract file must be a mapping", path=str(path))
    spec = ContractSpec.from_mapping(raw)
    if spec.name != name or spec.version != version:
        raise ContractError(
            "contract file declares a different name or version than its file name",
            path=str(path),
            declared=spec.contract_id,
        )
    return spec


def available_contracts(*, directory: Path | None = None) -> list[str]:
    """Return the ids of every contract file present, sorted."""
    base = directory or CONTRACTS_DIR
    return sorted(path.stem for path in base.glob("*.v*.yaml") if path.is_file())


def clear_contract_cache() -> None:
    """Clear the contract cache. Used by tests that write temporary contract files."""
    load_contract.cache_clear()
