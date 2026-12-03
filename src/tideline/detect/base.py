"""What a detector is, and what it produces (feature M3).

A detector is a pure function from evidence to findings. It gets the hull's retained track, the
rule set and whatever reference lookups it needs, and it returns zero or more :class:`Finding`
objects. It reads no clock, opens no connection, keeps no state between calls and never decides
what to do about what it found - that is the scoring layer's job, and then a human's.

Three properties hold for every detector, and the tests check all three for each one:

* **Deterministic.** The same evidence produces the same findings, including their ids.
* **Explained.** Every finding carries the factors that produced it, with the observed value and
  the threshold it crossed. An alert a bank cannot explain to its regulator is a liability, not a
  product.
* **Versioned.** Every finding carries the ``rule_version`` it was produced under, and its id is
  derived from that version, so re-running under new rules creates a new finding rather than
  silently restating an old one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any, Final, Protocol, runtime_checkable

from tideline.common.hashing import alert_id
from tideline.common.timeutil import iso
from tideline.detect.rules import RuleSet
from tideline.streaming.vessel_processor import TrackPoint

#: Separator between a code and its window in an alert's event-window string.
WINDOW_SEPARATOR: Final[str] = ":"


class DetectionCode(StrEnum):
    """Every behaviour TIDELINE detects.

    The string value is stable for ever: it appears in alert ids, in the API, in evidence packs
    and in regulators' own records. Renaming one is a breaking change to a published contract.
    """

    DARK_GAP = "DARK_GAP"
    SPOOF_JUMP = "SPOOF_JUMP"
    IDENTITY_CHANGE = "IDENTITY_CHANGE"
    STS_MEETING = "STS_MEETING"
    DRAUGHT_SHIFT = "DRAUGHT_SHIFT"
    PORT_CALL = "PORT_CALL"
    ZONE_ENTRY = "ZONE_ENTRY"
    LOITERING = "LOITERING"
    IDENTITY_CLONE = "IDENTITY_CLONE"
    DARK_SAR = "DARK_SAR"
    #: Not behaviour: a reported value that cannot be true. Kept separate so a data-quality
    #: problem is never counted as evasion.
    DATA_QUALITY = "DATA_QUALITY"

    @property
    def is_behaviour(self) -> bool:
        """True for codes that assert something about the vessel rather than about the data."""
        return self is not DetectionCode.DATA_QUALITY


class Severity(IntEnum):
    """How much attention a finding deserves, before any risk scoring.

    Ordered, so a caller can filter with a comparison. Severity here is a property of the
    behaviour alone: sanctions exposure, ownership and history are applied later by the scoring
    layer, which is why a detector never returns CRITICAL.
    """

    INFO = 10
    LOW = 20
    MEDIUM = 30
    HIGH = 40

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True, slots=True)
class Factor:
    """One reason a finding was raised, with the number behind it."""

    name: str
    observed: float | int | str | None
    threshold: float | int | str | None = None
    unit: str = ""
    detail: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in evidence packs and the API."""
        return {
            "name": self.name,
            "observed": self.observed,
            "threshold": self.threshold,
            "unit": self.unit,
            "detail": self.detail,
        }

    def render(self) -> str:
        """One line a human can read."""
        parts = [f"{self.name}: {self.observed}{self.unit}"]
        if self.threshold is not None:
            parts.append(f"(threshold {self.threshold}{self.unit})")
        if self.detail:
            parts.append(f"- {self.detail}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class Finding:
    """One detection, ready to be published as a versioned effect.

    The identity is the hull, the window and the rule version, exactly as architecture rule 5
    requires. Everything else - severity, factors, evidence - can be restated at a new version
    without the finding becoming a different finding.
    """

    code: DetectionCode
    vessel_key: str
    window_start_ms: int
    window_end_ms: int | None
    rule_version: str
    severity: Severity = Severity.MEDIUM
    mmsi: int | None = None
    factors: tuple[Factor, ...] = ()
    evidence_event_ids: tuple[str, ...] = ()
    counterpart_vessel_key: str | None = None
    #: What this finding is *about*, when one hull can have several of the same code in the same
    #: window: the zone it is in, or the hull it is alongside. Part of the identity, because
    #: without it two true findings would share one id and one of them would be merged away.
    scope: str = ""
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Check the window is a window.

        Raises:
            ValueError: if the window ends before it starts, or the finding explains nothing.
        """
        if self.window_end_ms is not None and self.window_end_ms < self.window_start_ms:
            raise ValueError(
                f"{self.code} window ends before it starts: "
                f"{self.window_start_ms} > {self.window_end_ms}"
            )
        if not self.factors:
            raise ValueError(f"{self.code} finding carries no factors; a finding must explain why")

    @property
    def event_window(self) -> str:
        """The window string the alert id is derived from.

        Keyed on where the window *starts*, never where it ends: the end moves as a finding is
        confirmed, revised or closed, and an identity that moved would make idempotence false by
        construction. The scope is included because one hull can be in two overlapping zones, or
        alongside two different vessels, in the same window.
        """
        parts = [str(self.code)]
        if self.scope:
            parts.append(self.scope)
        parts.append(str(self.window_start_ms))
        return WINDOW_SEPARATOR.join(parts)

    @property
    def alert_id(self) -> str:
        """The deterministic id of this finding."""
        return alert_id(
            vessel=self.vessel_key,
            event_window=self.event_window,
            rule_version=self.rule_version,
        )

    @property
    def duration_ms(self) -> int | None:
        """How long the window lasted, or None while it is still open."""
        if self.window_end_ms is None:
            return None
        return self.window_end_ms - self.window_start_ms

    @property
    def is_open_ended(self) -> bool:
        """True when the behaviour had not finished at the end of the evidence."""
        return self.window_end_ms is None

    def factor(self, name: str) -> Factor | None:
        """Return one factor by name, or None."""
        for item in self.factors:
            if item.name == name:
                return item
        return None

    def with_severity(self, severity: Severity) -> Finding:
        """Return a copy at a different severity, keeping the identity."""
        return Finding(
            code=self.code,
            vessel_key=self.vessel_key,
            window_start_ms=self.window_start_ms,
            window_end_ms=self.window_end_ms,
            rule_version=self.rule_version,
            severity=severity,
            mmsi=self.mmsi,
            factors=self.factors,
            evidence_event_ids=self.evidence_event_ids,
            counterpart_vessel_key=self.counterpart_vessel_key,
            scope=self.scope,
            context=self.context,
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form published to Gold and carried in evidence packs."""
        return {
            "alert_id": self.alert_id,
            "code": str(self.code),
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "window_start_ms": self.window_start_ms,
            "window_end_ms": self.window_end_ms,
            "window_start": iso(self.window_start_ms),
            "window_end": None if self.window_end_ms is None else iso(self.window_end_ms),
            "duration_ms": self.duration_ms,
            "severity": str(self.severity),
            "rule_version": self.rule_version,
            "factors": [factor.to_row() for factor in self.factors],
            "evidence_event_ids": list(self.evidence_event_ids),
            "counterpart_vessel_key": self.counterpart_vessel_key,
            "scope": self.scope,
            "context": dict(self.context),
        }

    def explain(self) -> str:
        """A short human-readable account of why this finding exists."""
        window = iso(self.window_start_ms)
        if self.window_end_ms is not None:
            window = f"{window} to {iso(self.window_end_ms)}"
        lines = [f"{self.code} [{self.severity}] {self.vessel_key} {window}"]
        lines.extend(f"  - {factor.render()}" for factor in self.factors)
        return "\n".join(lines)


@runtime_checkable
class Detector(Protocol):
    """What every detector implements.

    Deliberately narrow. A detector that needed more than a hull's track and the rules would be
    reaching for state it cannot be held to, and two runs over the same data could then disagree.
    """

    #: The code this detector raises.
    code: DetectionCode

    def detect(
        self, track: Sequence[TrackPoint], *, rules: RuleSet, **kwargs: Any
    ) -> tuple[Finding, ...]:
        """Return the findings supported by this track."""
        ...


def merge_findings(*groups: Sequence[Finding]) -> tuple[Finding, ...]:
    """Combine findings from several detectors, keeping one per alert id.

    When two detectors produce the same id - which happens when a run is repeated, or when a
    window is re-derived from a longer track - the one with the later end wins, because it saw
    more evidence. Severity never decreases on merge: a behaviour that was once graded high is
    not quietly downgraded by a later, shorter view of it.
    """
    best: dict[str, Finding] = {}
    for group in groups:
        for finding in group:
            existing = best.get(finding.alert_id)
            if existing is None:
                best[finding.alert_id] = finding
                continue
            winner = _later(existing, finding)
            severity = max(existing.severity, finding.severity)
            best[finding.alert_id] = (
                winner if winner.severity is severity else winner.with_severity(severity)
            )
    return tuple(sorted(best.values(), key=_order))


def _later(first: Finding, second: Finding) -> Finding:
    """Return whichever of two findings with the same id saw the most evidence.

    An open-ended window is the *least* evidence, not the most: it says the behaviour had not
    finished when the evidence ran out. A closed window therefore wins over an open one, and
    between two closed ones the later end wins. Ties go to the newcomer, so a re-derivation with
    the same span replaces rather than accumulates.
    """
    if first.window_end_ms is None:
        return second
    if second.window_end_ms is None:
        return first
    return second if second.window_end_ms >= first.window_end_ms else first


def _order(finding: Finding) -> tuple[int, str, str, str]:
    """Sort findings by time, hull, code and scope, so output order is never incidental."""
    return (finding.window_start_ms, finding.vessel_key, str(finding.code), finding.scope)
