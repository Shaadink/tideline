"""The three-pillar proof.

A chaos scenario passes only if all three hold:

**Pillar 1 - conservation.** Zero unaccounted events. Every delivery received exactly one
disposition, every row the lane splitter was given reached exactly one destination, every envelope
became exactly one Silver row, and every vessel event reached exactly one publishing outcome. This
is the pillar that catches silent loss, which is the failure mode a data platform is least likely
to notice and most likely to be sued over.

**Pillar 2 - idempotence.** Zero duplicate business effects. One live version per identity, a
Bronze batch that lands once however often it is offered, and - the strongest form - a second
independent run over the same deliveries that produces byte-identical fingerprints. That last
check says the output is a function of the input and of nothing else: not of the wall clock, not
of dictionary ordering, not of which machine it ran on.

**Pillar 3 - parity.** Agreement with an independent recomputation. The DuckDB oracle reads only
the truth ledger (architecture rule 6) and derives what should have happened; every delivery,
every Bronze row and every live dark window must match.

Each pillar reports its own sub-checks, and a failure names the check rather than just failing, so
a red chaos run points at a mechanism instead of a mood.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from tideline.chaos.runner import ChaosRun, replay
from tideline.common.errors import ProofFailure
from tideline.ingest.dispositions import ALL_DISPOSITIONS
from tideline.oracle.batch_oracle import COMPARISON_FILES, BatchOracle, build_oracle

#: How many mismatching rows a failing parity check reports before it stops listing them.
MAX_REPORTED_MISMATCHES: Final[int] = 10

#: How far before a declared silence a window may start and still count as that silence. A window
#: begins at the last position *before* the hull went quiet, which is one reporting step earlier.
BEHAVIOUR_WINDOW_GRACE_MS: Final[int] = 10 * 60_000


class Pillar(StrEnum):
    """The three independent claims a chaos run has to support."""

    #: Nothing was lost: every input reached exactly one accounted-for outcome.
    CONSERVATION = "CONSERVATION"
    #: Nothing happened twice: one live effect per identity, and replay changes nothing.
    IDEMPOTENCE = "IDEMPOTENCE"
    #: An independent recomputation from the truth ledger agrees.
    PARITY = "PARITY"

    @property
    def claim(self) -> str:
        """One line stating what this pillar asserts, for receipts and the UI."""
        match self:
            case Pillar.CONSERVATION:
                return "0 unaccounted events"
            case Pillar.IDEMPOTENCE:
                return "0 duplicate business effects"
            case _:
                return "parity with an independent DuckDB oracle"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One sub-check of one pillar."""

    name: str
    passed: bool
    observed: Any = None
    expected: Any = None
    detail: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "name": self.name,
            "passed": self.passed,
            "observed": self.observed,
            "expected": self.expected,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class PillarResult:
    """Whether one pillar holds, and the sub-checks that decided it."""

    pillar: Pillar
    checks: tuple[CheckResult, ...]
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """True when every sub-check passed."""
        return all(check.passed for check in self.checks)

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        """The sub-checks that failed."""
        return tuple(check for check in self.checks if not check.passed)

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "pillar": str(self.pillar),
            "claim": self.pillar.claim,
            "passed": self.passed,
            "checks": [check.to_row() for check in self.checks],
            "detail": dict(self.detail),
        }


