"""The cost guard over the Terraform (feature P3, and the constraint the whole build runs under).

The credit is 199.83 USD and it expires. One premium SKU left in a file, one Event Hubs namespace
switched on and forgotten, one Log Analytics workspace with no daily cap, and the cloud proof
stops being affordable. Reviewing the Terraform by eye catches that until the day it does not.

So the rules are executable. This module reads every ``.tf`` file in a directory, builds an
inventory of the blocks it declares, and checks it against the constraints from ``CLAUDE.md``:

* **No forbidden service.** Azure OpenAI, GPU VMs, API Management, Application Gateway and WAF v2,
  NAT Gateway, Azure Firewall, paid AKS node pools and Azure Load Testing are named by resource
  type and refused.
* **No premium SKU.** Any SKU string outside the allow-list fails, which is how
  ``Premium_LRS`` sneaking into a storage module gets caught before a plan runs.
* **Nothing billable without a cost note.** Every billable resource type in use must appear in
  ``infra/terraform/COSTS.md``, so the ledger cannot drift away from the infrastructure. This is
  the honest version of a cost estimate: not a number this code invents, but a promise that
  somebody wrote down what each resource is for and what it should cost.
* **Every resource tagged, every variable declared and used, no hard-coded secret, no email
  address.** A tag is how the Day 12 orphan check finds what to delete; an undeclared variable is
  a plan that fails at the worst moment; a literal credential or the owner's address in a file is
  a leak that outlives the project.
* **The budget is wired up.** The environment must declare a budget at or below the cap and a
  kill-switch threshold below it.

Parsing is deliberately shallow. This is not an HCL interpreter: it finds block headers,
assignments and ``var.`` references with text scanning, which is enough for every rule above and
cannot break on a construct it does not understand - an unparsed line can only fail to produce a
finding, never produce a wrong one. ``terraform validate`` is the authority on syntax, and
``tests/unit/test_terraform_validate.py`` runs it when the binary is present and skips when it is
not, because the development box has no Terraform installed and a test that silently needs one
would be a test that silently stops running.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

#: Resource types that may never appear. The cost constraint in CLAUDE.md, as code.
FORBIDDEN_TYPES: Final[Mapping[str, str]] = {
    "azurerm_cognitive_account": "Azure OpenAI and Cognitive Services are forbidden; the copilot "
    "runs on Ollama, async only",
    "azurerm_api_management": "API Management is forbidden; FastAPI does its own rate limiting "
    "and webhook signing",
    "azurerm_application_gateway": "Application Gateway and WAF v2 are forbidden; Traefik with "
    "Coraza and the OWASP CRS runs inside the environment",
    "azurerm_web_application_firewall_policy": "WAF v2 policies are forbidden; see Coraza",
    "azurerm_nat_gateway": "NAT Gateway is forbidden; Container Apps egress is used",
    "azurerm_firewall": "Azure Firewall is forbidden",
    "azurerm_firewall_policy": "Azure Firewall is forbidden",
    "azurerm_kubernetes_cluster": "paid AKS node pools are forbidden; Container Apps consumption "
    "in Azure and k3d locally",
    "azurerm_kubernetes_cluster_node_pool": "paid AKS node pools are forbidden",
    "azurerm_load_test": "Azure Load Testing is forbidden; k6 runs locally",
    "azurerm_dashboard_grafana": "Azure Managed Grafana is a monthly fee; Grafana runs in the obs "
    "Docker profile",
    "azurerm_redis_cache": "Azure Cache for Redis is a monthly fee; Valkey runs as a container",
    "azurerm_synapse_workspace": "Synapse is outside the cap; Databricks trial plus DuckDB",
    "azurerm_mssql_managed_instance": "a managed instance is outside the cap",
}

#: SKU values that may appear. Anything else is treated as a premium SKU and refused.
ALLOWED_SKUS: Final[frozenset[str]] = frozenset(
    {
        # storage
        "Standard",
        "Standard_LRS",
        "StorageV2",
        # key vault, container registry
        "standard",
        "Basic",
        # postgres burstable
        "B_Standard_B1ms",
        "B_Standard_B2s",
        # log analytics
        "PerGB2018",
        # free
        "Free",
    }
)

#: Attribute names whose value is a SKU.
SKU_ATTRIBUTES: Final[frozenset[str]] = frozenset({"sku", "sku_name", "account_tier", "sku_tier"})

#: Resource types that cost money, and so must be named in the cost ledger.
BILLABLE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "azurerm_storage_account",
        "azurerm_eventhub_namespace",
        "azurerm_postgresql_flexible_server",
        "azurerm_container_app_environment",
        "azurerm_container_app",
        "azurerm_log_analytics_workspace",
        "azurerm_key_vault",
        "azurerm_key_vault_key",
        "azurerm_private_endpoint",
        "azurerm_private_dns_zone",
        "azurerm_container_registry",
        "azurerm_databricks_workspace",
    }
)

#: Resource types that carry no tags block, so the tag rule does not apply to them.
UNTAGGABLE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "azurerm_subnet",
        "azurerm_subnet_network_security_group_association",
        "azurerm_storage_container",
        "azurerm_storage_management_policy",
        "azurerm_role_assignment",
        "azurerm_eventhub",
        "azurerm_eventhub_consumer_group",
        "azurerm_postgresql_flexible_server_database",
        "azurerm_postgresql_flexible_server_configuration",
        "azurerm_consumption_budget_subscription",
        "random_password",
    }
)

#: Attribute names that must never hold a literal.
SECRET_ATTRIBUTES: Final[frozenset[str]] = frozenset(
    {
        "administrator_password",
        "password",
        "secret",
        "client_secret",
        "access_key",
        "primary_access_key",
        "connection_string",
        "sas_token",
        "api_key",
    }
)

_BLOCK = re.compile(
    r"^\s*(resource|variable|output|module|locals|provider|data|terraform)\b([^\n{]*)\{",
    re.MULTILINE,
)
_QUOTED = re.compile(r'"([^"]*)"')
_ASSIGNMENT = re.compile(r"^\s*([a-z_][a-z0-9_]*)\s*=\s*(.+?)\s*$", re.MULTILINE)
_VAR_REFERENCE = re.compile(r"\bvar\.([a-z_][a-z0-9_]*)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_COMMENT = re.compile(r"^\s*(#|//)")


@dataclass(frozen=True, slots=True)
class Block:
    """One HCL block, as much of it as the guard needs."""

    kind: str
    labels: tuple[str, ...]
    file: str
    line: int
    body: str

    @property
    def type_name(self) -> str:
        """The resource or data type, for a resource block."""
        return self.labels[0] if self.labels else ""

    @property
    def name(self) -> str:
        """The block's own name."""
        return self.labels[-1] if self.labels else ""

    @property
    def address(self) -> str:
        """How a reviewer refers to this block."""
        return ".".join((self.kind, *self.labels))

    def assignments(self) -> dict[str, str]:
        """Top-level ``name = value`` pairs in the block, comments ignored."""
        found: dict[str, str] = {}
        for match in _ASSIGNMENT.finditer(self.body):
            line = self.body[match.start() : match.end()]
            if _COMMENT.match(line):
                continue
            found.setdefault(match.group(1), match.group(2).strip())
        return found

    def has_tags(self) -> bool:
        """True when the block sets tags."""
        return "tags" in self.assignments()


