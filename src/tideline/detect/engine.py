"""The detection engine: every detector, over one batch of evidence (feature M3).

The engine owns no rules. It holds the detectors, hands each the evidence it takes, collects what
comes back and accounts for it. Keeping it that thin is deliberate: a rule that lived here rather
than in a detector would be a rule with no test of its own, and a rule nobody can point at is a
rule nobody can defend to a regulator.

Two properties the tests pin:

* **Conservation.** Every finding a detector returns is either published or explicitly dropped
  with a reason, and the counts add up. The same discipline as the ingest boundary, for the same
  reason: a finding that vanishes between a detector and a sink is indistinguishable from a
  behaviour that never happened.
* **Determinism.** The output order is sorted, never incidental, and two runs over the same
  evidence produce identical findings including their ids.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from tideline.common.errors import ProofFailure
from tideline.detect.base import DetectionCode, Finding, Severity, merge_findings
from tideline.detect.clone import CloneDetector
from tideline.detect.dark_gap import DarkGapDetector, OutageWindow
from tideline.detect.draught import DraughtDetector
from tideline.detect.identity import IdentityDetector, IdentityObservation
from tideline.detect.loiter import LoiterDetector
from tideline.detect.port_calls import PortCallDetector
from tideline.detect.rules import RuleSet, default_rules
from tideline.detect.sar_match import SarMatcher, SarMatchResult, SarSweep
from tideline.detect.spoof import SpoofDetector
from tideline.detect.sts_h3 import StsDetector
from tideline.detect.zones import ZoneDetector
from tideline.reference.ports import PortRegistry, port_registry
from tideline.reference.zones_h3 import ZoneRegistry, zone_registry
from tideline.streaming.vessel_processor import TrackPoint


@dataclass(frozen=True, slots=True)
class VesselEvidence:
    """Everything the engine knows about one hull in one evaluation."""

    vessel_key: str
    track: tuple[TrackPoint, ...]
    mmsi: int | None = None
    ship_type: int | None = None
    identity: tuple[IdentityObservation, ...] = ()

    @property
    def is_empty(self) -> bool:
        """True when there is nothing to evaluate."""
        return not self.track and not self.identity


@dataclass(frozen=True, slots=True)
class DetectionReceipt:
    """What one evaluation produced, and what it did with it."""

    produced: int = 0
    published: int = 0
    suppressed: int = 0
    merged: int = 0
    by_code: Mapping[str, int] = field(default_factory=dict)

    @property
    def accounted(self) -> int:
        """Findings that reached a known outcome."""
        return self.published + self.suppressed + self.merged

    @property
    def unaccounted(self) -> int:
        """Findings that did not. Must always be zero."""
        return self.produced - self.accounted

    def assert_conserved(self) -> None:
        """Check every finding reached an outcome.

        Raises:
            ProofFailure: if any finding was lost between a detector and the result.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "the detection engine lost a finding",
                produced=self.produced,
                published=self.published,
                suppressed=self.suppressed,
                merged=self.merged,
            )

    def __add__(self, other: DetectionReceipt) -> DetectionReceipt:
        """Combine two receipts."""
        codes: dict[str, int] = dict(self.by_code)
        for code, count in other.by_code.items():
            codes[code] = codes.get(code, 0) + count
        return DetectionReceipt(
            produced=self.produced + other.produced,
            published=self.published + other.published,
            suppressed=self.suppressed + other.suppressed,
            merged=self.merged + other.merged,
            by_code=codes,
        )