@dataclass(frozen=True, slots=True)
class ThreePillarProof:
    """The verdict on one chaos run."""

    scenario: str
    results: tuple[PillarResult, ...]

    @property
    def ok(self) -> bool:
        """True when all three pillars hold."""
        return all(result.passed for result in self.results)

    def result(self, pillar: Pillar) -> PillarResult:
        """Return one pillar's result.

        Raises:
            KeyError: if the pillar was not evaluated.
        """
        for result in self.results:
            if result.pillar is pillar:
                return result
        raise KeyError(f"pillar not evaluated: {pillar}")

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        """Every failing sub-check across all three pillars."""
        return tuple(check for result in self.results for check in result.failures)

    def assert_ok(self) -> None:
        """Check all three pillars hold.

        Raises:
            ProofFailure: naming every failing sub-check. A chaos run that cannot prove itself is
                a failure of the run, never something to be re-rolled until it passes.
        """
        if self.ok:
            return
        raise ProofFailure(
            "the three-pillar proof failed",
            scenario=self.scenario,
            pillars=[str(result.pillar) for result in self.results if not result.passed],
            failures=[
                f"{check.name}: observed {check.observed!r}, expected {check.expected!r}"
                f"{' - ' + check.detail if check.detail else ''}"
                for check in self.failures[:MAX_REPORTED_MISMATCHES]
            ],
        )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "scenario": self.scenario,
            "ok": self.ok,
            "pillars": [result.to_row() for result in self.results],
        }

    def summary(self) -> str:
        """Return a one-line summary for a terminal or a commit message."""
        parts = [
            f"{result.pillar}={'pass' if result.passed else 'FAIL'}" for result in self.results
        ]
        return f"{self.scenario}: {' '.join(parts)}"


def check_conservation(run: ChaosRun) -> PillarResult:
    """Evaluate pillar 1 over a completed run."""
    checks: list[CheckResult] = []

    generated = len(run.generated.deliveries)
    checks.append(
        CheckResult(
            name="deliveries_dispositioned",
            passed=run.counter.dispositioned == generated and run.counter.unaccounted == 0,
            observed=run.counter.dispositioned,
            expected=generated,
            detail="every delivery receives exactly one disposition (architecture rule 3)",
        )
    )
    checks.append(
        CheckResult(
            name="unaccounted_deliveries",
            passed=run.counter.unaccounted == 0,
            observed=run.counter.unaccounted,
            expected=0,
        )
    )

    unaccounted_rows = sum(batch.split.unaccounted for batch in run.batches)
    checks.append(
        CheckResult(
            name="lane_split_unaccounted_rows",
            passed=unaccounted_rows == 0,
            observed=unaccounted_rows,
            expected=0,
            detail="hot, deferred and late partition every batch",
        )
    )

    rewound = [
        batch.index
        for batch in run.batches
        if batch.split.watermark_after_ms < batch.split.watermark_before_ms
    ]
    checks.append(
        CheckResult(
            name="watermark_monotone",
            passed=not rewound,
            observed=rewound[:MAX_REPORTED_MISMATCHES],
            expected=[],
            detail="late data never rewinds the watermark (architecture rule 1)",
        )
    )

    facts = sum(
        run.counter.counts.get(disposition, 0)
        for disposition in ALL_DISPOSITIONS
        if disposition.produces_fact
    )
    checks.append(
        CheckResult(
            name="bronze_rows_match_fact_dispositions",
            passed=run.bronze.row_count() == facts,
            observed=run.bronze.row_count(),
            expected=facts,
            detail="every disposition that produces a fact lands exactly one Bronze row",
        )
    )
    checks.append(
        CheckResult(
            name="silver_rows_match_bronze_rows",
            passed=len(run.silver) == run.bronze.row_count(),
            observed=len(run.silver),
            expected=run.bronze.row_count(),
            detail="Silver marks rows, it never drops them",
        )
    )

    positions = sum(1 for row in run.silver if row.lat is not None)
    position_events = sum(1 for event in run.events if not event.kind.is_silence)
    checks.append(
        CheckResult(
            name="position_events_match_positions",
            passed=position_events == positions,
            observed=position_events,
            expected=positions,
        )
    )
    checks.append(
        CheckResult(
            name="publish_outcomes_accounted",
            passed=run.publish.unaccounted == 0,
            observed=run.publish.unaccounted,
            expected=0,
            detail="every vessel event is published, revised, retracted or ignored",
        )
    )
    return PillarResult(
        pillar=Pillar.CONSERVATION,
        checks=tuple(checks),
        detail={
            "equation": "delivered = accepted + duplicate + collision + quarantined "
            "+ deferred + policy_rejected"
        },
    )


