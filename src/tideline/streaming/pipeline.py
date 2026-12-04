"""The whole pipeline in one object, for a live feed and for a replay (features D2, I1-I10, M3).

The chaos runner already composes the stages for a generated scenario, because a proof run needs
to keep every intermediate decision. A live feed needs the same stages composed differently:
deliveries arrive for as long as the process runs, the watermark follows the data rather than a
scenario, and nothing may be kept without a bound. This module is that second composition, and it
is the only place the live path exists - so what ``make ingest-live`` does and what a test asserts
are the same code.

What one micro-batch does, in order:

1. **Boundary.** Every delivery gets exactly one disposition (architecture rule 3). The
   :class:`~tideline.ingest.dispositions.DispositionCounter` on the boundary is the running
   conservation proof: deliveries in, dispositions out, no row anywhere else.
2. **Topics.** Each outcome is published to its Kafka topic, the quarantine topic included, so a
   rejected delivery is as visible downstream as an accepted one.
3. **Lanes.** Facts are split HOT / DEFERRED / LATE against the watermark.
4. **Bronze.** Append-only, one receipt per write, a content digest per batch.
5. **Silver.** Normalised and enriched: H3 cells, zone and port context, derived kinematics.
6. **Per-vessel state.** The processor folds each row into its hull's memory and fires the
   event-time timers that open, confirm, retract and close a silence.
7. **Dark windows.** Those silence events go to :class:`~tideline.streaming.jobs.GoldPublisher`,
   which owns the ``DARK_GAP`` code because only it can split or withdraw a window when late data
   lands inside one.
8. **Detection.** The full engine runs over the hulls this batch touched, with the watermark as
   ``until_ms`` so trailing silence is judged against event time and not against the clock.
9. **Alerts.** Every other code is merged into ``gold.vessel_alerts`` by
   ``(alert_id, code, version)``. Republishing a finding that says the same thing writes nothing
   (D-053).

Both publishers share one corrector and one sink (D-096), so ``gold.vessel_alerts`` holds every
alert type under one correction log and the two cannot disagree about what Gold currently says.

Three properties this composition is built to keep, and they are why it is a class and not a
script:

* **Nothing unbounded.** Tracks and identity histories are trimmed to the detector window, the
  hull count is capped and evicted least-recently-seen first, the dedup ring expires, and the sink
  holds one row per alert version. A live process that grows without limit is a process that dies
  at three in the morning on the day of the demo.
* **Every batch accounted for.** :class:`PipelineReceipt` adds up: deliveries offered equals
  dispositions recorded, and findings offered equals published plus revised plus unchanged plus
  excluded. The three-pillar proof runs against chaos scenarios, but the same arithmetic is checked
  on every live batch, because a leak that only shows on real data is the one that matters.
* **Event time, not arrival time.** The watermark comes from the data, so a feed that pauses does
  not fabricate silence and a backfill does not rewind it.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from tideline.common.config import LanePolicy, Settings, get_settings
from tideline.common.errors import ConfigError, ProofFailure
from tideline.common.hashing import multiset_digest
from tideline.common.timeutil import Clock, SystemClock
from tideline.detect.base import Finding
from tideline.detect.dark_gap import OutageWindow
from tideline.detect.engine import DetectionEngine, DetectionReceipt, VesselEvidence
from tideline.detect.identity import IdentityObservation
from tideline.detect.publish import DEFAULT_EXCLUDED_CODES, AlertPublisher, AlertPublishReceipt
from tideline.detect.sar_match import SarSweep
from tideline.ingest.dispositions import DispositionRecord
from tideline.ingest.envelope import RawDelivery
from tideline.ingest.producer import AisPublisher, InMemorySink, MessageSink
from tideline.ingest.validate import FieldExtractor, IngestBoundary
from tideline.streaming.bronze import BronzeReceipt, LocalBronzeWriter, bronze_row
from tideline.streaming.jobs import GoldPublisher, PublishReceipt
from tideline.streaming.lanes import Arrival, LaneAssignment, LaneSplit, LaneSplitter
from tideline.streaming.late_correction import CorrectionLog, LateCorrector
from tideline.streaming.silver import SilverNormaliser, SilverRow
from tideline.streaming.sinks import InMemoryVersionedSink
from tideline.streaming.vessel_processor import TrackPoint, VesselEvent, VesselProcessor

#: How many positions per hull the detectors are given. The dark-gap and loiter rules look back six
#: hours; at one position a minute that is 360 points, so 400 is a working window with room for a
#: busy hull, and it is the bound that keeps a long live run affordable.
TRACK_WINDOW: Final[int] = 400

#: How many hulls the pipeline keeps detector state for. A Baltic snapshot carries around a
#: thousand, so this holds many hours of them; the least recently seen hull is dropped first.
MAX_HULLS: Final[int] = 20_000


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    """What one micro-batch did at every stage."""

    index: int
    offered: int
    records: tuple[DispositionRecord, ...]
    split: LaneSplit
    bronze: BronzeReceipt | None
    silver: tuple[SilverRow, ...]
    events: tuple[VesselEvent, ...]
    late_events: tuple[VesselEvent, ...]
    windows: PublishReceipt
    detection: DetectionReceipt
    findings: tuple[Finding, ...]
    alerts: AlertPublishReceipt
    watermark_ms: int

    @property
    def accepted(self) -> int:
        """How many deliveries became facts."""
        return sum(1 for record in self.records if record.disposition.produces_fact)

    def assert_conserved(self) -> None:
        """Check this batch lost nothing.

        Raises:
            ProofFailure: when deliveries, lane assignments, findings or alerts do not add up.
        """
        if len(self.records) != self.offered:
            raise ProofFailure(
                "a batch produced a different number of dispositions than deliveries",
                batch=self.index,
                offered=self.offered,
                records=len(self.records),
            )
        self.split.assert_conserved()
        self.detection.assert_conserved()
        self.alerts.assert_conserved()

    def to_row(self) -> dict[str, Any]:
        """Return the row form the ops log prints per batch."""
        return {
            "batch": self.index,
            "offered": self.offered,
            "accepted": self.accepted,
            "bronze_rows": 0 if self.bronze is None else self.bronze.row_count,
            "silver_rows": len(self.silver),
            "events": len(self.events) + len(self.late_events),
            "findings": len(self.findings),
            "published": len(self.alerts.published),
            "revised": len(self.alerts.revised),
            "unchanged": len(self.alerts.unchanged),
            "watermark_ms": self.watermark_ms,
        }


@dataclass(frozen=True, slots=True)
class PipelineReceipt:
    """The running total over every batch, which is what a live run reports."""

    batches: int = 0
    offered: int = 0
    accepted: int = 0
    bronze_rows: int = 0
    silver_rows: int = 0
    events: int = 0
    late_events: int = 0
    findings: int = 0
    published: int = 0
    revised: int = 0
    unchanged: int = 0
    excluded: int = 0
    dispositions: Mapping[str, int] = field(default_factory=dict)
    codes: Mapping[str, int] = field(default_factory=dict)
    watermark_ms: int = 0

    def __add__(self, other: BatchOutcome) -> PipelineReceipt:
        """Fold one batch into the total."""
        dispositions = dict(self.dispositions)
        for record in other.records:
            key = str(record.disposition)
            dispositions[key] = dispositions.get(key, 0) + 1
        codes = dict(self.codes)
        for finding in other.findings:
            code = str(finding.code)
            codes[code] = codes.get(code, 0) + 1
        return PipelineReceipt(
            batches=self.batches + 1,
            offered=self.offered + other.offered,
            accepted=self.accepted + other.accepted,
            bronze_rows=self.bronze_rows + (0 if other.bronze is None else other.bronze.row_count),
            silver_rows=self.silver_rows + len(other.silver),
            events=self.events + len(other.events),
            late_events=self.late_events + len(other.late_events),
            findings=self.findings + len(other.findings),
            published=self.published + len(other.alerts.published),
            revised=self.revised + len(other.alerts.revised),
            unchanged=self.unchanged + len(other.alerts.unchanged),
            excluded=self.excluded + len(other.alerts.excluded),
            dispositions=dispositions,
            codes=codes,
            watermark_ms=max(self.watermark_ms, other.watermark_ms),
        )

    @property
    def unaccounted(self) -> int:
        """Findings that reached no outcome. Must always be zero."""
        return self.findings - (self.published + self.revised + self.unchanged + self.excluded)

    def assert_conserved(self) -> None:
        """Check the run as a whole balances.

        Raises:
            ProofFailure: if any delivery or finding went missing across the run.
        """
        total = sum(self.dispositions.values())
        if total != self.offered:
            raise ProofFailure(
                "a live run lost a delivery between the boundary and its receipt",
                offered=self.offered,
                dispositioned=total,
            )
        if self.unaccounted != 0:
            raise ProofFailure(
                "a live run lost a finding between detection and Gold",
                findings=self.findings,
                unaccounted=self.unaccounted,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the row form written to the run receipt."""
        return {
            "batches": self.batches,
            "offered": self.offered,
            "accepted": self.accepted,
            "bronze_rows": self.bronze_rows,
            "silver_rows": self.silver_rows,
            "vessel_events": self.events,
            "late_vessel_events": self.late_events,
            "findings": self.findings,
            "alerts_published": self.published,
            "alerts_revised": self.revised,
            "alerts_unchanged": self.unchanged,
            "alerts_excluded": self.excluded,
            "unaccounted": self.unaccounted,
            "dispositions": dict(sorted(self.dispositions.items())),
            "findings_by_code": dict(sorted(self.codes.items())),
            "watermark_ms": self.watermark_ms,
        }

    def describe(self) -> str:
        """One line for the console."""
        return (
            f"batches={self.batches} offered={self.offered} accepted={self.accepted} "
            f"bronze={self.bronze_rows} silver={self.silver_rows} findings={self.findings} "
            f"published={self.published} revised={self.revised} unchanged={self.unchanged}"
        )