@dataclass(frozen=True, slots=True)
class DetectionResult:
    """The findings of one evaluation, with the receipt that accounts for them."""

    findings: tuple[Finding, ...]
    receipt: DetectionReceipt
    #: One per radar scene evaluated, each accounting for every detection in it. Empty when the
    #: evaluation had no SAR evidence, which is the usual case: Sentinel-1 revisits a given patch
    #: of sea every few days, and the AIS lane runs every thirty seconds.
    sar: tuple[SarMatchResult, ...] = ()

    def of_code(self, code: DetectionCode) -> tuple[Finding, ...]:
        """Return the findings of one code."""
        return tuple(finding for finding in self.findings if finding.code is code)

    def for_vessel(self, vessel_key: str) -> tuple[Finding, ...]:
        """Return the findings filed against one hull."""
        return tuple(finding for finding in self.findings if finding.vessel_key == vessel_key)

    def to_rows(self) -> list[dict[str, Any]]:
        """Return the row form published to Gold."""
        return [finding.to_row() for finding in self.findings]


#: Every code the engine knows how to raise, in the order the control tower lists them.
ALL_CODES: Final[tuple[DetectionCode, ...]] = (
    DetectionCode.DARK_GAP,
    DetectionCode.SPOOF_JUMP,
    DetectionCode.IDENTITY_CHANGE,
    DetectionCode.STS_MEETING,
    DetectionCode.DRAUGHT_SHIFT,
    DetectionCode.PORT_CALL,
    DetectionCode.ZONE_ENTRY,
    DetectionCode.LOITERING,
    DetectionCode.IDENTITY_CLONE,
    DetectionCode.DARK_SAR,
    DetectionCode.DATA_QUALITY,
)


