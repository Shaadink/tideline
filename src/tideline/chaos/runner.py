"""Driving a chaos scenario through the real pipeline.

Nothing in here is a test double. The runner feeds generated deliveries to the same ingest
boundary, lane splitter, Bronze writer, Silver normaliser, vessel processor and Gold publisher
that the production driver uses (ADR 0003), one micro-batch at a time, and keeps what each stage
decided so the oracle can be compared against it.

Two details are load-bearing.

**Arrival order is preserved through the stages that care about it.** The lane split sorts rows
into three buckets, but Silver and the processor are stateful and must see the stream in the order
it arrived, or a chaos run would exercise an ordering no real deployment produces. So the split's
decisions are looked up per row and the rows themselves stay in arrival order.

**The watermark advances once per batch, at the end.** Every row in a batch is classified against
the watermark as it stood when the batch began; the timers fire afterwards. That is what Spark
does, and getting it wrong here would make the whole proof a proof about something else.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from tideline.chaos.generator import (
    GeneratedScenario,
    ScenarioSpec,
    generate,
    load_scenario,
)
from tideline.chaos.truth_ledger import TruthLedger
from tideline.common.config import LanePolicy
from tideline.common.errors import ProofFailure
from tideline.common.hashing import multiset_digest
from tideline.common.timeutil import FixedClock, from_epoch_ms
from tideline.ingest.adapters.synthetic import ChaosAdapter
from tideline.ingest.dispositions import DispositionCounter, DispositionRecord
from tideline.ingest.envelope import RawDelivery
from tideline.ingest.validate import FieldExtractor, IngestBoundary
from tideline.streaming.bronze import BronzeReceipt, LocalBronzeWriter, bronze_row
from tideline.streaming.jobs import GoldPublisher, PublishReceipt
from tideline.streaming.lanes import Arrival, LaneAssignment, LaneSplit, LaneSplitter
from tideline.streaming.late_correction import CorrectionLog, LateCorrector
from tideline.streaming.silver import SilverNormaliser, SilverRow
from tideline.streaming.sinks import InMemoryVersionedSink
from tideline.streaming.vessel_processor import VesselEvent, VesselProcessor

#: Fixed system time used to stamp receipts during a chaos run, so two runs of the same scenario
#: produce identical rows. No business logic reads it (CONTRIBUTING.md: determinism).
RUN_SYSTEM_TS_MS: Final[int] = 1_764_633_600_000


def chaos_extractors(spec: ScenarioSpec) -> dict[str, FieldExtractor]:
    """Return the extractor map for a scenario's feeds.

    Only the scenario's own source needs one. A delivery from an unregistered feed is rejected on
    policy before any extractor is looked up, which is why a mis-routed delivery does not need an
    adapter to exist for it.
    """
    return {spec.source: ChaosAdapter()}


@dataclass(frozen=True, slots=True)
class BatchResult:
    """What one micro-batch did, stage by stage."""

    index: int
    offered: int
    records: tuple[DispositionRecord, ...]
    split: LaneSplit
    bronze: BronzeReceipt | None
    silver: tuple[SilverRow, ...]
    events: tuple[VesselEvent, ...]
    late_events: tuple[VesselEvent, ...]
    publish: PublishReceipt
    watermark_ms: int

    @property
    def facts(self) -> int:
        """Rows that reached Bronze."""
        return self.split.routed


@dataclass(frozen=True, slots=True)
class ChaosRun:
    """A completed chaos run: the truth, every stage's decisions, and what Gold now asserts."""

    generated: GeneratedScenario
    batches: tuple[BatchResult, ...]
    counter: DispositionCounter
    bronze: LocalBronzeWriter
    publisher: GoldPublisher
    silver: tuple[SilverRow, ...]
    events: tuple[VesselEvent, ...]
    publish: PublishReceipt
    final_watermark_ms: int
    root: Path
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def spec(self) -> ScenarioSpec:
        """The scenario that was run."""
        return self.generated.spec

    @property
    def scenario(self) -> str:
        """The scenario id."""
        return self.generated.scenario

    @property
    def ledger(self) -> TruthLedger:
        """The truth ledger the run was generated from."""
        return self.generated.ledger

    @property
    def records(self) -> tuple[DispositionRecord, ...]:
        """Every disposition, in arrival order."""
        return tuple(record for batch in self.batches for record in batch.records)

    def observed_tables(self) -> dict[str, list[dict[str, Any]]]:
        """Return what the pipeline did, as the tables the parity comparison loads.

        These never feed an expectation: the oracle derives what *should* have happened from the
        truth ledger alone (architecture rule 6) and only then joins these in to compare.
        """
        return {
            "observed_dispositions": [
                {
                    "delivery_id": record.delivery_id,
                    "disposition": str(record.disposition),
                    "lane": str(record.lane),
                    "event_id": record.event_id,
                    "payload_hash": record.payload_hash,
                    "event_ts_ms": record.event_ts_ms,
                    "received_ts_ms": record.received_ts_ms,
                    "source": record.source,
                }
                for record in self.records
            ],
            "observed_bronze": [
                {
                    "event_id": str(row["event_id"]),
                    "mmsi": int(row["mmsi"]),
                    "event_ts_ms": int(row["event_ts_ms"]),
                    "lane": row.get("lane"),
                    "arrival": row.get("arrival"),
                }
                for row in self.bronze.iter_rows()
            ],
            "observed_findings": [
                {**window.to_row(), "code": "DARK_GAP"} for window in self.publisher.windows()
            ],
        }

    def fingerprints(self) -> dict[str, str]:
        """Stable digests of each stage, for the idempotence pillar and the receipt."""
        return {
            "truth": self.ledger.digest(),
            "dispositions": multiset_digest(
                f"{record.delivery_id}:{record.disposition}" for record in self.records
            ),
            "bronze": self.bronze.fingerprint(),
            "silver": multiset_digest(f"{row.event_id}:{row.payload_hash}" for row in self.silver),
            "events": multiset_digest(f"{event.event_key}:{event.kind}" for event in self.events),
            "effects": self.publisher.sink.effects_digest(),
            "corrections": self.publisher.corrector.log.digest(),
        }

    def counts(self) -> dict[str, int]:
        """Headline counts for the proof receipt."""
        return {
            "facts": len(self.ledger.facts),
            "facts_withheld": len(self.ledger.dropped_fact_ids()),
            "deliveries": len(self.generated.deliveries),
            "batches": len(self.batches),
            "bronze_rows": self.bronze.row_count(),
            "silver_rows": len(self.silver),
            "vessel_events": len(self.events),
            "live_findings": len(self.publisher.live_windows()),
            "withdrawn_findings": len(
                [window for window in self.publisher.windows() if window.retracted]
            ),
            "corrections": len(self.publisher.corrector.log),
        }

    def assert_stage_conservation(self) -> None:
        """Check every stage accounted for every row it was given (pillar 1).

        Raises:
            ProofFailure: naming the stage that lost something.
        """
        self.counter.assert_conserved(context=f"chaos/{self.scenario}")
        for batch in self.batches:
            batch.split.assert_conserved()
            batch.publish.assert_conserved()
            if len(batch.records) != batch.offered:
                raise ProofFailure(
                    "a batch produced a different number of dispositions than deliveries",
                    scenario=self.scenario,
                    batch=batch.index,
                    offered=batch.offered,
                    records=len(batch.records),
                )
        delivered = len(self.generated.deliveries)
        if self.counter.delivered != delivered:
            raise ProofFailure(
                "the boundary saw a different number of deliveries than were generated",
                scenario=self.scenario,
                generated=delivered,
                observed=self.counter.delivered,
            )