class VesselWindows:
    """Bounded per-hull track and identity history, for the detectors.

    The processor keeps its own memory for timers; this keeps what the *engine* needs, which is a
    window of positions and the identity each position reported. Both are trimmed, because a live
    process that remembers everything has a known death.
    """

    __slots__ = ("_identity", "_max_hulls", "_order", "_tracks", "_window")

    def __init__(self, *, window: int = TRACK_WINDOW, max_hulls: int = MAX_HULLS) -> None:
        """Create empty windows.

        Raises:
            ValueError: if either bound is not positive.
        """
        if window <= 0:
            raise ValueError("track window must be positive")
        if max_hulls <= 0:
            raise ValueError("hull capacity must be positive")
        self._tracks: dict[str, list[TrackPoint]] = {}
        self._identity: dict[str, list[IdentityObservation]] = {}
        self._order: list[str] = []
        self._window = window
        self._max_hulls = max_hulls

    def __len__(self) -> int:
        """How many hulls are held."""
        return len(self._tracks)

    def add(self, row: SilverRow) -> None:
        """Add one Silver row to its hull's window."""
        key = row.vessel_key
        if key not in self._tracks:
            self._tracks[key] = []
            self._identity[key] = []
            self._order.append(key)
            self._evict()
        else:
            self._touch(key)

        point = TrackPoint.from_row(row)
        if point is not None:
            track = self._tracks[key]
            track.append(point)
            # Event time, not arrival order: a late row belongs where it happened, or the
            # detectors would read a backfill as a jump across the sea.
            track.sort(key=lambda item: (item.event_ts_ms, item.event_id))
            if len(track) > self._window:
                del track[: len(track) - self._window]

        history = self._identity[key]
        history.append(
            IdentityObservation(
                event_id=row.event_id,
                event_ts_ms=row.event_ts_ms,
                imo=row.imo,
                mmsi=row.mmsi,
                vessel_name=row.vessel_name,
                call_sign=row.call_sign,
                flag=row.flag,
                ship_type=row.ship_type,
                lat=row.lat,
                lon=row.lon,
            )
        )
        history.sort(key=lambda item: (item.event_ts_ms, item.event_id))
        if len(history) > self._window:
            del history[: len(history) - self._window]

    def evidence_for(self, keys: Sequence[str]) -> tuple[VesselEvidence, ...]:
        """Return the evidence for these hulls, in key order."""
        out: list[VesselEvidence] = []
        for key in sorted(set(keys)):
            track = self._tracks.get(key)
            if track is None:
                continue
            identity = tuple(self._identity.get(key, ()))
            mmsi = identity[-1].mmsi if identity else None
            ship_type = next(
                (item.ship_type for item in reversed(identity) if item.ship_type is not None),
                None,
            )
            out.append(
                VesselEvidence(
                    vessel_key=key,
                    track=tuple(track),
                    mmsi=mmsi,
                    ship_type=ship_type,
                    identity=identity,
                )
            )
        return tuple(out)

    def hulls(self) -> tuple[str, ...]:
        """Every hull held, in key order."""
        return tuple(sorted(self._tracks))

    def _touch(self, key: str) -> None:
        """Mark a hull as the most recently seen."""
        # The order list and the two maps are written together, so a missing key cannot happen;
        # suppressing it keeps eviction correct rather than raising on a bookkeeping slip.
        with contextlib.suppress(ValueError):
            self._order.remove(key)
        self._order.append(key)

    def _evict(self) -> None:
        """Drop the least recently seen hulls until the bound is respected."""
        while len(self._order) > self._max_hulls:
            oldest = self._order.pop(0)
            self._tracks.pop(oldest, None)
            self._identity.pop(oldest, None)