def check_idempotence(run: ChaosRun, *, replay_root: Path | None = None) -> PillarResult:
    """Evaluate pillar 2 over a completed run, replaying it to compare fingerprints."""
    checks: list[CheckResult] = []
    sink = run.publisher.sink

    duplicates = sink.duplicate_identities()
    checks.append(
        CheckResult(
            name="no_duplicate_live_effects",
            passed=not duplicates,
            observed=[list(identity) for identity in duplicates[:MAX_REPORTED_MISMATCHES]],
            expected=[],
            detail="one live version per (effect_id, code) (architecture rule 5)",
        )
    )

    live = sink.live_effects()
    checks.append(
        CheckResult(
            name="one_live_version_per_identity",
            passed=len({effect.identity for effect in live}) == len(live),
            observed=len(live),
            expected=len({effect.identity for effect in live}),
        )
    )

    before = run.bronze.row_count()
    digest_before = sink.effects_digest()
    reoffered = 0
    for batch in run.batches:
        if batch.bronze is None:
            continue
        rows = run.bronze.read_batch(batch.bronze.batch_id)
        receipt = run.bronze.write(rows)
        reoffered += 1
        if receipt.was_written:
            checks.append(
                CheckResult(
                    name="bronze_batch_replay_wrote_again",
                    passed=False,
                    observed=batch.bronze.batch_id,
                    expected="already_present",
                    detail="re-offering a batch must be a no-op",
                )
            )
    checks.append(
        CheckResult(
            name="bronze_row_count_stable_under_replay",
            passed=run.bronze.row_count() == before,
            observed=run.bronze.row_count(),
            expected=before,
            detail=f"{reoffered} batches re-offered",
        )
    )
    checks.append(
        CheckResult(
            name="effects_digest_stable_under_bronze_replay",
            passed=sink.effects_digest() == digest_before,
            observed=sink.effects_digest()[:16],
            expected=digest_before[:16],
        )
    )

    root = (run.root / "replay") if replay_root is None else replay_root
    second = replay(run, root=root)
    first_prints = run.fingerprints()
    second_prints = second.fingerprints()
    for stage in sorted(first_prints):
        checks.append(
            CheckResult(
                name=f"replay_fingerprint_{stage}",
                passed=first_prints[stage] == second_prints.get(stage),
                observed=(second_prints.get(stage) or "")[:16],
                expected=first_prints[stage][:16],
                detail="a second independent run over the same deliveries must agree exactly",
            )
        )

    unchanged = [
        correction
        for correction in run.publisher.corrector.log.corrections()
        if not correction.is_first_statement and not correction.changed_content
    ]
    return PillarResult(
        pillar=Pillar.IDEMPOTENCE,
        checks=tuple(checks),
        detail={
            "live_effects": len(live),
            "corrections": len(run.publisher.corrector.log),
            "corrections_without_content_change": len(unchanged),
            "replay_root": str(root),
        },
    )


