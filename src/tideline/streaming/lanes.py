"""The watermark and the lane split (architecture rule 1, ADR 0001).

Event time is the only truth. Two independent questions follow from that, and conflating them is
the commonest way a streaming pipeline quietly loses data:

**Can this delivery still be processed in the normal path?** That is a question about *delay*:
``received_ts - event_ts``. A delivery is admitted to the HOT lane when its delay is at most
``L - 2 * trigger``; otherwise it goes to the DEFERRED lane, which runs the same logic on a longer
trigger. The two-trigger margin exists because a record that lands at exactly ``L`` can still be
dropped between two micro-batches. That decision is made per delivery and needs no shared state.

**Has the pipeline already moved past this event time?** That is a question about the *watermark*:
``W = max(event_ts) - L``, taken over everything seen so far. A row whose event time is below the
current watermark is LATE: the windows it belongs to have already been emitted, so it cannot be
folded into them. It goes to the correction path and is applied to Gold as a new version through a
versioned MERGE. It is never dropped, and it never rewinds the watermark — a watermark that can go
backwards makes every completeness claim meaningless, because a window could be closed, reopened
and closed again with different contents.

The two axes are genuinely independent, and a row can be HOT and LATE at once: a delivery that
arrived one minute after its event time is HOT, but if the stream has meanwhile seen an event an
hour ahead of it, the watermark has passed it and it still needs the correction path. Keeping both
answers on every row is what lets the proof account for each delivery exactly once.

Batch semantics match Spark's: every row in a micro-batch is classified against the watermark as it
stood at the *start* of the batch, and the watermark advances once at the end. Classifying against
a watermark that the row itself has just advanced would make every row look on time.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from tideline.common.config import LanePolicy
from tideline.common.errors import ProofFailure
from tideline.common.timeutil import MIN_EVENT_TIME, to_epoch_ms
from tideline.ingest.dispositions import Lane
from tideline.ingest.envelope import AisPosition

#: Event-time floor used before anything has been observed. Expressed in epoch milliseconds so a
#: freshly created watermark cannot accidentally mark real data as late.
UNINITIALISED_WATERMARK_MS: Final[int] = to_epoch_ms(MIN_EVENT_TIME) - 1


class Arrival(StrEnum):
    """Where a row sits relative to the watermark.

    This is not the same as the lane. The lane says how fast the delivery reached us; the arrival
    says whether the pipeline has already moved past the moment it describes.
    """

    IN_WINDOW = "IN_WINDOW"
    LATE = "LATE"

    @property
    def needs_correction(self) -> bool:
        """True when the row must be applied to Gold as a correction rather than in-window."""
        return self is Arrival.LATE


@dataclass(frozen=True, slots=True)
class WatermarkState:
    """A watermark's whole state, for checkpointing and for restoring a chaos run."""

    max_event_ts_ms: int
    watermark_ms: int
    lateness_ms: int
    observations: int

    @property
    def is_initialised(self) -> bool:
        """True when at least one event time has been observed."""
        return self.observations > 0