@dataclass(frozen=True, slots=True)
class Violation:
    """One rule, broken in one place."""

    code: str
    file: str
    detail: str
    address: str = ""

    def describe(self) -> str:
        """One line a reviewer can act on."""
        where = f"{self.file}: {self.address}" if self.address else self.file
        return f"{self.code} {where} - {self.detail}"

    def to_row(self) -> dict[str, Any]:
        """Return the row form, for the CI annotation."""
        return {
            "code": self.code,
            "file": self.file,
            "address": self.address,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class Inventory:
    """Everything the guard learned about a Terraform directory."""

    root: str
    blocks: tuple[Block, ...] = ()
    #: Variable names referenced as ``var.x``, mapped to the files that reference them.
    references: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    files: tuple[str, ...] = ()

    def of_kind(self, kind: str) -> tuple[Block, ...]:
        """Every block of one kind."""
        return tuple(block for block in self.blocks if block.kind == kind)

    def resources(self) -> tuple[Block, ...]:
        """Every resource block."""
        return self.of_kind("resource")

    def resource_types(self) -> tuple[str, ...]:
        """Every distinct resource type declared, in order."""
        return tuple(dict.fromkeys(block.type_name for block in self.resources()))

    def variables(self) -> tuple[str, ...]:
        """Every declared variable name."""
        return tuple(block.name for block in self.of_kind("variable"))

    def outputs(self) -> tuple[str, ...]:
        """Every declared output name."""
        return tuple(block.name for block in self.of_kind("output"))

    def module_sources(self) -> tuple[str, ...]:
        """The ``source`` of every module call."""
        sources: list[str] = []
        for block in self.of_kind("module"):
            source = block.assignments().get("source", "")
            quoted = _QUOTED.search(source)
            if quoted:
                sources.append(quoted.group(1))
        return tuple(sources)


def _labels(header: str) -> tuple[str, ...]:
    """Return the quoted labels from a block header."""
    return tuple(match.group(1) for match in _QUOTED.finditer(header))


def _body(text: str, open_brace: int) -> str:
    """Return the text of a block, from its opening brace to the matching close.

    Braces inside strings are ignored, which is what makes interpolation like ``${var.x}`` safe to
    scan. An unbalanced file returns the rest of the text: the guard then still reports what it
    found, and ``terraform validate`` is the thing that complains about the syntax.
    """
    depth = 0
    in_string = False
    index = open_brace
    while index < len(text):
        character = text[index]
        if in_string:
            if character == "\\":
                index += 2
                continue
            if character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1 : index]
        index += 1
    return text[open_brace + 1 :]


