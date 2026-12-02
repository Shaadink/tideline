#!/usr/bin/env python3
"""Fail if documentation presents unmeasured numbers as measured (architecture rule 9).

A *claim* is a line that contains a number **and** claim context (throughput, latency, cost,
coverage, availability, state size, a timing result...). Every claim must carry an honesty label:

``[LOCAL]``
    measured on the development machine
``[AZURE]`` / ``[DATABRICKS]``
    measured in that cloud
``[MEASURED]``
    measured, source stated on the same line
``[EXTRAPOLATED]``
    arithmetic on top of measured numbers
``[TARGET]``
    not measured at all
``[SPEC]``
    a documented guarantee of a third-party component, not our measurement
``SYNTHETIC``
    derived from generated data

Lines that are plainly *configuration* (a budget, a cap, a threshold, an SLO, a parameter, a
version, a port, a trigger interval) are not claims and need no label. Fenced code blocks are
skipped entirely.

Two further rules:

* a file describing generated/planted data must contain the word ``SYNTHETIC``;
* ``demo/linkedin_post.md`` may not contain ``[TARGET]`` at all.

Run with no arguments; it scans the repository itself.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SCAN_GLOBS: tuple[str, ...] = (
    "docs/**/*.md",
    "demo/**/*.md",
    "README.md",
    "LIMITATIONS.md",
    "ops/**/*.md",
)

LABELS: tuple[str, ...] = (
    "[LOCAL]",
    "[AZURE]",
    "[DATABRICKS]",
    "[MEASURED]",
    "[EXTRAPOLATED]",
    "[TARGET]",
    "[SPEC]",
    "SYNTHETIC",
)

NUMBER_RE = re.compile(r"(?<![\w.])\d[\d,._]*(?:\.\d+)?")

# Words that turn a number into a claim about achieved behaviour, cost or quality.
CLAIM_CONTEXT_RE = re.compile(
    r"""
    \b(?:
        throughput | events?/s | msgs?/s | rows?/s | req/s | rps | per\ core
      | latency | p50 | p95 | p99 | end-to-end | round-trip
      | measured | achieved | benchmark(?:ed)? | observed | sustained | reached
      | cost | costs | spend | spent | bill(?:ed)? | USD | per\ 1M
      | bytes?/vessel | state\ size | state\ bytes | footprint
      | (?:test|code|line|branch|mutation)\ coverage | mutation\ score
      | uptime | availability | error\ budget\ burn
      | revocation\ time | restore\ time | recovery\ time | RTO | RPO
      | precision | recall | f1 | auc | accuracy
      | took | completed\ in | elapsed
    )\b
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Words that mark a number as configuration, a requirement or a goal rather than a result.
CONFIG_CONTEXT_RE = re.compile(
    r"""
    \b(?:
        budget | cap | capped | limit | limits | threshold | quota | gate | gates
      | slo | sli | objective | requirement | requires | required
      | parameter | parameters | default | defaults | config | configured | setting
      | version | pinned | pin | port | ports | retention | window | watermark | lateness
      | trigger | interval | cadence | timeout | ttl | seed | partitions | replicas
      | must | should | plan | planned | allowance | tier | sku | ram | memory\ cap
    )\b
    """,
    re.VERBOSE | re.IGNORECASE,
)

SYNTH_HINT_RE = re.compile(
    r"\b(planted|generated data|synthetic|transposed|fabricated|seeded vessel)\b",
    re.IGNORECASE,
)


def iter_files() -> list[Path]:
    """Return every markdown file in scope, deduplicated and sorted."""
    seen: set[Path] = set()
    for pattern in SCAN_GLOBS:
        for path in REPO_ROOT.glob(pattern):
            if path.is_file():
                seen.add(path)
    return sorted(seen)


SKIP_SECTION_RE = re.compile(r"revisit|future work|out of scope|open question", re.IGNORECASE)


def prose_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Return (1-based line number, text) for claim-bearing prose.

    Skips fenced code blocks, and skips whole sections whose heading says the section describes
    conditions or future work rather than results (for example "Revisit trigger").
    """
    out: list[tuple[int, str]] = []
    in_fence = False
    skipping = False
    for index, raw in enumerate(lines, start=1):
        stripped = raw.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("#"):
            skipping = bool(SKIP_SECTION_RE.search(stripped))
            continue
        if not skipping:
            out.append((index, raw))
    return out


def is_unlabelled_claim(line: str) -> bool:
    """Return True when the line makes a numeric claim and carries no honesty label."""
    if any(label in line for label in LABELS):
        return False
    if not NUMBER_RE.search(line):
        return False
    if not CLAIM_CONTEXT_RE.search(line):
        return False
    return not CONFIG_CONTEXT_RE.search(line)


def check_file(path: Path) -> list[str]:
    """Return a list of human-readable problems for one file."""
    problems: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    rel = path.relative_to(REPO_ROOT).as_posix()

    for lineno, line in prose_lines(text.splitlines()):
        if is_unlabelled_claim(line):
            problems.append(
                f"{rel}:{lineno}: numeric claim without an honesty label "
                f"({', '.join(LABELS[:6])}): {line.strip()[:110]}"
            )

    if SYNTH_HINT_RE.search(text) and "SYNTHETIC" not in text:
        problems.append(
            f"{rel}: describes generated/planted data but never says SYNTHETIC (rule 9)"
        )

    if rel == "demo/linkedin_post.md" and "[TARGET]" in text:
        problems.append(f"{rel}: the launch post may only contain measured numbers, not [TARGET]")

    return problems


def main() -> int:
    """Print every problem and return a non-zero exit code if any were found."""
    files = iter_files()
    problems: list[str] = []
    for path in files:
        problems.extend(check_file(path))

    if problems:
        print("honesty-label check FAILED:\n", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            "\nLabel the number, or move it into a code block if it is configuration.",
            file=sys.stderr,
        )
        return 1

    print(f"honesty-label check passed over {len(files)} file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