class Watermark:
    """A monotone event-time watermark.

    ``W = max(event_ts) - L``. The maximum only ever rises, so the watermark only ever rises. Late
    data is observed — it is counted, and it can raise nothing — but it cannot lower either value.
    """

    __slots__ = ("_lateness_ms", "_max_event_ts_ms", "_observations", "_watermark_ms")

    def __init__(self, *, lateness_ms: int, state: WatermarkState | None = None) -> None:
        """Create a watermark with an allowed lateness, optionally restoring saved state.

        Args:
            lateness_ms: the allowed lateness ``L``.
            state: state to restore; its own lateness must match, so a checkpoint written under a
                different policy cannot be loaded silently.

        Raises:
            ValueError: if the lateness is not positive, or restored state disagrees with it.
        """
        if lateness_ms <= 0:
            raise ValueError("allowed lateness must be positive")
        self._lateness_ms = lateness_ms
        if state is None:
            self._max_event_ts_ms = UNINITIALISED_WATERMARK_MS
            self._watermark_ms = UNINITIALISED_WATERMARK_MS
            self._observations = 0
            return
        if state.lateness_ms != lateness_ms:
            raise ValueError(
                "restored watermark was written under a different allowed lateness: "
                f"{state.lateness_ms} ms vs {lateness_ms} ms"
            )
        self._max_event_ts_ms = state.max_event_ts_ms
        self._watermark_ms = state.watermark_ms
        self._observations = state.observations

    @property
    def lateness_ms(self) -> int:
        """The allowed lateness ``L``."""
        return self._lateness_ms

    @property
    def value_ms(self) -> int:
        """The current watermark in epoch milliseconds."""
        return self._watermark_ms

    @property
    def max_event_ts_ms(self) -> int:
        """The highest event time observed so far."""
        return self._max_event_ts_ms

    @property
    def observations(self) -> int:
        """How many event times have been observed."""
        return self._observations

    @property
    def is_initialised(self) -> bool:
        """True once at least one event time has been observed."""
        return self._observations > 0

    @property
    def state(self) -> WatermarkState:
        """A snapshot that :class:`Watermark` can be rebuilt from."""
        return WatermarkState(
            max_event_ts_ms=self._max_event_ts_ms,
            watermark_ms=self._watermark_ms,
            lateness_ms=self._lateness_ms,
            observations=self._observations,
        )

    def observe(self, event_ts_ms: int) -> int:
        """Fold one event time into the watermark and return the new watermark.

        An event time below the current maximum changes nothing but the observation count: this is
        the single place where "late data never rewinds the watermark" is enforced.
        """
        self._observations += 1
        if event_ts_ms > self._max_event_ts_ms:
            self._max_event_ts_ms = event_ts_ms
            self._watermark_ms = event_ts_ms - self._lateness_ms
        return self._watermark_ms

    def observe_all(self, event_times_ms: Iterable[int]) -> int:
        """Fold many event times in and return the resulting watermark."""
        for event_ts_ms in event_times_ms:
            self.observe(event_ts_ms)
        return self._watermark_ms

    def arrival_of(self, event_ts_ms: int) -> Arrival:
        """Classify an event time against the watermark *without* advancing it."""
        if self._observations == 0:
            return Arrival.IN_WINDOW
        return Arrival.LATE if event_ts_ms < self._watermark_ms else Arrival.IN_WINDOW

    def is_late(self, event_ts_ms: int) -> bool:
        """True when an event time falls below the watermark."""
        return self.arrival_of(event_ts_ms) is Arrival.LATE

    def lateness_of(self, event_ts_ms: int) -> int:
        """Return how far below the watermark an event time falls, in milliseconds (0 if not)."""
        if self.arrival_of(event_ts_ms) is Arrival.IN_WINDOW:
            return 0
        return self._watermark_ms - event_ts_ms

    def __repr__(self) -> str:
        return (
            f"Watermark(value_ms={self._watermark_ms}, max_event_ts_ms={self._max_event_ts_ms}, "
            f"lateness_ms={self._lateness_ms}, observations={self._observations})"
        )


@dataclass(frozen=True, slots=True)
class LaneAssignment:
    """Both answers for one row: which lane, and whether the watermark has passed it."""

    event_id: str
    mmsi: int
    event_ts_ms: int
    received_ts_ms: int
    lane: Lane
    arrival: Arrival
    delay_ms: int
    watermark_ms: int
    lateness_ms: int

    @property
    def needs_correction(self) -> bool:
        """True when this row must be applied to Gold as a versioned correction."""
        return self.arrival.needs_correction

    @property
    def lateness_beyond_watermark_ms(self) -> int:
        """How far below the watermark this row fell; zero when it is in window."""
        return max(0, self.watermark_ms - self.event_ts_ms) if self.needs_correction else 0

    def to_row(self) -> dict[str, object]:
        """Return the audit row form."""
        return {
            "event_id": self.event_id,
            "mmsi": self.mmsi,
            "event_ts_ms": self.event_ts_ms,
            "received_ts_ms": self.received_ts_ms,
            "lane": str(self.lane),
            "arrival": str(self.arrival),
            "delay_ms": self.delay_ms,
            "watermark_ms": self.watermark_ms,
            "lateness_ms": self.lateness_ms,
            "lateness_beyond_watermark_ms": self.lateness_beyond_watermark_ms,
        }


