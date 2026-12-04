"""Publishing findings to Gold as versioned alerts (feature M3).

The detectors decide *what is true*; this module decides *what is published*, and it is where
architecture rule 5 is kept for every alert type: an alert is keyed on
``sha256(vessel|event_window|rule_version)``, merged on ``(alert_id, code, version)``, and
restated as a new version rather than overwritten.

Three decisions are worth stating, because each is a place a plausible implementation would be
wrong:

* **A re-derivation that says the same thing publishes nothing.** Detection runs over a retained
  track, so the same window is re-evaluated on every micro-batch. Versioning each pass would turn
  one silence into a hundred versions of itself and make "0 duplicate business effects" a claim
  about identities rather than about work. The substance digest decides: identical substance, no
  new version, recorded as *unchanged*.
* **A finding that stops appearing is not withdrawn.** The track window moves; a behaviour that
  has scrolled out of it has not been disproved. Withdrawal is an explicit act by a caller that
  knows a finding was wrong - :meth:`AlertPublisher.withdraw` - never an inference from absence.
* **Silence is published by the streaming lifecycle, not from here.** The processor is the only
  component that can open, confirm, retract and split a dark window as data arrives, and it
  already publishes one (``tideline.streaming.jobs``). Publishing the batch detector's view of
  the same silence as well would put two alert ids on one behaviour. ``DARK_GAP`` is therefore
  excluded by default, and the exclusion is a constructor argument so a replay-only run - a
  backfill, or the oracle's own pass - can turn it back on deliberately.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from tideline.common.errors import ProofFailure
from tideline.detect.base import DetectionCode, Finding
from tideline.detect.engine import DetectionResult
from tideline.streaming.late_correction import Correction, CorrectionReason, LateCorrector
from tideline.streaming.sinks import FIRST_VERSION, Effect, InMemoryVersionedSink

#: Codes another publisher owns. See the module docstring: the streaming lifecycle publishes
#: silence, because only it can retract and split a window as late data arrives.
DEFAULT_EXCLUDED_CODES: Final[frozenset[DetectionCode]] = frozenset({DetectionCode.DARK_GAP})

#: Factors that count how much evidence has accrued rather than stating what was found.
#:
#: A still-open finding gains a position on every ping. "Two positions" instead of "one" is not a
#: different claim about the vessel, so versioning on it would restate every open alert on every
#: report. They are moved out of ``factors`` into ``evidence_factors``, which
#: :data:`~tideline.streaming.sinks.NON_SUBSTANTIVE_KEYS` keeps out of the substance digest: the
#: investigator still sees the count, and the correction trail stays a record of changes (D-097).
#:
#: A count that *is* the finding - ``frozen_position_reports``, ``contradictory_pairs`` - stays
#: where it is. Those are the evidence and the claim at once.
PROVENANCE_FACTORS: Final[frozenset[str]] = frozenset({"positions", "samples"})


@dataclass(frozen=True, slots=True)
class AlertPublishReceipt:
    """What one publish pass did. Every offered finding falls into exactly one count."""

    offered: int
    published: tuple[str, ...] = ()
    revised: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    corrections: tuple[Correction, ...] = ()

    @property
    def accounted(self) -> int:
        """How many offered findings reached an outcome."""
        return len(self.published) + len(self.revised) + len(self.unchanged) + len(self.excluded)

    @property
    def unaccounted(self) -> int:
        """Offered findings with no outcome. Must always be zero."""
        return self.offered - self.accounted

    @property
    def changed(self) -> int:
        """How many statements actually changed Gold."""
        return len(self.published) + len(self.revised)

    def assert_conserved(self) -> None:
        """Check every offered finding reached exactly one outcome (pillar 1, alert scope).

        Raises:
            ProofFailure: if a finding was neither published, revised, left unchanged nor
                excluded.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "the alert publisher did not account for every finding",
                offered=self.offered,
                accounted=self.accounted,
                unaccounted=self.unaccounted,
            )

    def __add__(self, other: AlertPublishReceipt) -> AlertPublishReceipt:
        """Combine two receipts."""
        return AlertPublishReceipt(
            offered=self.offered + other.offered,
            published=self.published + other.published,
            revised=self.revised + other.revised,
            unchanged=self.unchanged + other.unchanged,
            excluded=self.excluded + other.excluded,
            corrections=self.corrections + other.corrections,
        )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "offered": self.offered,
            "published": len(self.published),
            "revised": len(self.revised),
            "unchanged": len(self.unchanged),
            "excluded": len(self.excluded),
            "changed": self.changed,
            "unaccounted": self.unaccounted,
        }


