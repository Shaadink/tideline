#!/usr/bin/env python3
"""Run mutmut over the detectors and enforce a minimum mutation score.

Gate (section 11): mutation score >= 70% on ``src/tideline/detect``.

Usage::

    python scripts/mutation_gate.py --paths src/tideline/detect --min-score 70
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

COUNT_RE = re.compile(r"(\d+)")


def _run(cmd: list[str]) -> tuple[int, str]:
    """Run a command and return (returncode, combined output)."""
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def parse_results(output: str) -> dict[str, int]:
    """Extract killed/survived/timeout/suspicious counts from mutmut's result summary."""
    counts = {"killed": 0, "survived": 0, "timeout": 0, "suspicious": 0, "skipped": 0}
    for key, needles in (
        ("killed", ("killed", "🎉")),
        ("survived", ("survived", "🙁")),
        ("timeout", ("timeout", "⏰")),
        ("suspicious", ("suspicious", "🤔")),
        ("skipped", ("skipped", "🔇")),
    ):
        for line in output.splitlines():
            low = line.lower()
            if any(n in low for n in needles):
                found = COUNT_RE.findall(line)
                if found:
                    counts[key] = max(counts[key], int(found[-1]))
                    break
    return counts


def main() -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", default="src/tideline/detect")
    parser.add_argument("--min-score", default=70.0, type=float)
    parser.add_argument("--tests", default="tests/unit tests/property")
    args = parser.parse_args()

    run_cmd = [
        "mutmut",
        "run",
        "--paths-to-mutate",
        args.paths,
        "--tests-dir",
        args.tests.split()[0],
        "--no-progress",
    ]
    code, output = _run(run_cmd)
    print(output[-8000:])

    _, results = _run(["mutmut", "results"])
    counts = parse_results(output + "\n" + results)

    killed = counts["killed"] + counts["timeout"]
    considered = killed + counts["survived"] + counts["suspicious"]
    if considered == 0:
        print(
            "mutation gate FAILED: mutmut produced no results "
            f"(exit {code}); check that it is installed and the paths exist",
            file=sys.stderr,
        )
        return 1

    score = 100.0 * killed / considered
    print(
        f"mutation score {score:.2f}% over {considered} mutants "
        f"(killed={counts['killed']} timeout={counts['timeout']} "
        f"survived={counts['survived']} suspicious={counts['suspicious']}) "
        f"gate {args.min_score:.0f}%"
    )
    if score < args.min_score:
        print("mutation gate FAILED", file=sys.stderr)
        return 1
    print("mutation gate passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
