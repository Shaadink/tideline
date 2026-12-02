"""Proof receipts: what was proved, about what, by what rules.

A green test run is a claim that evaporates the moment the process exits. A receipt is the same
claim written down with everything needed to check it later: the scenario and its seed, the digest
of the truth ledger the proof was derived from, the digests of each pipeline stage, every pillar
and sub-check, and the rule constants in force. Two receipts of the same scenario from different
days must agree digest for digest; if they do not, something changed that nobody declared.

Receipts are append-only and hash-chained, for the same reason the sanctions ledger is: a proof
you can quietly edit afterwards is not a proof. And every receipt carries its honesty labels -
``[LOCAL]`` or ``[AZURE]`` for where it ran, ``SYNTHETIC`` for what it ran on (architecture rule
9) - so a number lifted out of one into a slide cannot lose its provenance on the way.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from tideline.chaos.runner import ChaosRun
from tideline.common.errors import ProofFailure
from tideline.common.hashing import hash_chain, sha256_text, verify_hash_chain
from tideline.common.timeutil import Clock, SystemClock, iso
from tideline.oracle.pillars import Pillar, PillarResult, ThreePillarProof, conservation_equation

#: Schema version of a receipt row.
RECEIPT_SCHEMA_VERSION: Final[int] = 1

#: Where receipts are written by default, relative to the data directory.
RECEIPT_DIRNAME: Final[str] = "proof"

#: Opening link of the receipt chain.
GENESIS_HASH: Final[str] = "0" * 64

#: Honesty label for a proof produced on the development machine (CLAUDE.md rule 9).
LOCAL_LABEL: Final[str] = "[LOCAL]"

#: Honesty label for the data a chaos proof runs on: generated, not observed.
DATA_LABEL: Final[str] = "SYNTHETIC"


@dataclass(frozen=True, slots=True)
class ProofReceipt:
    """One scenario's proof, written down."""

    scenario: str
    title: str
    ok: bool
    seed: int
    label: str
    data_label: str
    issued_at_ms: int
    truth_digest: str
    scenario_digest: str
    counts: Mapping[str, int]
    fingerprints: Mapping[str, str]
    params: Mapping[str, int]
    pillars: tuple[PillarResult, ...] = ()
    proves: tuple[str, ...] = ()
    injection: Mapping[str, Any] = field(default_factory=dict)
    duration_ms: int = 0
    receipt_schema_version: int = RECEIPT_SCHEMA_VERSION

    @property
    def digest(self) -> str:
        """A stable digest of this receipt's content."""
        return sha256_text(
            "|".join(
                [
                    self.scenario,
                    str(self.seed),
                    self.truth_digest,
                    self.scenario_digest,
                    "1" if self.ok else "0",
                    *(f"{key}={self.fingerprints[key]}" for key in sorted(self.fingerprints)),
                ]
            )
        )

    def pillar(self, pillar: Pillar) -> PillarResult | None:
        """Return one pillar's result, if it was recorded."""
        for result in self.pillars:
            if result.pillar is pillar:
                return result
        return None

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "scenario": self.scenario,
            "title": self.title,
            "ok": self.ok,
            "seed": self.seed,
            "label": self.label,
            "data_label": self.data_label,
            "issued_at_ms": self.issued_at_ms,
            "issued_at": iso(self.issued_at_ms),
            "truth_digest": self.truth_digest,
            "scenario_digest": self.scenario_digest,
            "counts": dict(self.counts),
            "fingerprints": dict(self.fingerprints),
            "params": dict(self.params),
            "pillars": [result.to_row() for result in self.pillars],
            "proves": list(self.proves),
            "injection": dict(self.injection),
            "duration_ms": self.duration_ms,
            "conservation_equation": conservation_equation(),
            "receipt_schema_version": self.receipt_schema_version,
            "digest": self.digest,
        }

    def render(self) -> str:
        """Return the receipt as a short text block, for ``make proof``."""
        lines = [
            f"{self.label} {self.scenario} - {self.title}",
            f"  data: {self.data_label}   seed: {self.seed}   issued: {iso(self.issued_at_ms)}",
            f"  verdict: {'PASS' if self.ok else 'FAIL'}",
        ]
        for result in self.pillars:
            mark = "pass" if result.passed else "FAIL"
            lines.append(f"  {result.pillar:<13} {mark:>4}  {result.pillar.claim}")
            for check in result.failures:
                lines.append(
                    f"      - {check.name}: observed {check.observed!r}, "
                    f"expected {check.expected!r}"
                )
        counts = "  ".join(f"{key}={value}" for key, value in sorted(self.counts.items()))
        lines.append(f"  counts: {counts}")
        lines.append(
            f"  truth: {self.truth_digest[:16]}  effects: "
            f"{self.fingerprints.get('effects', '')[:16]}"
        )
        return "\n".join(lines)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ProofReceipt:
        """Rebuild a receipt from its row form, without its pillar detail.

        The pillar results are kept as rows rather than rebuilt: a stored receipt is evidence of a
        past verdict, and reconstructing live objects from it would invite someone to re-derive the
        verdict from the record instead of from a run.
        """
        return cls(
            scenario=str(row["scenario"]),
            title=str(row.get("title", "")),
            ok=bool(row["ok"]),
            seed=int(row.get("seed", 0)),
            label=str(row.get("label", LOCAL_LABEL)),
            data_label=str(row.get("data_label", DATA_LABEL)),
            issued_at_ms=int(row.get("issued_at_ms", 0)),
            truth_digest=str(row.get("truth_digest", "")),
            scenario_digest=str(row.get("scenario_digest", "")),
            counts=dict(row.get("counts", {})),
            fingerprints=dict(row.get("fingerprints", {})),
            params=dict(row.get("params", {})),
            proves=tuple(row.get("proves", ())),
            injection=dict(row.get("injection", {})),
            duration_ms=int(row.get("duration_ms", 0)),
            receipt_schema_version=int(row.get("receipt_schema_version", RECEIPT_SCHEMA_VERSION)),
        )