def parse_file(path: Path, *, root: Path | None = None) -> tuple[list[Block], set[str]]:
    """Return the blocks declared in one ``.tf`` file and the variables it references."""
    text = path.read_text(encoding="utf-8")
    relative = str(path.relative_to(root)) if root is not None else path.name
    blocks: list[Block] = []
    for match in _BLOCK.finditer(text):
        open_brace = text.index("{", match.start())
        blocks.append(
            Block(
                kind=match.group(1),
                labels=_labels(match.group(2)),
                file=relative.replace("\\", "/"),
                line=text.count("\n", 0, match.start()) + 1,
                body=_body(text, open_brace),
            )
        )
    references = {match.group(1) for match in _VAR_REFERENCE.finditer(text)}
    return blocks, references


def inventory(root: Path | str) -> Inventory:
    """Read every ``.tf`` file under *root* into an inventory.

    Args:
        root: a directory holding Terraform. Searched recursively, so an environment and the
            modules it calls can be checked together or apart.

    Returns:
        The blocks found and the variables referenced, with file paths relative to *root*.
    """
    base = Path(root)
    files = sorted(base.rglob("*.tf"))
    blocks: list[Block] = []
    references: dict[str, list[str]] = {}
    for path in files:
        found, referenced = parse_file(path, root=base)
        blocks.extend(found)
        for name in sorted(referenced):
            references.setdefault(name, []).append(str(path.relative_to(base)).replace("\\", "/"))
    return Inventory(
        root=str(base).replace("\\", "/"),
        blocks=tuple(blocks),
        references={name: tuple(where) for name, where in references.items()},
        files=tuple(str(path.relative_to(base)).replace("\\", "/") for path in files),
    )


def check_forbidden(inv: Inventory) -> list[Violation]:
    """Refuse any resource type the cost constraint forbids."""
    out: list[Violation] = []
    for block in inv.resources():
        reason = FORBIDDEN_TYPES.get(block.type_name)
        if reason is not None:
            out.append(
                Violation(
                    code="FORBIDDEN_RESOURCE",
                    file=block.file,
                    address=block.address,
                    detail=reason,
                )
            )
    return out


def check_skus(inv: Inventory) -> list[Violation]:
    """Refuse any SKU outside the allow-list."""
    out: list[Violation] = []
    for block in inv.resources():
        for attribute, value in block.assignments().items():
            if attribute not in SKU_ATTRIBUTES:
                continue
            quoted = _QUOTED.search(value)
            if quoted is None:
                # A SKU from a variable is checked by that variable's own validation block.
                continue
            sku = quoted.group(1)
            if sku not in ALLOWED_SKUS:
                out.append(
                    Violation(
                        code="PREMIUM_SKU",
                        file=block.file,
                        address=block.address,
                        detail=f"{attribute} = {sku!r} is not in the allowed SKU list",
                    )
                )
    return out