def alert_effect(finding: Finding) -> Effect:
    """Return the versioned effect that publishes one finding.

    The effect's identity is the finding's own alert id, so the same behaviour re-derived under
    the same rules lands on the same row, whatever path produced it.
    """
    payload = finding.to_row()
    payload.pop("alert_id", None)
    factors = payload.get("factors")
    if isinstance(factors, list):
        payload["factors"] = [
            factor
            for factor in factors
            if not (isinstance(factor, Mapping) and factor.get("name") in PROVENANCE_FACTORS)
        ]
        payload["evidence_factors"] = [
            factor
            for factor in factors
            if isinstance(factor, Mapping) and factor.get("name") in PROVENANCE_FACTORS
        ]
    return Effect(
        effect_id=finding.alert_id,
        code=str(finding.code),
        subject_key=finding.vessel_key,
        event_ts_ms=finding.window_start_ms,
        system_ts_ms=0,
        version=FIRST_VERSION,
        payload=payload,
    )


class AlertPublisher:
    """Merges findings into Gold as versioned alerts, once each.

    Holds no projection of its own: the sink is the system of record, and every decision this
    class makes is taken by comparing a candidate against the live row in it. Two publishers over
    one sink therefore behave as one, which is what lets the live lane and a backfill correct the
    same alerts.
    """

    __slots__ = ("_corrector", "_excluded")

    def __init__(
        self,
        corrector: LateCorrector,
        *,
        excluded_codes: frozenset[DetectionCode] | set[DetectionCode] = DEFAULT_EXCLUDED_CODES,
    ) -> None:
        """Create a publisher over a late corrector and its sink."""
        self._corrector = corrector
        self._excluded = frozenset(excluded_codes)

    @property
    def corrector(self) -> LateCorrector:
        """The corrector that versions and logs every statement."""
        return self._corrector

    @property
    def sink(self) -> InMemoryVersionedSink:
        """The sink holding the published alerts."""
        return self._corrector.sink

    @property
    def excluded_codes(self) -> frozenset[DetectionCode]:
        """The codes this publisher leaves to another component."""
        return self._excluded

    def publish(
        self,
        findings: DetectionResult | Sequence[Finding],
        *,
        reason: CorrectionReason = CorrectionReason.RESTATEMENT,
        detail: Mapping[str, Any] | None = None,
    ) -> AlertPublishReceipt:
        """Publish findings, skipping any whose live version already says the same thing.

        Args:
            findings: a detection result, or the findings themselves.
            reason: why this statement is being made, recorded in the correction trail.
            detail: anything else the trail should carry, such as the run that produced it.

        Returns:
            A receipt accounting for every finding offered.
        """
        items = findings.findings if isinstance(findings, DetectionResult) else tuple(findings)
        published: list[str] = []
        revised: list[str] = []
        unchanged: list[str] = []
        excluded: list[str] = []
        pending: list[Effect] = []

        for finding in items:
            if finding.code in self._excluded:
                excluded.append(finding.alert_id)
                continue
            candidate = alert_effect(finding)
            live = self.sink.current(candidate.effect_id, candidate.code)
            if live is not None and live.substance_digest == candidate.substance_digest:
                # Re-derived and identical. Saying it again would add a version that asserts
                # nothing new, and the trail would stop being a record of changes.
                unchanged.append(candidate.effect_id)
                continue
            pending.append(candidate)
            (revised if live is not None else published).append(candidate.effect_id)

        corrections: tuple[Correction, ...] = ()
        if pending:
            result = self._corrector.publish(pending, reason=reason, detail=detail)
            corrections = result.corrections

        receipt = AlertPublishReceipt(
            offered=len(items),
            published=tuple(published),
            revised=tuple(revised),
            unchanged=tuple(unchanged),
            excluded=tuple(excluded),
            corrections=corrections,
        )
        receipt.assert_conserved()
        return receipt

    def withdraw(
        self,
        finding: Finding,
        *,
        detail: Mapping[str, Any] | None = None,
    ) -> AlertPublishReceipt:
        """Withdraw a published alert that has been disproved.

        Absence from a later evaluation is never enough: the retained track moves on, and a
        behaviour that scrolled out of it has not been refuted. A caller uses this when it knows
        the finding was wrong - late data that fills the hole, a correction, an analyst's call.
        """
        live = self.sink.current(finding.alert_id, str(finding.code))
        if live is None or live.retracted:
            return AlertPublishReceipt(offered=1, unchanged=(finding.alert_id,))
        result = self._corrector.retract(finding.alert_id, str(finding.code), detail=detail)
        return AlertPublishReceipt(
            offered=1, revised=(finding.alert_id,), corrections=result.corrections
        )

    def live_alerts(self) -> tuple[Effect, ...]:
        """The alerts Gold currently asserts: published, not withdrawn, newest version."""
        return tuple(
            sorted(
                self.sink.active_effects(),
                key=lambda effect: (effect.event_ts_ms, effect.subject_key, effect.code),
            )
        )

    def alert_rows(self) -> list[dict[str, Any]]:
        """The live alerts in row form, as ``gold.vessel_alerts`` holds them."""
        return [effect.to_row() for effect in self.live_alerts()]

    def codes_published(self) -> tuple[str, ...]:
        """Every alert code currently standing in Gold, sorted."""
        return tuple(sorted({effect.code for effect in self.live_alerts()}))

    def verify(self) -> int:
        """Verify the correction log and the sink together, and return entries checked."""
        return self._corrector.verify()
