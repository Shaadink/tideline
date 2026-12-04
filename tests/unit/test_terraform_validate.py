"""Module 10: the Terraform skeleton and the cost guard over it (feature P3).

The credit is 199.83 USD, it expires on 14 December, and `terraform apply` is the one command in
this repository that can spend it. So the rules that keep the deployment affordable are tests
rather than review notes:

* the first class proves the guard actually catches each violation, by planting one;
* the second runs it over the real `infra/terraform` tree, which must be clean;
* the third checks the things a guard cannot see - pinned providers, a documented backend, no real
  subscription id or address committed, a cost ledger that covers every billable resource;
* the last runs `terraform fmt` and `terraform validate` when the binary is present, and skips
  loudly when it is not. The development box has no Terraform installed, and a test that silently
  needed one would be a test that silently stopped running.

Nothing here applies anything. `terraform apply` creates resources that cost the owner money and
is never run unattended (D-051).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tideline.finops.iac import (
    ALLOWED_SKUS,
    BILLABLE_TYPES,
    FORBIDDEN_TYPES,
    check_all,
    check_budget,
    check_forbidden,
    check_secrets,
    check_skus,
    check_tags,
    check_variable_descriptions,
    check_variables,
    describe,
    environments,
    inventory,
    is_gated_off,
    missing_cost_notes,
    module_calls_resolve,
    modules,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
TERRAFORM_ROOT = REPO_ROOT / "infra" / "terraform"
COSTS = TERRAFORM_ROOT / "COSTS.md"

#: Present when Terraform is installed, which it is not on the development box.
TERRAFORM = shutil.which("terraform")

CLEAN = """
variable "location" {
  description = "Azure region."
  type        = string
  default     = "northeurope"
}

resource "azurerm_storage_account" "main" {
  name                     = "tdlprod"
  location                 = var.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
  tags                     = { project = "tideline" }
}
"""


def write(tmp_path: Path, body: str, *, name: str = "main.tf") -> Path:
    """Write one Terraform file into a temporary directory and return the directory."""
    (tmp_path / name).write_text(body, encoding="utf-8")
    return tmp_path


def codes(violations: object) -> set[str]:
    """The violation codes in a result."""
    return {violation.code for violation in violations}  # type: ignore[attr-defined]


class TestGuardCatchesViolations:
    """Every rule, proved by planting the thing it is supposed to refuse."""

    def test_a_clean_file_passes(self, tmp_path: Path) -> None:
        inv = inventory(write(tmp_path, CLEAN))
        assert check_all(inv, ledger=COSTS.read_text(encoding="utf-8")) == []

    def test_a_forbidden_service_is_refused(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_api_management" "gateway" {
  name = "tdl-apim"
  tags = {}
}
"""
        violations = check_forbidden(inventory(write(tmp_path, body)))
        assert codes(violations) == {"FORBIDDEN_RESOURCE"}
        assert "API Management" in violations[0].detail

    @pytest.mark.parametrize(
        "resource_type",
        [
            "azurerm_cognitive_account",
            "azurerm_application_gateway",
            "azurerm_nat_gateway",
            "azurerm_firewall",
            "azurerm_kubernetes_cluster",
            "azurerm_load_test",
        ],
    )
    def test_each_forbidden_service_from_the_constraint_is_named(self, resource_type: str) -> None:
        # CLAUDE.md section 3 lists these; the list is code so it cannot be forgotten.
        assert resource_type in FORBIDDEN_TYPES

    def test_a_premium_sku_is_refused(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_storage_account" "main" {
  name         = "tdlprod"
  account_tier = "Premium"
  tags         = {}
}
"""
        violations = check_skus(inventory(write(tmp_path, body)))
        assert codes(violations) == {"PREMIUM_SKU"}

    def test_a_sku_from_a_variable_is_left_to_its_own_validation(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_postgresql_flexible_server" "main" {
  name     = "tdl-pg"
  sku_name = var.sku_name
  tags     = {}
}
"""
        assert check_skus(inventory(write(tmp_path, body))) == []

    def test_an_untagged_resource_is_refused(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_storage_account" "main" {
  name = "tdlprod"
}
"""
        violations = check_tags(inventory(write(tmp_path, body)))
        assert codes(violations) == {"MISSING_TAGS"}
        assert "orphan check" in violations[0].detail

    def test_a_resource_that_cannot_carry_tags_is_not_asked_to(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_role_assignment" "blob" {
  scope        = "/subscriptions/x"
  principal_id = "y"
}
"""
        assert check_tags(inventory(write(tmp_path, body))) == []

    def test_an_undeclared_variable_is_refused(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_storage_account" "main" {
  name     = "tdlprod"
  location = var.nowhere
  tags     = {}
}
"""
        violations = check_variables(inventory(write(tmp_path, body)))
        assert codes(violations) == {"UNDECLARED_VARIABLE"}

    def test_a_variable_nobody_uses_is_reported(self, tmp_path: Path) -> None:
        body = """