def check_parity(run: ChaosRun, oracle: BatchOracle) -> PillarResult:
    """Evaluate pillar 3 against an oracle that already holds this run's observed tables."""
    checks: list[CheckResult] = []
    for name in COMPARISON_FILES:
        rows = oracle.mismatches(name)
        checks.append(
            CheckResult(
                name=name,
                passed=not rows,
                observed=_describe(rows),
                expected=[],
                detail=f"{len(rows)} disagreement(s)",
            )
        )

    expected_counts = oracle.expected_disposition_counts()
    observed_counts = {
        str(disposition): run.counter.counts.get(disposition, 0)
        for disposition in ALL_DISPOSITIONS
        if run.counter.counts.get(disposition, 0)
    }
    checks.append(
        CheckResult(
            name="disposition_counts_agree",
            passed=expected_counts == observed_counts,
            observed=observed_counts,
            expected=expected_counts,
        )
    )

    expected_windows = {
        (str(row["vessel_key"]), int(row["window_start_ms"])) for row in oracle.expected_silence()
    }
    live_windows = {
        (window.vessel_key, window.window_start_ms) for window in run.publisher.live_windows()
    }
    checks.append(
        CheckResult(
            name="live_window_set_agrees",
            passed=expected_windows == live_windows,
            observed=sorted(live_windows - expected_windows)[:MAX_REPORTED_MISMATCHES],
            expected=sorted(expected_windows - live_windows)[:MAX_REPORTED_MISMATCHES],
            detail="left: published but unsupported; right: supported but never published",
        )
    )

    declared = _declared_behaviour_checks(run, expected_windows)
    checks.extend(declared)
    return PillarResult(
        pillar=Pillar.PARITY,
        checks=tuple(checks),
        detail={
            "expected_windows": len(expected_windows),
            "live_windows": len(live_windows),
            "oracle_tables": len(oracle.expected_dispositions()),
        },
    )


def _declared_behaviour_checks(
    run: ChaosRun, expected_windows: set[tuple[str, int]]
) -> list[CheckResult]:
    """Check the scenario found what its author planted.

    This is weaker than the window-by-window comparison and deliberately kept separate: it asks
    whether each declared silence produced *some* finding for that hull inside its window, which
    catches a scenario that proves nothing because its faults cancelled out.
    """
    checks: list[CheckResult] = []
    for behaviour in run.ledger.behaviours:
        if not behaviour.expect_finding:
            continue
        inside = [
            start
            for vessel_key, start in expected_windows
            if vessel_key == behaviour.vessel_key
            and behaviour.from_ts_ms - BEHAVIOUR_WINDOW_GRACE_MS <= start <= behaviour.to_ts_ms
        ]
        checks.append(
            CheckResult(
                name=f"declared_silence_detected[{behaviour.behaviour_id}]",
                passed=bool(inside),
                observed=sorted(inside),
                expected=f"a window overlapping {behaviour.from_ts_ms}..{behaviour.to_ts_ms}",
                detail=f"{behaviour.kind} of {behaviour.span_ms} ms",
            )
        )
    return checks


def prove(
    run: ChaosRun,
    *,
    oracle: BatchOracle | None = None,
    replay_root: Path | None = None,
) -> ThreePillarProof:
    """Evaluate all three pillars over a completed chaos run.

    Args:
        run: the completed run.
        oracle: an oracle already loaded with this run's truth and observed tables. One is built
            and closed here when omitted.
        replay_root: where the idempotence replay writes its Bronze dataset.

    Returns:
        The verdict, which the caller can inspect or assert on.
    """
    owned = oracle is None
    engine = build_oracle(run.ledger) if oracle is None else oracle
    try:
        if owned:
            engine.load_observed(run.observed_tables())
        results = (
            check_conservation(run),
            check_idempotence(run, replay_root=replay_root),
            check_parity(run, engine),
        )
    finally:
        if owned:
            engine.close()
    return ThreePillarProof(scenario=run.scenario, results=results)


def _describe(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return a bounded, printable view of mismatching rows."""
    return [dict(row) for row in rows[:MAX_REPORTED_MISMATCHES]]


def conservation_equation() -> str:
    """Return the conservation equation pillar 1 asserts, for receipts and documentation."""
    terms = " + ".join(str(disposition).lower() for disposition in ALL_DISPOSITIONS)
    return f"delivered = {terms}"


def disposition_breakdown(run: ChaosRun) -> dict[str, int]:
    """Return the run's dispositions in canonical order, including the zeros."""
    return {
        str(disposition): run.counter.counts.get(disposition, 0) for disposition in ALL_DISPOSITIONS
    }