def run_scenario(
    name_or_spec: str | ScenarioSpec,
    *,
    root: Path,
    lanes: LanePolicy | None = None,
    generated: GeneratedScenario | None = None,
) -> ChaosRun:
    """Run one chaos scenario end to end through the real pipeline.

    Args:
        name_or_spec: a bundled scenario id, or a spec built in a test.
        root: directory for this run's Bronze dataset and artefacts. A fresh directory per run,
            because Bronze is append-only and refuses to overwrite a partition.
        lanes: lane policy; the configured one by default.
        generated: an already-generated scenario, when the caller wants to replay the exact same
            deliveries twice (which is how the idempotence pillar is checked).

    Returns:
        The completed run, with every stage's decisions kept.
    """
    spec = load_scenario(name_or_spec) if isinstance(name_or_spec, str) else name_or_spec
    policy = LanePolicy() if lanes is None else lanes
    policy.validate_consistency()
    scenario = generate(spec, lanes=policy) if generated is None else generated

    clock = FixedClock(from_epoch_ms(RUN_SYSTEM_TS_MS))
    boundary = IngestBoundary(extractors=chaos_extractors(spec), lanes=policy)
    splitter = LaneSplitter(policy=policy)
    writer = LocalBronzeWriter(root / "bronze", clock=clock)
    normaliser = SilverNormaliser()
    processor = VesselProcessor(policy=policy)
    publisher = GoldPublisher(
        LateCorrector(
            InMemoryVersionedSink(),
            log=CorrectionLog(root / "corrections.jsonl"),
            clock=clock,
        )
    )

    batches: list[BatchResult] = []
    silver_rows: list[SilverRow] = []
    all_events: list[VesselEvent] = []
    publish_total = PublishReceipt(offered=0)

    for index, batch in enumerate(scenario.batches()):
        result = _run_batch(
            index=index,
            deliveries=batch,
            boundary=boundary,
            splitter=splitter,
            writer=writer,
            normaliser=normaliser,
            processor=processor,
            publisher=publisher,
        )
        batches.append(result)
        silver_rows.extend(result.silver)
        all_events.extend(result.events)
        all_events.extend(result.late_events)
        publish_total = publish_total + result.publish

    run = ChaosRun(
        generated=scenario,
        batches=tuple(batches),
        counter=boundary.counter,
        bronze=writer,
        publisher=publisher,
        silver=tuple(silver_rows),
        events=tuple(all_events),
        publish=publish_total,
        final_watermark_ms=processor.watermark_ms,
        root=root,
        extra={"injection": scenario.injection.to_row()},
    )
    run.assert_stage_conservation()
    writer.verify().raise_for_mismatch()
    publisher.verify()
    return run