def check_tags(inv: Inventory) -> list[Violation]:
    """Require tags on every taggable resource, because the teardown finds work by tag."""
    out: list[Violation] = []
    for block in inv.resources():
        if block.type_name in UNTAGGABLE_TYPES or block.type_name.startswith("random_"):
            continue
        if not block.has_tags():
            out.append(
                Violation(
                    code="MISSING_TAGS",
                    file=block.file,
                    address=block.address,
                    detail="no tags: the Day 12 orphan check finds resources by the tideline tag",
                )
            )
    return out


def check_variables(inv: Inventory) -> list[Violation]:
    """Require every referenced variable to be declared, and every declared one to be used."""
    declared = set(inv.variables())
    out: list[Violation] = []
    for name, where in sorted(inv.references.items()):
        if name not in declared:
            out.append(
                Violation(
                    code="UNDECLARED_VARIABLE",
                    file=where[0],
                    detail=f"var.{name} is referenced but never declared",
                )
            )
    for block in inv.of_kind("variable"):
        if block.name not in inv.references:
            out.append(
                Violation(
                    code="UNUSED_VARIABLE",
                    file=block.file,
                    address=block.address,
                    detail="declared and never used",
                )
            )
    return out


def check_secrets(inv: Inventory) -> list[Violation]:
    """Refuse a literal credential or anybody's email address in a committed file."""
    out: list[Violation] = []
    for block in inv.blocks:
        for attribute, value in block.assignments().items():
            if attribute in SECRET_ATTRIBUTES:
                quoted = _QUOTED.fullmatch(value)
                if quoted is not None and quoted.group(1):
                    out.append(
                        Violation(
                            code="HARDCODED_SECRET",
                            file=block.file,
                            address=block.address,
                            detail=f"{attribute} is a literal; put it in Key Vault",
                        )
                    )
        for match in _EMAIL.finditer(block.body):
            address = match.group(0)
            if address.endswith((".example", ".invalid")):
                continue
            out.append(
                Violation(
                    code="EMAIL_ADDRESS",
                    file=block.file,
                    address=block.address,
                    detail=f"{address} is a personal detail; pass addresses in at apply time",
                )
            )
    return out


def check_variable_descriptions(inv: Inventory) -> list[Violation]:
    """Require a description on every variable and output: these are read by people."""
    out: list[Violation] = []
    for block in (*inv.of_kind("variable"), *inv.of_kind("output")):
        if "description" not in block.assignments():
            out.append(
                Violation(
                    code="MISSING_DESCRIPTION",
                    file=block.file,
                    address=block.address,
                    detail="no description",
                )
            )
    return out


def missing_cost_notes(inv: Inventory, ledger: str) -> list[Violation]:
    """Require every billable resource type in use to be named in the cost ledger."""
    out: list[Violation] = []
    for type_name in inv.resource_types():
        if type_name in BILLABLE_TYPES and type_name not in ledger:
            out.append(
                Violation(
                    code="NO_COST_NOTE",
                    file="infra/terraform/COSTS.md",
                    detail=f"{type_name} costs money and is not in the cost ledger",
                )
            )
    return out


def is_gated_off(inv: Inventory) -> bool:
    """True when the whole directory is behind an ``enabled`` variable defaulting to false.

    The disaster-recovery cell is built this way: the drill brings it up, measures the restore and
    destroys it in one session, so it does not need a budget of its own as long as it cannot come
    into existence by accident.
    """
    for block in inv.of_kind("variable"):
        if block.name == "enabled" and block.assignments().get("default", "").strip() == "false":
            return True
    return False