class DetectionEngine:
    """Runs every detector over a batch of evidence."""

    def __init__(
        self,
        *,
        rules: RuleSet | None = None,
        zones: ZoneRegistry | None = None,
        ports: PortRegistry | None = None,
        min_severity: Severity = Severity.INFO,
        skip_codes: frozenset[DetectionCode] | set[DetectionCode] = frozenset(),
    ) -> None:
        """Create the engine with a rule set and the reference registries.

        Args:
            rules: the rule set every finding is stamped with.
            zones: zone registry; the bundled one by default.
            ports: port registry; the bundled one by default.
            min_severity: findings below this severity are counted as suppressed, not published.
            skip_codes: codes this engine must not raise, because another component owns them.
                The live lane skips ``DARK_GAP``: the streaming silence lifecycle owns it, since
                only that can retract and split a window as late data lands. Skipping is not the
                same as filtering afterwards - a finding that is produced and then dropped is a
                finding nothing accounts for, and the receipt would say it was published.
        """
        self._rules = default_rules() if rules is None else rules
        resolved_zones = zone_registry() if zones is None else zones
        resolved_ports = port_registry() if ports is None else ports
        self._min_severity = min_severity
        self._skip = frozenset(skip_codes)
        self._dark_gap = DarkGapDetector(rules=self._rules, zones=resolved_zones)
        self._spoof = SpoofDetector(rules=self._rules)
        self._loiter = LoiterDetector(rules=self._rules)
        self._draught = DraughtDetector(rules=self._rules, ports=resolved_ports)
        self._port_calls = PortCallDetector(rules=self._rules, ports=resolved_ports)
        self._zones = ZoneDetector(rules=self._rules, zones=resolved_zones)
        self._identity = IdentityDetector(rules=self._rules, ports=resolved_ports)
        self._clone = CloneDetector(rules=self._rules)
        self._sts = StsDetector(rules=self._rules, zones=resolved_zones)
        self._sar = SarMatcher(rules=self._rules)

    @property
    def rules(self) -> RuleSet:
        """The rule set every finding is stamped with."""
        return self._rules

    @property
    def skipped_codes(self) -> frozenset[DetectionCode]:
        """Codes this engine will not raise, because something else owns them."""
        return self._skip

    @property
    def codes(self) -> tuple[DetectionCode, ...]:
        """Every code this engine can raise, with the skipped ones removed."""
        return tuple(code for code in ALL_CODES if code not in self._skip)

    def evaluate(
        self,
        evidence: Sequence[VesselEvidence],
        *,
        outages: Sequence[OutageWindow] = (),
        until_ms: int | None = None,
        sweeps: Sequence[SarSweep] = (),
    ) -> DetectionResult:
        """Run every detector over every hull, and the cross-hull detectors over all of them.

        Args:
            evidence: one entry per hull.
            outages: provider outages, so their silence is not blamed on a vessel.
            until_ms: evaluate trailing silence as if the clock had reached here.
            sweeps: radar scenes and the contacts in them, for the dark-SAR match. A sweep is
                evaluated against the same evidence the other detectors see, so a contact is
                matched against the AIS picture as it was known at that moment and not against
                a later, fuller one.

        Returns:
            The findings, sorted, with a receipt that accounts for every one produced.
        """
        produced: list[Finding] = []
        for hull in evidence:
            produced.extend(self._for_hull(hull, outages=outages, until_ms=until_ms))

        tracks = {hull.vessel_key: hull.track for hull in evidence if hull.track}
        mmsis = {hull.vessel_key: hull.mmsi for hull in evidence if hull.mmsi is not None}
        if len(tracks) > 1 and DetectionCode.STS_MEETING not in self._skip:
            produced.extend(self._sts.detect(tracks, rules=self._rules, mmsis=mmsis))

        sar_results: list[SarMatchResult] = []
        if sweeps and DetectionCode.DARK_SAR not in self._skip:
            for sweep in sweeps:
                result = self._sar.match(
                    sweep.scene,
                    sweep.detections,
                    tracks,
                    rules=self._rules,
                    mmsis=mmsis,
                    outages=outages,
                )
                sar_results.append(result)
                produced.extend(result.findings)

        kept = [finding for finding in produced if finding.severity >= self._min_severity]
        suppressed = len(produced) - len(kept)
        findings = merge_findings(kept)
        merged = len(kept) - len(findings)

        by_code: dict[str, int] = {}
        for finding in findings:
            by_code[str(finding.code)] = by_code.get(str(finding.code), 0) + 1

        receipt = DetectionReceipt(
            produced=len(produced),
            published=len(findings),
            suppressed=suppressed,
            merged=merged,
            by_code=by_code,
        )
        receipt.assert_conserved()
        return DetectionResult(findings=findings, receipt=receipt, sar=tuple(sar_results))

    def _for_hull(
        self,
        hull: VesselEvidence,
        *,
        outages: Sequence[OutageWindow],
        until_ms: int | None,
    ) -> list[Finding]:
        """Run every single-hull detector over one hull's evidence."""
        if hull.is_empty:
            return []
        common: dict[str, Any] = {
            "rules": self._rules,
            "vessel_key": hull.vessel_key,
            "mmsi": hull.mmsi,
        }
        findings: list[Finding] = []
        if DetectionCode.DARK_GAP not in self._skip:
            findings.extend(
                self._dark_gap.detect(hull.track, outages=outages, until_ms=until_ms, **common)
            )
        if DetectionCode.SPOOF_JUMP not in self._skip:
            findings.extend(self._spoof.detect(hull.track, ship_type=hull.ship_type, **common))
        if DetectionCode.LOITERING not in self._skip:
            findings.extend(self._loiter.detect(hull.track, **common))
        if DetectionCode.DRAUGHT_SHIFT not in self._skip:
            findings.extend(self._draught.detect(hull.track, **common))
        if DetectionCode.PORT_CALL not in self._skip:
            findings.extend(self._port_calls.detect(hull.track, **common))
        if DetectionCode.ZONE_ENTRY not in self._skip:
            findings.extend(self._zones.detect(hull.track, **common))
        if DetectionCode.IDENTITY_CLONE not in self._skip:
            findings.extend(self._clone.detect(hull.track, **common))
        if hull.identity and DetectionCode.IDENTITY_CHANGE not in self._skip:
            findings.extend(
                self._identity.detect(hull.identity, rules=self._rules, vessel_key=hull.vessel_key)
            )
        return findings
