#!/usr/bin/env python3
"""Enforce TIDELINE coverage gates from a coverage.xml report.

Gates (section 11 of the master prompt):

* overall line coverage >= 80%
* core package coverage >= 90% for
  ``ingest``, ``streaming``, ``detect``, ``ledger``, ``oracle``, ``tenancy``

Usage::

    python scripts/coverage_gate.py --xml coverage.xml
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

CORE_PACKAGES: tuple[str, ...] = (
    "ingest",
    "streaming",
    "detect",
    "ledger",
    "oracle",
    "tenancy",
)
OVERALL_MIN = 80.0
CORE_MIN = 90.0


def _normalise(filename: str) -> str:
    """Return a posix path relative to the source root."""
    return filename.replace("\\", "/")


def parse(xml_path: Path) -> tuple[float, dict[str, float], dict[str, tuple[int, int]]]:
    """Return (overall percent, per-core-package percent, per-package hit/total counts)."""
    tree = ET.parse(xml_path)  # noqa: S314 - local CI artefact, not untrusted input
    root = tree.getroot()

    totals: dict[str, tuple[int, int]] = {}
    overall_hit = 0
    overall_total = 0

    for class_el in root.iter("class"):
        filename = _normalise(class_el.get("filename", ""))
        lines = class_el.find("lines")
        if lines is None:
            continue
        hit = 0
        total = 0
        for line_el in lines.iter("line"):
            if line_el.get("branch") == "true" and line_el.get("hits") is None:
                continue
            total += 1
            if int(line_el.get("hits", "0")) > 0:
                hit += 1
        overall_hit += hit
        overall_total += total

        package = "other"
        for candidate in CORE_PACKAGES:
            if f"/{candidate}/" in filename or filename.startswith(f"{candidate}/"):
                package = candidate
                break
        prev_hit, prev_total = totals.get(package, (0, 0))
        totals[package] = (prev_hit + hit, prev_total + total)

    overall = 100.0 * overall_hit / overall_total if overall_total else 0.0
    per_core = {
        name: (100.0 * hit / total if total else 0.0)
        for name, (hit, total) in totals.items()
        if name in CORE_PACKAGES
    }
    return overall, per_core, totals


def main() -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml", default="coverage.xml", type=Path)
    parser.add_argument("--overall-min", default=OVERALL_MIN, type=float)
    parser.add_argument("--core-min", default=CORE_MIN, type=float)
    args = parser.parse_args()

    if not args.xml.exists():
        print(f"coverage report not found: {args.xml}", file=sys.stderr)
        return 2

    overall, per_core, totals = parse(args.xml)

    failures: list[str] = []
    print(f"overall line coverage: {overall:.2f}% (gate {args.overall_min:.0f}%)")
    if overall < args.overall_min:
        failures.append(f"overall {overall:.2f}% < {args.overall_min:.0f}%")

    core_hit = sum(totals.get(p, (0, 0))[0] for p in CORE_PACKAGES)
    core_total = sum(totals.get(p, (0, 0))[1] for p in CORE_PACKAGES)
    core_overall = 100.0 * core_hit / core_total if core_total else 0.0
    print(f"core packages combined: {core_overall:.2f}% (gate {args.core_min:.0f}%)")
    for name in CORE_PACKAGES:
        pct = per_core.get(name)
        if pct is None:
            print(f"  - {name:<10} no measured lines")
            continue
        print(f"  - {name:<10} {pct:6.2f}%")
    if core_total and core_overall < args.core_min:
        failures.append(f"core {core_overall:.2f}% < {args.core_min:.0f}%")

    if failures:
        print("\ncoverage gate FAILED: " + "; ".join(failures), file=sys.stderr)
        return 1
    print("\ncoverage gate passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
