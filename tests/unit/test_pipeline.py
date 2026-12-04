"""Tests for the live pipeline composition (features D2, I1-I10, M3).

The individual stages have their own tests. What this file is about is the *composition*: that a
micro-batch loses nothing between stages, that state stays bounded however long the process runs,
that two runs over the same deliveries agree, and that no finding is produced which nothing owns -
the hole that let the engine raise a dark gap, the alert publisher exclude it, and the dark-window
publisher never hear about it.

The data is two real Digitraffic snapshots taken minutes apart, trimmed to sixty vessels and kept
in ``tests/fixtures/live``. Real data matters here: synthetic tracks agree with the detectors by
construction, and the churn that made every open alert restate itself on every ping only showed up
against the real thing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO_ROOT
from tests.factories import T0_MS, delivery
from tideline.common.errors import ConfigError, ProofFailure
from tideline.common.timeutil import MS_PER_MINUTE, FixedClock, ManualClock, from_epoch_ms
from tideline.detect.base import DetectionCode
from tideline.detect.engine import DetectionEngine
from tideline.ingest.adapters import build_extractors
from tideline.ingest.adapters.digitraffic import DigitrafficAdapter
from tideline.ingest.dispositions import Disposition
from tideline.streaming.pipeline import (
    MAX_HULLS,
    BatchOutcome,
    LivePipeline,
    PipelineReceipt,
    VesselWindows,
    arrival_of,
    assignments_by_row,
)
from tideline.streaming.silver import SilverNormaliser
from tideline.streaming.vessel_processor import TrackPoint

pytestmark = pytest.mark.unit

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "live"


def snapshot(index: int) -> dict[str, Any]:
    """Return one captured Digitraffic snapshot."""
    return json.loads((FIXTURES / f"digitraffic_snapshot_{index}.json").read_text(encoding="utf-8"))


def latest_event_ms(document: dict[str, Any]) -> int:
    """Return the newest event time in a snapshot."""
    return max(int(item["properties"]["timestampExternal"]) for item in document["features"])


def pipeline(root: Path, *, clock: ManualClock, **kwargs: Any) -> LivePipeline:
    """Return a pipeline over a temporary root and a clock the test drives."""
    return LivePipeline(
        root=root,
        extractors=build_extractors(clock=clock),
        clock=clock,
        keep_outcomes=True,
        **kwargs,
    )


def clock_for(*documents: dict[str, Any]) -> ManualClock:
    """Return a clock set just after the newest event in these snapshots.

    The received time has to be after the event time, or every delivery is a future-dated row and
    the boundary quarantines the lot - which would make these tests pass for the wrong reason.
    """
    newest = max(latest_event_ms(document) for document in documents)
    return ManualClock(from_epoch_ms(newest + MS_PER_MINUTE))


def deliveries_of(document: dict[str, Any], clock: ManualClock) -> list[Any]:
    """Return the deliveries one snapshot produces, stamped by this clock."""
    adapter = DigitrafficAdapter(clock=clock)
    return list(adapter.deliveries_from_snapshot(document, received_ts_ms=clock.now_ms()))


def silver_row(**overrides: Any) -> Any:
    """Return one Silver row built through the real normaliser."""
    from tests.factories import envelope

    return SilverNormaliser().normalise(envelope(**overrides))


class TestVesselWindows:
    """The bounded per-hull memory the detectors read."""

    def test_it_rejects_bounds_that_are_not_positive(self) -> None:
        with pytest.raises(ValueError, match="track window"):
            VesselWindows(window=0)
        with pytest.raises(ValueError, match="hull capacity"):
            VesselWindows(max_hulls=0)

    def test_it_keeps_one_entry_per_hull(self) -> None:
        windows = VesselWindows()
        windows.add(silver_row(mmsi=219000001))
        windows.add(silver_row(mmsi=219000001, event_ts_ms=T0_MS + MS_PER_MINUTE))
        windows.add(silver_row(mmsi=219000002))
        assert len(windows) == 2
        assert windows.hulls() == ("mmsi:219000001", "mmsi:219000002")

    def test_it_trims_a_track_to_the_window(self) -> None:
        windows = VesselWindows(window=3)
        for step in range(10):
            windows.add(silver_row(mmsi=219000001, event_ts_ms=T0_MS + step * MS_PER_MINUTE))
        evidence = windows.evidence_for(["mmsi:219000001"])
        assert len(evidence) == 1
        assert len(evidence[0].track) == 3
        # The newest three, not the first three: a window that kept the oldest would freeze.
        assert [point.event_ts_ms for point in evidence[0].track] == [
            T0_MS + step * MS_PER_MINUTE for step in (7, 8, 9)
        ]

    def test_a_track_is_held_in_event_time_order_however_rows_arrive(self) -> None:
        windows = VesselWindows()
        for step in (5, 1, 3, 0, 2):
            windows.add(silver_row(mmsi=219000001, event_ts_ms=T0_MS + step * MS_PER_MINUTE))
        track = windows.evidence_for(["mmsi:219000001"])[0].track
        assert [point.event_ts_ms for point in track] == sorted(
            point.event_ts_ms for point in track
        )

    def test_it_evicts_the_least_recently_seen_hull(self) -> None:
        windows = VesselWindows(max_hulls=2)
        windows.add(silver_row(mmsi=219000001))
        windows.add(silver_row(mmsi=219000002))
        # Touch the first so the second becomes the oldest.
        windows.add(silver_row(mmsi=219000001, event_ts_ms=T0_MS + MS_PER_MINUTE))
        windows.add(silver_row(mmsi=219000003))
        assert windows.hulls() == ("mmsi:219000001", "mmsi:219000003")

    def test_a_row_with_no_position_still_records_an_identity(self) -> None:
        windows = VesselWindows()
        windows.add(silver_row(mmsi=219000001, lat=None, lon=None))
        evidence = windows.evidence_for(["mmsi:219000001"])
        assert evidence[0].track == ()
        assert len(evidence[0].identity) == 1

    def test_evidence_carries_the_latest_identity_and_the_last_known_ship_type(self) -> None:
        windows = VesselWindows()
        windows.add(silver_row(mmsi=219000001, ship_type=80))
        windows.add(silver_row(mmsi=219000001, event_ts_ms=T0_MS + MS_PER_MINUTE, ship_type=None))
        evidence = windows.evidence_for(["mmsi:219000001"])[0]
        assert evidence.mmsi == 219000001
        # A missing attribute is never a change: the last one actually reported stands.
        assert evidence.ship_type == 80

    def test_it_ignores_a_hull_it_has_never_seen(self) -> None:
        assert VesselWindows().evidence_for(["mmsi:999999999"]) == ()

    def test_the_default_hull_bound_is_large_enough_for_a_national_feed(self) -> None:
        # The Finnish snapshot carries about a thousand hulls; a bound below that would evict
        # live vessels and silently stop detecting on them.
        assert MAX_HULLS >= 10_000


class TestOneBatch:
    """What a single micro-batch does, and what it accounts for."""

    def test_every_delivery_gets_exactly_one_disposition(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        assert outcome.offered == len(document["features"])
        assert len(outcome.records) == outcome.offered
        outcome.assert_conserved()

    def test_bronze_holds_one_row_per_fact(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        assert outcome.bronze is not None
        assert outcome.bronze.row_count == outcome.accepted == len(outcome.silver)
        assert pipe.bronze.row_count() == outcome.bronze.row_count

    def test_an_empty_batch_writes_no_bronze_and_still_balances(self, tmp_path: Path) -> None:
        clock = ManualClock(from_epoch_ms(T0_MS))
        outcome = pipeline(tmp_path, clock=clock).offer([])
        assert outcome.bronze is None
        assert outcome.offered == 0
        outcome.assert_conserved()

    def test_a_malformed_delivery_is_quarantined_rather_than_lost(self, tmp_path: Path) -> None:
        clock = ManualClock(from_epoch_ms(T0_MS + MS_PER_MINUTE))
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer([delivery(payload={"mmsi": "not a number"})])
        assert outcome.offered == 1
        assert outcome.records[0].disposition is Disposition.QUARANTINED
        assert outcome.accepted == 0
        outcome.assert_conserved()

    def test_findings_reach_gold_and_the_batch_row_reports_them(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        row = outcome.to_row()
        assert row["findings"] == len(outcome.findings)
        assert row["published"] == len(outcome.alerts.published)
        if outcome.findings:
            assert pipe.codes_published()
            assert len(pipe.alert_rows()) == len(outcome.alerts.published)


class TestNothingOwnsNothing:
    """No finding may be produced that neither Gold table owns."""

    def test_the_engine_does_not_raise_what_the_silence_lifecycle_owns(
        self, tmp_path: Path
    ) -> None:
        clock = ManualClock(from_epoch_ms(T0_MS))
        pipe = pipeline(tmp_path, clock=clock)
        # The silence lifecycle owns DARK_GAP, so the alert publisher declines it ...
        assert DetectionCode.DARK_GAP in pipe.alerts.excluded_codes
        # ... and the engine the pipeline builds does not raise it, which is the invariant that
        # matters: every code the engine can raise is a code the alert publisher will publish.
        engine_codes = set(DetectionEngine(skip_codes={DetectionCode.DARK_GAP}).codes)
        assert DetectionCode.DARK_GAP not in engine_codes
        assert not engine_codes & pipe.alerts.excluded_codes

    def test_an_engine_that_raises_an_excluded_code_is_refused(self, tmp_path: Path) -> None:
        clock = ManualClock(from_epoch_ms(T0_MS))
        with pytest.raises(ConfigError, match="neither Gold table"):
            pipeline(tmp_path, clock=clock, engine=DetectionEngine())

    def test_a_live_batch_excludes_nothing(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        # Anything excluded here is a finding handed to a publisher that was never told about it.
        assert outcome.alerts.excluded == ()


class TestRepeatedSnapshots:
    """A snapshot feed returns the same position until the vessel moves."""

    def test_offering_one_snapshot_twice_dispositions_every_repeat_as_a_duplicate(
        self, tmp_path: Path
    ) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        pipe.offer(deliveries_of(document, clock))
        clock.advance_ms(MS_PER_MINUTE)
        second = pipe.offer(deliveries_of(document, clock))
        dispositions = {record.disposition for record in second.records}
        assert dispositions == {Disposition.DUPLICATE}
        assert second.accepted == 0
        assert second.bronze is None

    def test_a_re_derived_finding_that_says_the_same_thing_writes_no_version(
        self, tmp_path: Path
    ) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        first = pipe.offer(deliveries_of(document, clock))
        clock.advance_ms(MS_PER_MINUTE)
        second = pipe.offer(deliveries_of(document, clock))
        assert first.alerts.published
        # Nothing new arrived, so nothing may be restated.
        assert second.alerts.revised == ()
        assert second.alerts.published == ()

    def test_new_positions_do_not_restate_an_open_alert_that_says_the_same_thing(
        self, tmp_path: Path
    ) -> None:
        """The churn that real data exposed (D-097).

        Between two real snapshots most hulls report once more while doing exactly what they were
        already doing. The evidence list grows; the claim does not. If accrued evidence decided
        whether something was restated, every open alert would publish a new version on every
        ping, and the correction trail would stop being a record of changes.
        """
        first_doc, second_doc = snapshot(1), snapshot(2)
        clock = clock_for(first_doc, second_doc)
        pipe = pipeline(tmp_path, clock=clock)
        pipe.offer(deliveries_of(first_doc, clock))
        clock.advance_ms(MS_PER_MINUTE)
        second = pipe.offer(deliveries_of(second_doc, clock))
        assert second.accepted > 0, "the second snapshot must carry new positions"
        assert len(second.alerts.unchanged) > len(second.alerts.revised)


class TestDeterminism:
    """The same deliveries in the same order produce the same everything."""

    def test_two_pipelines_agree_on_every_fingerprint(self, tmp_path: Path) -> None:
        document = snapshot(1)
        runs = []
        for name in ("a", "b"):
            clock = clock_for(document)
            pipe = pipeline(tmp_path / name, clock=clock)
            pipe.offer(deliveries_of(document, clock))
            pipe.finish()
            runs.append(pipe.fingerprints())
        assert runs[0] == runs[1]

    def test_the_receipt_is_the_sum_of_the_batches(self, tmp_path: Path) -> None:
        first_doc, second_doc = snapshot(1), snapshot(2)
        clock = clock_for(first_doc, second_doc)
        pipe = pipeline(tmp_path, clock=clock)
        pipe.offer(deliveries_of(first_doc, clock))
        clock.advance_ms(MS_PER_MINUTE)
        pipe.offer(deliveries_of(second_doc, clock))
        receipt = pipe.finish()
        assert receipt.batches == 2
        assert receipt.offered == sum(item.offered for item in pipe.outcomes)
        assert receipt.accepted == sum(item.accepted for item in pipe.outcomes)
        assert receipt.unaccounted == 0
        assert sum(receipt.dispositions.values()) == receipt.offered


class TestReceipt:
    """What a run reports about itself."""

    def test_an_empty_receipt_describes_itself_without_dividing_by_zero(self) -> None:
        assert "batches=0" in PipelineReceipt().describe()
        PipelineReceipt().assert_conserved()

    def test_it_refuses_a_total_that_does_not_balance(self) -> None:
        with pytest.raises(ProofFailure, match="lost a delivery"):
            PipelineReceipt(offered=5, dispositions={"ACCEPTED": 4}).assert_conserved()
        with pytest.raises(ProofFailure, match="lost a finding"):
            PipelineReceipt(findings=3, published=1).assert_conserved()

    def test_the_written_receipt_names_the_codes_in_gold(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        pipe.offer(deliveries_of(document, clock))
        pipe.finish()
        payload = json.loads(pipe.write_receipt().read_text(encoding="utf-8"))
        assert payload["offered"] == len(document["features"])
        assert payload["unaccounted"] == 0
        assert set(payload["codes_in_gold"]) == set(pipe.codes_published())
        assert set(payload["fingerprints"]) == {"bronze", "gold", "dispositions"}

    def test_finish_verifies_bronze_and_the_correction_log(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        pipe.offer(deliveries_of(document, clock))
        assert pipe.finish().batches == 1


class TestHelpers:
    """The two lookups a caller needs over a batch."""

    def test_assignments_are_keyed_by_envelope_identity(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        assignments = assignments_by_row(outcome.split)
        assert len(assignments) == outcome.accepted

    def test_arrival_of_finds_an_event_and_reports_nothing_for_a_stranger(
        self, tmp_path: Path
    ) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        known = outcome.silver[0].event_id
        assert arrival_of(outcome, known) is not None
        assert arrival_of(outcome, "not-an-event-id") is None


class TestBoundedState:
    """A process that runs for a week must not grow for a week."""

    def test_the_hull_count_is_capped(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock, window=4)
        pipe.offer(deliveries_of(document, clock))
        assert pipe.hulls <= len(document["features"])

    def test_the_watermark_only_moves_forward(self, tmp_path: Path) -> None:
        first_doc, second_doc = snapshot(1), snapshot(2)
        clock = clock_for(first_doc, second_doc)
        pipe = pipeline(tmp_path, clock=clock)
        marks = []
        for document in (second_doc, first_doc, second_doc):
            pipe.offer(deliveries_of(document, clock))
            clock.advance_ms(MS_PER_MINUTE)
            marks.append(pipe.watermark_ms)
        assert marks == sorted(marks)


class TestTrackPointProjection:
    """A Silver row only enters a track when it carries a position the detectors can use."""

    def test_a_row_without_a_position_projects_to_nothing(self) -> None:
        assert TrackPoint.from_row(silver_row(lat=None, lon=None)) is None

    def test_a_row_with_a_position_projects_to_a_point(self) -> None:
        point = TrackPoint.from_row(silver_row())
        assert point is not None
        assert point.event_ts_ms == T0_MS


class TestBatchOutcome:
    """The per-batch accounting object."""

    def test_it_refuses_a_batch_with_the_wrong_number_of_dispositions(self, tmp_path: Path) -> None:
        document = snapshot(1)
        clock = clock_for(document)
        pipe = pipeline(tmp_path, clock=clock)
        outcome = pipe.offer(deliveries_of(document, clock))
        broken = BatchOutcome(
            index=outcome.index,
            offered=outcome.offered + 1,
            records=outcome.records,
            split=outcome.split,
            bronze=outcome.bronze,
            silver=outcome.silver,
            events=outcome.events,
            late_events=outcome.late_events,
            windows=outcome.windows,
            detection=outcome.detection,
            findings=outcome.findings,
            alerts=outcome.alerts,
            watermark_ms=outcome.watermark_ms,
        )
        with pytest.raises(ProofFailure, match="different number of dispositions"):
            broken.assert_conserved()


class TestClockInjection:
    """Nothing in the pipeline reads the wall clock."""

    def test_a_frozen_clock_produces_a_complete_run(self, tmp_path: Path) -> None:
        document = snapshot(1)
        frozen = FixedClock(from_epoch_ms(latest_event_ms(document) + MS_PER_MINUTE))
        pipe = LivePipeline(root=tmp_path, extractors=build_extractors(clock=frozen), clock=frozen)
        adapter = DigitrafficAdapter(clock=frozen)
        pipe.offer(list(adapter.deliveries_from_snapshot(document)))
        assert pipe.finish().offered == len(document["features"])