@dataclass(frozen=True, slots=True)
class LaneSplit:
    """The result of splitting one micro-batch into its three disjoint destinations.

    ``hot``, ``deferred`` and ``late`` partition the input exactly: a row with a LATE arrival goes
    to ``late`` whatever its lane, because the correction path is where it is actually applied.
    Keeping the buckets disjoint and exhaustive is what makes :meth:`assert_conserved` a real
    check rather than a comment.
    """

    hot: tuple[tuple[AisPosition, LaneAssignment], ...]
    deferred: tuple[tuple[AisPosition, LaneAssignment], ...]
    late: tuple[tuple[AisPosition, LaneAssignment], ...]
    offered: int
    watermark_before_ms: int
    watermark_after_ms: int

    @property
    def assignments(self) -> tuple[LaneAssignment, ...]:
        """Every assignment made, in input order within each bucket."""
        return tuple(
            assignment
            for bucket in (self.hot, self.deferred, self.late)
            for _, assignment in bucket
        )

    @property
    def routed(self) -> int:
        """How many rows reached a destination."""
        return len(self.hot) + len(self.deferred) + len(self.late)

    @property
    def unaccounted(self) -> int:
        """Rows offered but not routed. Must always be zero."""
        return self.offered - self.routed

    @property
    def watermark_advanced_ms(self) -> int:
        """How far the watermark moved during this batch."""
        return self.watermark_after_ms - self.watermark_before_ms

    def assert_conserved(self) -> None:
        """Check every offered row reached exactly one destination (pillar 1, batch scope).

        Raises:
            ProofFailure: if any row was lost, or if the watermark moved backwards.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "lane split did not account for every row",
                offered=self.offered,
                routed=self.routed,
                unaccounted=self.unaccounted,
            )
        if self.watermark_after_ms < self.watermark_before_ms:
            raise ProofFailure(
                "watermark moved backwards during a batch",
                before_ms=self.watermark_before_ms,
                after_ms=self.watermark_after_ms,
            )


class LaneSplitter:
    """Assigns lanes and arrivals, and advances the watermark once per batch.

    Stateful (it owns the watermark) but deterministic: the same batches in the same order always
    produce the same assignments. It reads no clock — lateness is measured between the event time
    and the received time that the delivery itself carries, so a slow test machine cannot change a
    lane decision.
    """

    __slots__ = ("_counts", "_policy", "_watermark")

    def __init__(
        self, *, policy: LanePolicy | None = None, watermark: Watermark | None = None
    ) -> None:
        """Create a splitter.

        Args:
            policy: lane admission policy; defaults to the configured one and is checked for
                internal consistency, so a mis-set ``.env`` fails here rather than silently
                routing everything to one lane.
            watermark: an existing watermark to continue from; a fresh one is created otherwise.

        Raises:
            ValueError: if a supplied watermark's lateness disagrees with the policy.
        """
        resolved = LanePolicy() if policy is None else policy
        resolved.validate_consistency()
        self._policy = resolved
        if watermark is None:
            self._watermark = Watermark(lateness_ms=resolved.lateness_ms)
        else:
            if watermark.lateness_ms != resolved.lateness_ms:
                raise ValueError(
                    "watermark lateness disagrees with the lane policy: "
                    f"{watermark.lateness_ms} ms vs {resolved.lateness_ms} ms"
                )
            self._watermark = watermark
        self._counts: dict[str, int] = {}

    @property
    def policy(self) -> LanePolicy:
        """The admission policy in force."""
        return self._policy

    @property
    def watermark(self) -> Watermark:
        """The watermark, exposed for metrics, checkpointing and tests."""
        return self._watermark

    @property
    def counts(self) -> dict[str, int]:
        """Running totals by ``"<lane>/<arrival>"``, for the coverage and proof panels."""
        return dict(self._counts)

    def lane_for(self, delay_ms: int) -> Lane:
        """Return the lane a delay earns.

        A negative delay means the delivery claims to have been received before it happened. It is
        admitted to the HOT lane rather than rejected here, because the boundary has already made
        that call; this function answers only the admission question.
        """
        return Lane.HOT if delay_ms <= self._policy.hot_lane_threshold_ms else Lane.DEFERRED

    def classify(self, envelope: AisPosition) -> LaneAssignment:
        """Classify one row against the watermark as it stands, without advancing it."""
        delay_ms = envelope.delay_ms
        return LaneAssignment(
            event_id=envelope.event_id,
            mmsi=envelope.mmsi,
            event_ts_ms=envelope.event_ts_ms,
            received_ts_ms=envelope.received_ts_ms,
            lane=self.lane_for(delay_ms),
            arrival=self._watermark.arrival_of(envelope.event_ts_ms),
            delay_ms=delay_ms,
            watermark_ms=self._watermark.value_ms,
            lateness_ms=self._policy.lateness_ms,
        )

    def split(self, envelopes: Sequence[AisPosition]) -> LaneSplit:
        """Split one micro-batch, then advance the watermark once.

        Every row is classified against the watermark from the end of the previous batch, which is
        what Spark does and what makes a replay of the same batches reproduce the same split.
        """
        before = self._watermark.value_ms
        hot: list[tuple[AisPosition, LaneAssignment]] = []
        deferred: list[tuple[AisPosition, LaneAssignment]] = []
        late: list[tuple[AisPosition, LaneAssignment]] = []

        for envelope in envelopes:
            assignment = self.classify(envelope)
            key = f"{assignment.lane}/{assignment.arrival}"
            self._counts[key] = self._counts.get(key, 0) + 1
            if assignment.arrival is Arrival.LATE:
                late.append((envelope, assignment))
            elif assignment.lane is Lane.HOT:
                hot.append((envelope, assignment))
            else:
                deferred.append((envelope, assignment))

        self._watermark.observe_all(envelope.event_ts_ms for envelope in envelopes)

        split = LaneSplit(
            hot=tuple(hot),
            deferred=tuple(deferred),
            late=tuple(late),
            offered=len(envelopes),
            watermark_before_ms=before,
            watermark_after_ms=self._watermark.value_ms,
        )
        split.assert_conserved()
        return split

    def split_all(self, batches: Iterable[Sequence[AisPosition]]) -> list[LaneSplit]:
        """Split many batches in order and return every result."""
        return [self.split(batch) for batch in batches]
