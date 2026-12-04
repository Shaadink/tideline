"""SLA timers, and the honesty of a clock that can be paused (feature M7).

A case has two deadlines and they answer different questions. **First touch** asks whether anyone
has looked: it runs from the moment the case opened and it stops the moment a human is assigned
and the case moves out of ``NEW``. **Resolution** asks whether it was decided: it runs until the
case closes.

The resolution clock pauses, and the pause is the only interesting design decision in this
module. A case blocked on a port authority's reply is not being neglected, and counting that wait
against the team produces a dashboard everyone learns to ignore. But a pausable clock is also the
obvious way to make a breach disappear, so three things hold here: only ``AWAITING_INFO`` pauses,
entering and leaving it are audited actions with an actor and a reason, and every SLA reading
carries ``paused_ms`` beside the elapsed time so a reader can always see how much of the wait was
excluded. The first-touch clock never pauses at all - nothing outside the team can stop somebody
opening a case.

The thresholds themselves are a tenant's commercial promise, not a fact about ships, so they live
in a policy object a tenant can be given rather than in constants scattered through the service.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from tideline.common.timeutil import iso
from tideline.workbench.models import Case, CaseState, Priority, WorkbenchError, hours


class SlaError(WorkbenchError):
    """An SLA policy or reading was asked for something impossible."""

    code = "sla_error"


@dataclass(frozen=True, slots=True)
class SlaTarget:
    """The two promises made about one priority."""

    first_touch_ms: int
    resolve_ms: int

    def __post_init__(self) -> None:
        """Check the targets are durations.

        Raises:
            SlaError: if either is not positive, or resolution is quicker than first touch,
                which would be a promise to decide a case before looking at it.
        """
        if self.first_touch_ms <= 0 or self.resolve_ms <= 0:
            raise SlaError("an SLA target must be a positive duration")
        if self.resolve_ms < self.first_touch_ms:
            raise SlaError(
                "a case cannot be promised a decision sooner than a first look",
                first_touch_ms=self.first_touch_ms,
                resolve_ms=self.resolve_ms,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {"first_touch_ms": self.first_touch_ms, "resolve_ms": self.resolve_ms}


#: The default promise. P1 is a sanctions-grade hit on a hull somebody is about to finance or
#: insure: one hour to look, one working day to decide. P4 exists so a low-signal case is still
#: on a clock rather than on nobody's list.
DEFAULT_TARGETS: Final[Mapping[Priority, SlaTarget]] = {
    Priority.P1: SlaTarget(first_touch_ms=hours(1), resolve_ms=hours(24)),
    Priority.P2: SlaTarget(first_touch_ms=hours(4), resolve_ms=hours(72)),
    Priority.P3: SlaTarget(first_touch_ms=hours(24), resolve_ms=hours(24 * 7)),
    Priority.P4: SlaTarget(first_touch_ms=hours(72), resolve_ms=hours(24 * 14)),
}

#: Share of a target at which a case is "at risk": still inside the promise, close enough that
#: somebody should be told while there is time to act.
AT_RISK_SHARE: Final[float] = 0.75


@dataclass(frozen=True, slots=True)
class SlaPolicy:
    """A tenant's promises, by priority."""

    targets: Mapping[Priority, SlaTarget]
    at_risk_share: float = AT_RISK_SHARE
    #: The states in which the resolution clock stops. One entry, deliberately: every addition
    #: here is a way for a breach to become invisible.
    pausing_states: frozenset[CaseState] = frozenset({CaseState.AWAITING_INFO})

    def __post_init__(self) -> None:
        """Check the policy covers every priority.

        Raises:
            SlaError: if a priority has no target, which would leave cases silently off any
                clock, or if the at-risk share is not inside the target.
        """
        missing = [item.label for item in Priority if item not in self.targets]
        if missing:
            raise SlaError("every priority needs an SLA target", missing=missing)
        if not 0.0 < self.at_risk_share < 1.0:
            raise SlaError(
                "the at-risk share must fall inside the target", at_risk_share=self.at_risk_share
            )

    def target_for(self, priority: Priority) -> SlaTarget:
        """Return the target for *priority*."""
        return self.targets[priority]

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which the API publishes so a customer can see the promise."""
        return {
            "at_risk_share": self.at_risk_share,
            "pausing_states": sorted(state.value for state in self.pausing_states),
            "targets": {
                priority.label: self.targets[priority].to_row() for priority in sorted(Priority)
            },
        }


def default_policy() -> SlaPolicy:
    """Return the default SLA policy."""
    return SlaPolicy(targets=dict(DEFAULT_TARGETS))


#: The three words a reading can carry. Kept as strings rather than an enum because they are
#: computed from numbers and only ever rendered.
STATUS_ON_TRACK: Final[str] = "on_track"
STATUS_AT_RISK: Final[str] = "at_risk"
STATUS_BREACHED: Final[str] = "breached"
STATUS_MET: Final[str] = "met"


@dataclass(frozen=True, slots=True)
class Timer:
    """One clock on one case."""

    name: str
    target_ms: int
    elapsed_ms: int
    paused_ms: int = 0
    stopped: bool = False
    at_risk_share: float = AT_RISK_SHARE

    @property
    def remaining_ms(self) -> int:
        """How long is left. Negative once the target has passed."""
        return self.target_ms - self.elapsed_ms

    @property
    def breached(self) -> bool:
        """True when the promise was not kept."""
        return self.elapsed_ms > self.target_ms

    @property
    def status(self) -> str:
        """``met``, ``breached``, ``at_risk`` or ``on_track``.

        A stopped clock reports what actually happened - ``met`` or ``breached`` - and never
        ``at_risk``, because a case that is already decided cannot be at risk of anything.
        """
        if self.stopped:
            return STATUS_BREACHED if self.breached else STATUS_MET
        if self.breached:
            return STATUS_BREACHED
        if self.elapsed_ms >= self.target_ms * self.at_risk_share:
            return STATUS_AT_RISK
        return STATUS_ON_TRACK

    @property
    def share_used(self) -> float:
        """How much of the target has gone, as a share. May exceed 1.0."""
        return self.elapsed_ms / self.target_ms if self.target_ms else 0.0

    def to_row(self) -> dict[str, Any]:
        """Return the row form the inbox sorts on."""
        return {
            "name": self.name,
            "target_ms": self.target_ms,
            "elapsed_ms": self.elapsed_ms,
            "paused_ms": self.paused_ms,
            "remaining_ms": self.remaining_ms,
            "share_used": round(self.share_used, 4),
            "status": self.status,
            "breached": self.breached,
            "stopped": self.stopped,
        }


@dataclass(frozen=True, slots=True)
class SlaReading:
    """Both clocks on one case at one moment."""

    case_id: str
    priority: Priority
    at_ms: int
    first_touch: Timer
    resolve: Timer

    @property
    def breached(self) -> bool:
        """True when either promise was broken."""
        return self.first_touch.breached or self.resolve.breached

    @property
    def status(self) -> str:
        """The worse of the two statuses, which is what a queue sorts on."""
        order = [STATUS_BREACHED, STATUS_AT_RISK, STATUS_ON_TRACK, STATUS_MET]
        return min(
            (self.first_touch.status, self.resolve.status),
            key=lambda value: order.index(value),
        )

    @property
    def sort_key(self) -> tuple[int, float, float]:
        """Sort key for an inbox: worst first.

        Priority leads, because a breached P4 must not outrank a P1 that is still inside its
        promise - the whole point of priorities is which hull gets looked at first. Within a
        priority, the clock that has used most of its target comes first.
        """
        return (int(self.priority), -self.resolve.share_used, -self.first_touch.share_used)

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "case_id": self.case_id,
            "priority": self.priority.label,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "status": self.status,
            "breached": self.breached,
            "first_touch": self.first_touch.to_row(),
            "resolve": self.resolve.to_row(),
        }


def paused_total_ms(case: Case, *, at_ms: int) -> int:
    """Return how long the resolution clock has been stopped, including any pause still running.

    Raises:
        SlaError: if asked about a moment before the case opened.
    """
    if at_ms < case.opened_at_ms:
        raise SlaError(
            "an SLA cannot be read before the case existed",
            case_id=case.case_id,
            at_ms=at_ms,
            opened_at_ms=case.opened_at_ms,
        )
    running = 0
    if case.paused_since_ms is not None:
        end = case.closed_at_ms if case.closed_at_ms is not None else at_ms
        running = max(0, end - case.paused_since_ms)
    return case.paused_ms + running


def read_sla(case: Case, *, at_ms: int, policy: SlaPolicy | None = None) -> SlaReading:
    """Return both clocks for *case* as at *at_ms*.

    Pure: it reads the case and the moment and nothing else, so the same case at the same moment
    always produces the same reading, which is what lets a breach be re-proved later.
    """
    active = default_policy() if policy is None else policy
    target = active.target_for(case.priority)
    paused = paused_total_ms(case, at_ms=at_ms)

    touched_at = case.first_touch_ms
    first_touch = Timer(
        name="first_touch",
        target_ms=target.first_touch_ms,
        elapsed_ms=max(0, (touched_at if touched_at is not None else at_ms) - case.opened_at_ms),
        stopped=touched_at is not None,
        at_risk_share=active.at_risk_share,
    )

    end = case.closed_at_ms if case.closed_at_ms is not None else at_ms
    resolve = Timer(
        name="resolve",
        target_ms=target.resolve_ms,
        elapsed_ms=max(0, (end - case.opened_at_ms) - paused),
        paused_ms=paused,
        stopped=case.closed_at_ms is not None,
        at_risk_share=active.at_risk_share,
    )
    return SlaReading(
        case_id=case.case_id,
        priority=case.priority,
        at_ms=at_ms,
        first_touch=first_touch,
        resolve=resolve,
    )


def due_at_ms(case: Case, *, policy: SlaPolicy | None = None) -> int:
    """Return when the resolution promise falls due, pauses so far included."""
    active = default_policy() if policy is None else policy
    return case.opened_at_ms + active.target_for(case.priority).resolve_ms + case.paused_ms