def check_budget(
    inv: Inventory,
    *,
    cap_usd: float = 180.0,
    kill_switch_usd: float = 170.0,
) -> list[Violation]:
    """Require a budget at or below the cap, with a kill switch below it.

    An environment that declares no budget passes only if it is gated off by default
    (:func:`is_gated_off`): the rule being enforced is that nothing billable can come into
    existence without either a declared cap or a deliberate switch.

    Args:
        inv: an *environment* inventory. A module directory has no budget of its own.
        cap_usd: the hard cap.
        kill_switch_usd: the threshold at which the environment is deleted.

    Returns:
        The violations found: a missing budget, a default above the cap, or a kill switch that is
        not below the budget.
    """
    out: list[Violation] = []
    budgets = [block for block in inv.of_kind("variable") if block.name == "budget_usd"]
    switches = [block for block in inv.of_kind("variable") if block.name == "kill_switch_usd"]
    if not budgets:
        if is_gated_off(inv):
            return out
        out.append(
            Violation(
                code="NO_BUDGET",
                file=inv.files[0] if inv.files else inv.root,
                detail="no budget_usd variable and no enabled=false gate: the credit has to have "
                "a declared cap",
            )
        )
        return out
    if not switches:
        out.append(
            Violation(
                code="NO_KILL_SWITCH",
                file=budgets[0].file,
                detail="no kill_switch_usd variable",
            )
        )
    budget_default = _number(budgets[0].assignments().get("default"))
    switch_default = _number(switches[0].assignments().get("default")) if switches else None
    if budget_default is None or budget_default > cap_usd:
        out.append(
            Violation(
                code="BUDGET_ABOVE_CAP",
                file=budgets[0].file,
                address=budgets[0].address,
                detail=f"default {budget_default} is not at or below the {cap_usd} USD cap",
            )
        )
    if (
        switch_default is not None
        and budget_default is not None
        and switch_default >= budget_default
    ):
        out.append(
            Violation(
                code="KILL_SWITCH_TOO_HIGH",
                file=switches[0].file,
                address=switches[0].address,
                detail=f"kill switch {switch_default} must be below the budget {budget_default}",
            )
        )
    if switch_default is not None and switch_default > kill_switch_usd:
        out.append(
            Violation(
                code="KILL_SWITCH_TOO_HIGH",
                file=switches[0].file,
                address=switches[0].address,
                detail=f"default {switch_default} is above the agreed {kill_switch_usd} USD",
            )
        )
    return out


def _number(value: str | None) -> float | None:
    """Read a numeric default, or None when it is not a plain number."""
    if value is None:
        return None
    try:
        return float(value.strip())
    except ValueError:
        return None


def check_all(
    inv: Inventory,
    *,
    ledger: str | None = None,
    environment: bool = False,
) -> list[Violation]:
    """Run every rule that applies.

    Args:
        inv: the inventory to check.
        ledger: the text of ``COSTS.md``. The cost-note rule is skipped when it is not given.
        environment: True for an environment directory, which must also carry the budget.

    Returns:
        Every violation, in rule order.
    """
    out = [
        *check_forbidden(inv),
        *check_skus(inv),
        *check_tags(inv),
        *check_variables(inv),
        *check_secrets(inv),
        *check_variable_descriptions(inv),
    ]
    if ledger is not None:
        out.extend(missing_cost_notes(inv, ledger))
    if environment:
        out.extend(check_budget(inv))
    return out


def describe(violations: Iterable[Violation]) -> str:
    """Return the report a CI job prints."""
    rows = list(violations)
    if not rows:
        return "iac guard: no violations"
    lines = [f"iac guard: {len(rows)} violation(s)"]
    lines.extend(f"  {violation.describe()}" for violation in rows)
    return "\n".join(lines)


def environments(root: Path | str = "infra/terraform/envs") -> tuple[Path, ...]:
    """Return every environment directory, in name order."""
    base = Path(root)
    if not base.is_dir():
        return ()
    return tuple(sorted(path for path in base.iterdir() if path.is_dir()))


def modules(root: Path | str = "infra/terraform/modules") -> tuple[Path, ...]:
    """Return every module directory, in name order."""
    base = Path(root)
    if not base.is_dir():
        return ()
    return tuple(sorted(path for path in base.iterdir() if path.is_dir()))


def module_calls_resolve(inv: Inventory, *, root: Path | str) -> Sequence[Violation]:
    """Require every ``module`` call to point at a directory that exists and holds Terraform."""
    base = Path(root)
    out: list[Violation] = []
    for block in inv.of_kind("module"):
        source = block.assignments().get("source", "")
        quoted = _QUOTED.search(source)
        if quoted is None:
            out.append(
                Violation(
                    code="MODULE_SOURCE_MISSING",
                    file=block.file,
                    address=block.address,
                    detail="no source",
                )
            )
            continue
        target = (base / quoted.group(1)).resolve()
        if not target.is_dir() or not any(target.glob("*.tf")):
            out.append(
                Violation(
                    code="MODULE_SOURCE_BROKEN",
                    file=block.file,
                    address=block.address,
                    detail=f"source {quoted.group(1)!r} is not a Terraform directory",
                )
            )
    return out