variable "leftover" {
  description = "Nothing reads this."
  type        = string
}
"""
        violations = check_variables(inventory(write(tmp_path, body)))
        assert codes(violations) == {"UNUSED_VARIABLE"}

    def test_a_literal_password_is_refused(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_postgresql_flexible_server" "main" {
  name                   = "tdl-pg"
  administrator_password = "hunter2"
  tags                   = {}
}
"""
        violations = check_secrets(inventory(write(tmp_path, body)))
        assert codes(violations) == {"HARDCODED_SECRET"}

    def test_a_password_from_a_resource_is_not_a_literal(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_postgresql_flexible_server" "main" {
  name                   = "tdl-pg"
  administrator_password = random_password.admin.result
  tags                   = {}
}
"""
        assert check_secrets(inventory(write(tmp_path, body))) == []

    def test_an_email_address_in_a_committed_file_is_refused(self, tmp_path: Path) -> None:
        # The owner's address is a personal detail, not configuration.
        body = """
variable "contact" {
  description = "Who to tell."
  type        = string
  default     = "someone@realdomain.com"
}
"""
        violations = check_secrets(inventory(write(tmp_path, body)))
        assert codes(violations) == {"EMAIL_ADDRESS"}

    def test_a_variable_with_no_description_is_refused(self, tmp_path: Path) -> None:
        body = """
variable "mystery" {
  type = string
}
"""
        violations = check_variable_descriptions(inventory(write(tmp_path, body)))
        assert codes(violations) == {"MISSING_DESCRIPTION"}

    def test_a_billable_resource_with_no_cost_note_is_refused(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_databricks_workspace" "main" {
  name = "tdl-dbx"
  tags = {}
}
"""
        violations = missing_cost_notes(inventory(write(tmp_path, body)), "nothing here")
        assert codes(violations) == {"NO_COST_NOTE"}

    def test_a_free_resource_needs_no_cost_note(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_virtual_network" "main" {
  name = "tdl-vnet"
  tags = {}
}
"""
        assert missing_cost_notes(inventory(write(tmp_path, body)), "") == []

    def test_an_environment_with_no_budget_is_refused(self, tmp_path: Path) -> None:
        inv = inventory(write(tmp_path, CLEAN))
        assert codes(check_budget(inv)) == {"NO_BUDGET"}

    def test_a_budget_above_the_cap_is_refused(self, tmp_path: Path) -> None:
        body = """
variable "budget_usd" {
  description = "Cap."
  type        = number
  default     = 500
}

variable "kill_switch_usd" {
  description = "Delete at."
  type        = number
  default     = 170
}

output "budget" {
  description = "Echo."
  value       = var.budget_usd + var.kill_switch_usd
}
"""
        assert "BUDGET_ABOVE_CAP" in codes(check_budget(inventory(write(tmp_path, body))))

    def test_a_kill_switch_at_or_above_the_budget_is_refused(self, tmp_path: Path) -> None:
        body = """
variable "budget_usd" {
  description = "Cap."
  type        = number
  default     = 180
}

variable "kill_switch_usd" {
  description = "Delete at."
  type        = number
  default     = 180
}

output "budget" {
  description = "Echo."
  value       = var.budget_usd + var.kill_switch_usd
}
"""
        assert "KILL_SWITCH_TOO_HIGH" in codes(check_budget(inventory(write(tmp_path, body))))

    def test_an_environment_gated_off_by_default_needs_no_budget(self, tmp_path: Path) -> None:
        # The DR cell is built this way: it cannot come into existence by accident.
        body = """
variable "enabled" {
  description = "Create the cell."
  type        = bool
  default     = false
}

resource "azurerm_resource_group" "dr" {
  count    = var.enabled ? 1 : 0
  name     = "tdl-dr-rg"
  location = "westeurope"
  tags     = {}
}
"""
        inv = inventory(write(tmp_path, body))
        assert is_gated_off(inv)
        assert check_budget(inv) == []

    def test_a_broken_module_source_is_refused(self, tmp_path: Path) -> None:
        body = """
