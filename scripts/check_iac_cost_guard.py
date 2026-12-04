"""Run the Terraform cost guard over `infra/terraform` and report what it finds.

The rules themselves live in :mod:`tideline.finops.iac` and are tested in
`tests/unit/test_terraform_validate.py`; this is the command a CI job and a human both run:

    python scripts/check_iac_cost_guard.py

It checks every environment and every module, prints each violation with its file and address, and
exits non-zero if anything is wrong. It never runs `terraform` and never touches Azure, so it is
safe on any machine and costs nothing.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tideline.finops.iac import (
    Violation,
    check_all,
    describe,
    environments,
    inventory,
    module_calls_resolve,
    modules,
)


def run(root: Path) -> list[Violation]:
    """Check every environment and module under *root* and return the violations found."""
    ledger_path = root / "COSTS.md"
    ledger = ledger_path.read_text(encoding="utf-8") if ledger_path.is_file() else None
    found: list[Violation] = []

    for env in environments(root / "envs"):
        print(f"== environment {env.name}")
        violations = [
            *check_all(inventory(env), ledger=ledger, environment=True),
            *module_calls_resolve(inventory(env), root=env),
        ]
        print(describe(violations))
        found.extend(violations)

    for module in modules(root / "modules"):
        print(f"-- module {module.name}")
        violations = check_all(inventory(module), ledger=ledger)
        print(describe(violations))
        found.extend(violations)

    return found


def main(argv: list[str] | None = None) -> int:
    """Entry point. Returns 0 when the Terraform breaks no cost rule."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("infra/terraform"),
        help="Terraform root holding envs/ and modules/.",
    )
    args = parser.parse_args(argv)

    if not args.root.is_dir():
        print(f"no Terraform at {args.root}; nothing to check")
        return 0

    violations = run(args.root)
    if violations:
        print(f"\ncost guard FAILED: {len(violations)} violation(s)", file=sys.stderr)
        return 1
    print("\ncost guard passed: no forbidden service, no premium SKU, every cost noted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