def build_receipt(
    run: ChaosRun,
    proof: ThreePillarProof,
    *,
    clock: Clock | None = None,
    label: str = LOCAL_LABEL,
    duration_ms: int = 0,
) -> ProofReceipt:
    """Assemble a receipt from a completed run and its verdict."""
    resolved = SystemClock() if clock is None else clock
    return ProofReceipt(
        scenario=run.scenario,
        title=run.spec.title,
        ok=proof.ok,
        seed=run.spec.seed,
        label=label,
        data_label=DATA_LABEL,
        issued_at_ms=resolved.now_ms(),
        truth_digest=run.ledger.digest(),
        scenario_digest=run.spec.digest(),
        counts=run.counts(),
        fingerprints=run.fingerprints(),
        params=run.ledger.params,
        pillars=proof.results,
        proves=run.spec.proves,
        injection=dict(run.extra.get("injection", {})),
        duration_ms=duration_ms,
    )


class ReceiptLog:
    """An append-only, hash-chained log of proof receipts."""

    __slots__ = ("_entries", "_path")

    def __init__(self, path: Path | None = None) -> None:
        """Create a log, loading any entries already on disk."""
        self._path = path
        self._entries: list[dict[str, Any]] = []
        if path is not None and path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._entries.append(json.loads(line))

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def path(self) -> Path | None:
        """The file the log is written to, if any."""
        return self._path

    @property
    def head(self) -> str | None:
        """The hash of the most recent entry, or None for an empty log."""
        if not self._entries:
            return None
        return str(self._entries[-1]["row_hash"])

    def append(self, receipt: ProofReceipt) -> str:
        """Append a receipt and return the new head hash."""
        payload = receipt.to_row()
        previous = self.head
        row_hash = hash_chain(previous, payload)
        entry = {"prev_hash": previous, "row_hash": row_hash, "payload": payload}
        self._entries.append(entry)
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
        return row_hash

    def entries(self) -> tuple[dict[str, Any], ...]:
        """The raw chain entries, oldest first.

        Deep-copied: a caller holding a handed-out view must not be able to reach back into the
        chain and change what a past verdict said.
        """
        return tuple(copy.deepcopy(entry) for entry in self._entries)

    def receipts(self) -> tuple[ProofReceipt, ...]:
        """The recorded receipts, oldest first."""
        return tuple(ProofReceipt.from_row(entry["payload"]) for entry in self._entries)

    def latest(self) -> dict[str, ProofReceipt]:
        """The most recent receipt per scenario."""
        newest: dict[str, ProofReceipt] = {}
        for receipt in self.receipts():
            newest[receipt.scenario] = receipt
        return newest

    def verify(self) -> int:
        """Recompute the chain and return the number of entries checked.

        Raises:
            ProofFailure: naming the first entry that does not match its content.
        """
        try:
            return verify_hash_chain(self._entries)
        except ValueError as exc:
            raise ProofFailure(
                "the proof receipt log has been altered",
                detail=str(exc),
                entries=len(self._entries),
            ) from exc

    def digest(self) -> str:
        """The head hash, or the genesis hash for an empty log."""
        return self.head or GENESIS_HASH


def receipt_dir(data_dir: Path) -> Path:
    """Return the directory receipts live in under a data directory."""
    return data_dir / RECEIPT_DIRNAME


def write_receipt(receipt: ProofReceipt, directory: Path) -> Path:
    """Write one receipt as JSON and append it to the directory's chained log.

    Returns:
        The path of the per-scenario JSON file, which is what the demo assets and the LinkedIn
        proof pack quote from.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{receipt.scenario}.json"
    path.write_text(
        json.dumps(receipt.to_row(), indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    ReceiptLog(directory / "receipts.jsonl").append(receipt)
    return path


def read_receipts(directory: Path) -> list[ProofReceipt]:
    """Read the per-scenario receipt files in a directory, in scenario order."""
    receipts: list[ProofReceipt] = []
    for path in sorted(directory.glob("*.json")):
        receipts.append(ProofReceipt.from_row(json.loads(path.read_text(encoding="utf-8"))))
    return receipts


def render_receipts(receipts: Sequence[ProofReceipt]) -> str:
    """Render several receipts as one text block, with a verdict line at the end."""
    if not receipts:
        return "no proof receipts found; run `make chaos S=s01` first"
    blocks = [receipt.render() for receipt in receipts]
    passed = sum(1 for receipt in receipts if receipt.ok)
    blocks.append(f"{passed}/{len(receipts)} scenarios pass all three pillars {LOCAL_LABEL}")
    return "\n\n".join(blocks)