module "nowhere" {
  source = "../../modules/does-not-exist"
}
"""
        violations = module_calls_resolve(inventory(write(tmp_path, body)), root=tmp_path)
        assert codes(violations) == {"MODULE_SOURCE_BROKEN"}

    def test_the_report_is_readable(self, tmp_path: Path) -> None:
        body = """
resource "azurerm_firewall" "fw" {
  name = "tdl-fw"
}
"""
        report = describe(check_all(inventory(write(tmp_path, body))))
        assert "FORBIDDEN_RESOURCE" in report
        assert "main.tf" in report
        assert describe([]) == "iac guard: no violations"


class TestTheRealTree:
    """The Terraform actually committed."""

    def test_both_environments_exist(self) -> None:
        names = [path.name for path in environments(TERRAFORM_ROOT / "envs")]
        assert names == ["azure-dr", "azure-prod"]

    def test_the_modules_the_environments_call_all_exist(self) -> None:
        for env in environments(TERRAFORM_ROOT / "envs"):
            assert module_calls_resolve(inventory(env), root=env) == []

    @pytest.mark.parametrize("env_name", ["azure-prod", "azure-dr"])
    def test_an_environment_breaks_no_rule(self, env_name: str) -> None:
        env = TERRAFORM_ROOT / "envs" / env_name
        violations = check_all(
            inventory(env), ledger=COSTS.read_text(encoding="utf-8"), environment=True
        )
        assert violations == [], describe(violations)

    def test_no_module_breaks_a_rule(self) -> None:
        ledger = COSTS.read_text(encoding="utf-8")
        for module in modules(TERRAFORM_ROOT / "modules"):
            violations = check_all(inventory(module), ledger=ledger)
            assert violations == [], f"{module.name}: {describe(violations)}"

    def test_every_module_is_called_by_an_environment(self) -> None:
        # A module nobody calls is a module nobody checks.
        called = set()
        for env in environments(TERRAFORM_ROOT / "envs"):
            called.update(Path(source).name for source in inventory(env).module_sources())
        on_disk = {module.name for module in modules(TERRAFORM_ROOT / "modules")}
        assert on_disk - called == set()

    def test_the_production_environment_creates_one_resource_group(self) -> None:
        # The teardown has to be a single delete, so everything lives in one group.
        inv = inventory(TERRAFORM_ROOT / "envs" / "azure-prod")
        groups = [block for block in inv.resources() if block.type_name == "azurerm_resource_group"]
        assert len(groups) == 1

    def test_the_messaging_namespace_is_switched_off_by_default(self) -> None:
        # It is the only always-on billable resource in the environment.
        inv = inventory(TERRAFORM_ROOT / "envs" / "azure-prod")
        switch = next(
            block for block in inv.of_kind("variable") if block.name == "enable_messaging"
        )
        assert switch.assignments()["default"] == "false"

    def test_the_log_workspace_has_a_daily_cap(self) -> None:
        inv = inventory(TERRAFORM_ROOT / "modules" / "observability")
        workspace = next(
            block
            for block in inv.resources()
            if block.type_name == "azurerm_log_analytics_workspace"
        )
        assert "daily_quota_gb" in workspace.assignments()

    def test_the_key_vault_can_be_destroyed(self) -> None:
        # Purge protection cannot be turned off once on, and a vault that survives its resource
        # group would outlive the credit that paid for it.
        inv = inventory(TERRAFORM_ROOT / "modules" / "keyvault")
        vault = next(block for block in inv.resources() if block.type_name == "azurerm_key_vault")
        assert vault.assignments()["purge_protection_enabled"] == "false"

    def test_no_connection_string_or_shared_key_is_used_anywhere(self) -> None:
        # Every app authenticates with the managed identity; a secret that does not exist cannot
        # leak.
        text = "\n".join(path.read_text(encoding="utf-8") for path in TERRAFORM_ROOT.rglob("*.tf"))
        assert "shared_access_key_enabled       = false" in text
        assert "local_authentication_enabled = false" in text
        assert "primary_connection_string" not in text

    def test_every_sku_in_the_tree_is_on_the_allow_list(self) -> None:
        directories = (
            *modules(TERRAFORM_ROOT / "modules"),
            *environments(TERRAFORM_ROOT / "envs"),
        )
        ledger_skus = {
            value
            for directory in directories
            for block in inventory(directory).resources()
            for attribute, raw in block.assignments().items()
            if attribute in {"sku", "sku_name", "account_tier"}
            for value in [raw.strip('"')]
            if not raw.startswith("var.")
        }
        assert ledger_skus <= ALLOWED_SKUS, ledger_skus - ALLOWED_SKUS


class TestConventions:
    """What a guard cannot see."""

    @pytest.mark.parametrize("env_name", ["azure-prod", "azure-dr"])
    def test_the_provider_versions_are_pinned(self, env_name: str) -> None:
        # An unpinned provider is a silent change to infrastructure that costs money.
        text = (TERRAFORM_ROOT / "envs" / env_name / "versions.tf").read_text(encoding="utf-8")
        assert "required_version" in text
        assert 'version = "~> 4.12"' in text

    def test_the_backend_is_declared_and_configured_at_init(self) -> None:
        text = (TERRAFORM_ROOT / "envs" / "azure-prod" / "backend.tf").read_text(encoding="utf-8")
        assert 'backend "azurerm" {}' in text
        assert "-backend-config" in text

    @pytest.mark.parametrize("env_name", ["azure-prod", "azure-dr"])
    def test_an_example_tfvars_exists_and_holds_no_real_account(self, env_name: str) -> None:
        text = (TERRAFORM_ROOT / "envs" / env_name / "terraform.tfvars.example").read_text(
            encoding="utf-8"
        )
        assert "00000000-0000-0000-0000-000000000000" in text
        assert "@" not in text

    def test_real_variable_files_and_state_are_never_committed(self) -> None:
        ignored = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in ("*.tfstate", "terraform.tfvars", ".terraform/"):
            assert pattern in ignored

    def test_no_terraform_file_holds_a_subscription_or_tenant_id(self) -> None:
        import re

        guid = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        for path in TERRAFORM_ROOT.rglob("*.tf"):
            found = guid.findall(path.read_text(encoding="utf-8"))
            assert found == [], f"{path.name} holds {found}"

    def test_the_cost_ledger_covers_every_billable_resource_in_use(self) -> None:
        ledger = COSTS.read_text(encoding="utf-8")
        in_use: set[str] = set()
        directories = (
            *modules(TERRAFORM_ROOT / "modules"),
            *environments(TERRAFORM_ROOT / "envs"),
        )
        for directory in directories:
            in_use.update(inventory(directory).resource_types())
        for type_name in sorted(in_use & BILLABLE_TYPES):
            assert type_name in ledger, f"{type_name} is billable and not in COSTS.md"

    def test_the_cost_ledger_labels_its_numbers_honestly(self) -> None:
        # Architecture rule 9: an unmeasured number says so.
        ledger = COSTS.read_text(encoding="utf-8")
        assert "[ESTIMATE]" in ledger
        assert "199.83" in ledger
        assert "180" in ledger
        assert "170" in ledger

    def test_the_ledger_says_what_is_not_created_and_why(self) -> None:
        ledger = COSTS.read_text(encoding="utf-8")
        for substitute in ("Ollama", "Coraza", "k6", "Container Apps"):
            assert substitute in ledger

    def test_nothing_in_the_tree_runs_apply(self) -> None:
        # The owner's credit is spent by `apply`, and that happens only with the owner watching.
        for path in TERRAFORM_ROOT.rglob("*.md"):
            text = path.read_text(encoding="utf-8")
            if "terraform apply" in text:
                assert "never" in text.lower() or "confirm" in text.lower()


@pytest.mark.skipif(TERRAFORM is None, reason="terraform is not installed on this machine")
class TestTerraformBinary:
    """Run the real thing when it is available. Format and validate only; never plan or apply."""

    def test_the_tree_is_formatted(self) -> None:
        result = subprocess.run(
            [str(TERRAFORM), "fmt", "-check", "-recursive", str(TERRAFORM_ROOT)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("env_name", ["azure-prod", "azure-dr"])
    def test_an_environment_validates(self, env_name: str) -> None:
        env = TERRAFORM_ROOT / "envs" / env_name
        init = subprocess.run(
            [str(TERRAFORM), "init", "-backend=false", "-input=false"],
            cwd=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert init.returncode == 0, init.stdout + init.stderr
        validate = subprocess.run(
            [str(TERRAFORM), "validate", "-no-color"],
            cwd=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert validate.returncode == 0, validate.stdout + validate.stderr