class LivePipeline:
    """Deliveries in, alerts out, with a receipt for every batch.

    One instance per ingest worker. Stateful and deterministic: the same deliveries in the same
    order produce the same dispositions, the same Bronze digests and the same alerts, which is what
    makes a live run reproducible from the Bronze dataset it wrote.
    """

    __slots__ = (
        "_alerts",
        "_boundary",
        "_clock",
        "_corrector",
        "_engine",
        "_gold",
        "_messages",
        "_normaliser",
        "_outcomes",
        "_policy",
        "_processor",
        "_producer",
        "_receipt",
        "_root",
        "_splitter",
        "_windows",
        "_writer",
    )

    def __init__(
        self,
        *,
        root: Path,
        extractors: Mapping[str, FieldExtractor],
        lanes: LanePolicy | None = None,
        clock: Clock | None = None,
        settings: Settings | None = None,
        sink: MessageSink | None = None,
        engine: DetectionEngine | None = None,
        window: int = TRACK_WINDOW,
        keep_outcomes: bool = False,
    ) -> None:
        """Compose the pipeline.

        Args:
            root: directory for Bronze, the correction log and the run receipt.
            extractors: field extractor per source id, as the boundary needs them.
            lanes: lane policy; the configured one by default.
            clock: source of system time, injected so a replay reproduces system times exactly.
            settings: configuration; the process settings by default.
            sink: message sink for the Kafka topics. An in-memory sink by default, so the pipeline
                runs with no broker at all - which is how the tests and the oracle use it.
            engine: detection engine; a default one over the bundled rules and registries.
            window: positions kept per hull for the detectors.
            keep_outcomes: keep every batch outcome in memory. Off by default, because a live run
                would otherwise accumulate one object per batch for ever; a test or a proof run
                turns it on.
        """
        resolved_settings = get_settings() if settings is None else settings
        policy = resolved_settings.lanes if lanes is None else lanes
        policy.validate_consistency()

        self._root = root
        self._clock: Clock = SystemClock() if clock is None else clock
        self._policy = policy
        self._boundary = IngestBoundary(extractors=dict(extractors), lanes=policy)
        self._splitter = LaneSplitter(policy=policy)
        self._writer = LocalBronzeWriter(root / "bronze", clock=self._clock)
        self._normaliser = SilverNormaliser()
        self._processor = VesselProcessor(policy=policy)
        # The engine is told not to raise what the silence lifecycle owns, rather than raising it
        # and having the publisher drop it. A finding produced and then discarded is a finding
        # nothing accounts for, and the receipt would report it as handled.
        self._engine = (
            DetectionEngine(skip_codes=DEFAULT_EXCLUDED_CODES) if engine is None else engine
        )
        overlap = sorted(str(code) for code in self._engine.codes if code in DEFAULT_EXCLUDED_CODES)
        if overlap:
            raise ConfigError(
                "the engine raises codes the alert publisher does not own; they would reach "
                "neither Gold table",
                codes=overlap,
            )
        # One corrector, one sink, one correction log, two publishers over them (D-096): the
        # silence lifecycle and every other code land in the same `gold.vessel_alerts`.
        self._corrector = LateCorrector(
            InMemoryVersionedSink(),
            log=CorrectionLog(root / "corrections.jsonl"),
            clock=self._clock,
        )
        self._gold = GoldPublisher(self._corrector)
        self._alerts = AlertPublisher(self._corrector)
        self._messages: MessageSink = InMemorySink() if sink is None else sink
        self._producer = AisPublisher(self._messages, settings=resolved_settings)
        self._windows = VesselWindows(window=window)
        self._receipt = PipelineReceipt()
        self._outcomes: list[BatchOutcome] | None = [] if keep_outcomes else None

    # --- state a caller can read -------------------------------------------------------------

    @property
    def receipt(self) -> PipelineReceipt:
        """The running total."""
        return self._receipt

    @property
    def outcomes(self) -> tuple[BatchOutcome, ...]:
        """Every batch kept, when the pipeline was asked to keep them."""
        return () if self._outcomes is None else tuple(self._outcomes)

    @property
    def bronze(self) -> LocalBronzeWriter:
        """The Bronze writer, for verification and for replay."""
        return self._writer

    @property
    def alerts(self) -> AlertPublisher:
        """The publisher holding every code but the silence lifecycle."""
        return self._alerts

    @property
    def gold(self) -> GoldPublisher:
        """The publisher that owns the dark-window lifecycle."""
        return self._gold

    @property
    def messages(self) -> MessageSink:
        """The message sink the topics were written to."""
        return self._messages

    @property
    def watermark_ms(self) -> int:
        """The current event-time watermark."""
        return self._processor.watermark_ms

    @property
    def hulls(self) -> int:
        """How many hulls the pipeline holds detector state for."""
        return len(self._windows)

    def alert_rows(self) -> list[dict[str, Any]]:
        """Every live alert, as ``gold.vessel_alerts`` holds it."""
        return self._alerts.alert_rows()

    def codes_published(self) -> tuple[str, ...]:
        """Which alert codes currently stand in Gold, sorted."""
        return self._alerts.codes_published()

    def fingerprints(self) -> dict[str, str]:
        """Stable digests per stage, so two runs over the same deliveries can be compared."""
        counts = self._boundary.counter.counts
        return {
            "bronze": self._writer.fingerprint(),
            "gold": self._corrector.sink.effects_digest(),
            "dispositions": multiset_digest(
                f"{disposition}={count}" for disposition, count in sorted(counts.items())
            ),
        }

    # --- the work ----------------------------------------------------------------------------

    def offer(
        self,
        deliveries: Sequence[RawDelivery],
        *,
        outages: Sequence[OutageWindow] = (),
        sweeps: Sequence[SarSweep] = (),
    ) -> BatchOutcome:
        """Run one micro-batch of deliveries through every stage.

        Args:
            deliveries: what the adapter produced for this batch.
            outages: periods in which the feed itself was down, so its silence is not blamed on
                the vessels it covers. A live caller passes what its own poller observed.
            sweeps: radar scenes whose contacts are to be matched against the AIS picture
                (feature M3-SAR). A sweep widens the evidence to every hull the pipeline holds,
                not just the hulls this batch touched: a contact must be checked against
                everything that was reporting nearby, and a hull that reported ten minutes ago
                and not since is exactly the hull a dark contact might be.

        Returns:
            The batch's outcome, already proved conserved.

        Raises:
            ProofFailure: if any stage lost or duplicated a row.
        """
        index = self._receipt.batches
        ingested = self._boundary.offer_all(deliveries)
        records = tuple(item.record for item in ingested)
        for item in ingested:
            self._producer.publish(item)

        envelopes = [
            item.envelope
            for item in ingested
            if item.disposition.produces_fact and item.envelope is not None
        ]
        split = self._splitter.split(envelopes)
        split.assert_conserved()
        assignments = assignments_by_row(split)

        rows = [
            bronze_row(envelope, assignment=assignments[id(envelope)]) for envelope in envelopes
        ]
        bronze = self._writer.write(rows) if rows else None

        silver: list[SilverRow] = []
        in_window: list[VesselEvent] = []
        late_events: list[VesselEvent] = []
        late: list[SilverRow] = []
        touched: list[str] = []

        for envelope in envelopes:
            row = self._normaliser.normalise(envelope)
            silver.append(row)
            self._windows.add(row)
            touched.append(row.vessel_key)
            output = self._processor.handle(row)
            if assignments[id(envelope)].arrival is Arrival.LATE:
                late.append(row)
                late_events.extend(output.events)
            else:
                in_window.extend(output.events)

        watermark = max(split.watermark_after_ms, self._processor.watermark_ms)
        in_window.extend(self._processor.advance_watermark(watermark).events)

        windows = self._gold.apply_events(tuple(in_window), late=False)
        windows = windows + self._gold.apply_events(tuple(late_events), late=True)
        # Late rows are applied last, so a correction acts on the window set as it stands after
        # this batch's own findings have been published.
        windows = windows + self._gold.correct_for_late_rows(late)

        # The engine is given only the hulls this batch touched. Nothing else has changed, so
        # re-evaluating them would spend time to re-derive findings that already stand - and the
        # trailing-silence check is exactly what `until_ms` is for.
        evidence = self._windows.evidence_for(self._windows.hulls() if sweeps else touched)
        result = self._engine.evaluate(
            evidence, outages=outages, until_ms=watermark or None, sweeps=sweeps
        )
        alerts = self._alerts.publish(result)

        outcome = BatchOutcome(
            index=index,
            offered=len(deliveries),
            records=records,
            split=split,
            bronze=bronze,
            silver=tuple(silver),
            events=tuple(in_window),
            late_events=tuple(late_events),
            windows=windows,
            detection=result.receipt,
            findings=result.findings,
            alerts=alerts,
            watermark_ms=self._processor.watermark_ms,
        )
        outcome.assert_conserved()
        self._receipt = self._receipt + outcome
        if self._outcomes is not None:
            self._outcomes.append(outcome)
        return outcome

    def finish(self) -> PipelineReceipt:
        """Verify what was written and return the run's receipt.

        Raises:
            ProofFailure: if Bronze does not match its own receipts, or a delivery or finding is
                unaccounted for.
            LedgerError: if the correction log's hash chain is broken.
        """
        self._writer.verify().raise_for_mismatch()
        self._corrector.verify()
        self._boundary.counter.assert_conserved(context="live")
        self._receipt.assert_conserved()
        return self._receipt

    def write_receipt(self, *, name: str = "pipeline_receipt.json") -> Path:
        """Write the run receipt next to Bronze and return its path."""
        path = self._root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            **self._receipt.to_row(),
            "hulls": self.hulls,
            "codes_in_gold": list(self.codes_published()),
            "dark_windows": len(self._gold.live_windows()),
            "fingerprints": self.fingerprints(),
        }
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        return path


def assignments_by_row(split: LaneSplit) -> dict[int, LaneAssignment]:
    """Index a split's assignments by envelope identity.

    Keyed on object identity rather than on ``event_id``: an ID collision puts two distinct
    envelopes with the same identity in one batch, and they can be routed differently.
    """
    return {
        id(envelope): assignment
        for bucket in (split.hot, split.deferred, split.late)
        for envelope, assignment in bucket
    }


def arrival_of(outcome: BatchOutcome, event_id: str) -> Arrival | None:
    """Return how one event arrived in this batch, or None when it was not in it."""
    for bucket in (outcome.split.hot, outcome.split.deferred, outcome.split.late):
        for envelope, assignment in bucket:
            if envelope.event_id == event_id:
                return assignment.arrival
    return None