def _run_batch(
    *,
    index: int,
    deliveries: Sequence[RawDelivery],
    boundary: IngestBoundary,
    splitter: LaneSplitter,
    writer: LocalBronzeWriter,
    normaliser: SilverNormaliser,
    processor: VesselProcessor,
    publisher: GoldPublisher,
) -> BatchResult:
    """Run one micro-batch through every stage."""
    outcomes = boundary.offer_all(deliveries)
    records = tuple(outcome.record for outcome in outcomes)
    envelopes = [
        outcome.envelope
        for outcome in outcomes
        if outcome.disposition.produces_fact and outcome.envelope is not None
    ]

    split = splitter.split(envelopes)
    split.assert_conserved()
    assignments = _assignments_by_row(split)

    rows = [bronze_row(envelope, assignment=assignments[id(envelope)]) for envelope in envelopes]
    receipt = writer.write(rows) if rows else None

    in_window: list[VesselEvent] = []
    late_events: list[VesselEvent] = []
    late_rows: list[SilverRow] = []
    silver: list[SilverRow] = []

    for envelope in envelopes:
        row = normaliser.normalise(envelope)
        silver.append(row)
        output = processor.handle(row)
        if assignments[id(envelope)].arrival is Arrival.LATE:
            late_rows.append(row)
            late_events.extend(output.events)
        else:
            in_window.extend(output.events)

    timer_output = processor.advance_watermark(
        max(split.watermark_after_ms, processor.watermark_ms)
    )
    in_window.extend(timer_output.events)

    publish = publisher.apply_events(tuple(in_window), late=False)
    publish = publish + publisher.apply_events(tuple(late_events), late=True)
    # Late rows are applied to Gold last, so a correction acts on the window set as it stands
    # after this batch's own findings have been published.
    publish = publish + publisher.correct_for_late_rows(late_rows)

    return BatchResult(
        index=index,
        offered=len(deliveries),
        records=records,
        split=split,
        bronze=receipt,
        silver=tuple(silver),
        events=tuple(in_window),
        late_events=tuple(late_events),
        publish=publish,
        watermark_ms=processor.watermark_ms,
    )


def _assignments_by_row(split: LaneSplit) -> dict[int, LaneAssignment]:
    """Index a split's assignments by the identity of the envelope object.

    Keyed on object identity rather than on ``event_id``, because an ID collision puts two
    distinct envelopes with the same identity in one batch and they can be routed differently.
    """
    return {
        id(envelope): assignment
        for bucket in (split.hot, split.deferred, split.late)
        for envelope, assignment in bucket
    }


def replay(run: ChaosRun, *, root: Path) -> ChaosRun:
    """Run the same generated deliveries again, into fresh state.

    This is how the idempotence pillar is checked: the two runs must agree on every fingerprint,
    which is a stronger statement than "merging twice is a no-op" - it says the pipeline's output
    is a function of its input and nothing else.
    """
    return run_scenario(run.spec, root=root, generated=run.generated)


def observed_digest(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> str:
    """Return a stable digest of a set of observed tables, for receipts."""
    return multiset_digest(f"{name}:{len(rows)}" for name, rows in sorted(tables.items()))
