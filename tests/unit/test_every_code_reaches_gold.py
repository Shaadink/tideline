"""Every alert type reaches `gold.vessel_alerts` through the real pipeline (Day 1 gate).

The detectors each have their own tests, and so does the publisher. What nothing checked until now
is the sentence the gate actually asks for: that a vessel behaving in each of the ways TIDELINE
claims to detect produces, from raw deliveries, a row in Gold carrying that code. That is a
different claim from "the detector returns a finding" - between the two lie the boundary, the
lanes, Silver's enrichment, the per-hull window, severity filtering, merging, and a publisher that
deliberately declines one of the codes.

It found the hole it was written to find: the engine was raising `DARK_GAP`, the alert publisher
was excluding it because the silence lifecycle owns that code, and the silence lifecycle never
heard about it (D-098).

Every track here is SYNTHETIC and built from the thresholds in `rules.yaml`, at coordinates chosen
against the bundled reference data rather than guessed: a berth inside Rotterdam, a point in the
Black Sea risk corridor with no port within thirty kilometres, and a patch of mid-Atlantic in no
zone at all. A test that quietly drifted into a port polygon would pass for the wrong reason.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.factories import T0_MS, ais_payload, delivery, extractors
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE, ManualClock, from_epoch_ms
from tideline.detect.base import DetectionCode
from tideline.detect.sar_match import SarSweep
from tideline.ingest.envelope import RawDelivery
from tideline.reference.sar import scene_from_corners, synthetic_detections
from tideline.streaming.pipeline import LivePipeline

pytestmark = pytest.mark.unit

# --- places, checked against the bundled reference data ---------------------------------------

#: A berth inside the Rotterdam port polygon. Also inside the North Sea zone, which is why the
#: port-call fixture produces a zone finding too.
BERTH = (51.92, 4.48)

#: In the Black Sea risk corridor, with no port within 30 km. The dark-gap threshold here is two
#: hours rather than four, and a zone entry is reported on dwell.
CORRIDOR = (43.2, 33.5)

#: Mid-Atlantic: no zone, no port, no anchorage. Loitering, draught shifts and transfers are all
#: detectable here and excused nowhere.
OPEN_SEA = (35.0, -40.0)

TANKER = 80
IMO = 9074729


def ping(
    *,
    mmsi: int,
    offset_ms: int,
    at: tuple[float, float],
    sog: float = 11.4,
    **overrides: Any,
) -> RawDelivery:
    """Return one delivery for a hull at a place and a time offset from T0."""
    payload = ais_payload(
        mmsi=mmsi,
        event_ts_ms=T0_MS + offset_ms,
        lat=at[0],
        lon=at[1],
        sog=sog,
        ship_type=TANKER,
        **overrides,
    )
    return delivery(source="dma", payload=payload, delay_minutes=1.0)


def drift(base: tuple[float, float], *, metres_north: float = 0.0) -> tuple[float, float]:
    """Return a point *metres_north* of *base*, which keeps a track from being frozen.

    Positions repeating to five decimal places while the clock moves is itself a finding (a
    replayed or frozen feed), so a loitering fixture has to actually drift a little - which is
    what a vessel making under two knots does anyway.
    """
    return (base[0] + metres_north / 111_320.0, base[1])


def run(
    root: Path,
    batches: Sequence[Sequence[RawDelivery]],
    *,
    sweeps: Sequence[SarSweep] = (),
) -> LivePipeline:
    """Run these batches through one real pipeline and return it.

    A radar sweep is offered with the last batch, which is when the pipeline holds the fullest
    AIS picture - the same order a worker would see, where a scene is matched against whatever
    was known by the time it was processed.
    """
    clock = ManualClock(from_epoch_ms(T0_MS + 48 * MS_PER_HOUR))
    pipeline = LivePipeline(root=root, extractors=extractors(), clock=clock, keep_outcomes=True)
    last = len(batches) - 1
    for index, batch in enumerate(batches):
        pipeline.offer(batch, sweeps=sweeps if index == last else ())
    pipeline.finish()
    return pipeline


def codes_in_gold(pipeline: LivePipeline) -> set[str]:
    """Which codes currently stand in `gold.vessel_alerts`."""
    return set(pipeline.codes_published())


# --- the behaviours ---------------------------------------------------------------------------


def port_call_track() -> list[list[RawDelivery]]:
    """A tanker alongside in Rotterdam for two hours: a port call, and a zone entry with it."""
    mmsi = 219000101
    pings = [
        ping(mmsi=mmsi, offset_ms=step * 10 * MS_PER_MINUTE, at=BERTH, sog=0.2, nav_status=5)
        for step in range(13)
    ]
    return [pings]


def zone_entry_track() -> list[list[RawDelivery]]:
    """Two hours in the Black Sea risk corridor, under way."""
    mmsi = 219000102
    pings = [
        ping(
            mmsi=mmsi,
            offset_ms=step * 10 * MS_PER_MINUTE,
            at=drift(CORRIDOR, metres_north=step * 900),
            sog=9.0,
        )
        for step in range(13)
    ]
    return [pings]


def spoof_track() -> list[list[RawDelivery]]:
    """Two positions 400 km apart, five minutes apart: nothing floats that fast."""
    mmsi = 219000103
    return [
        [
            ping(mmsi=mmsi, offset_ms=0, at=OPEN_SEA),
            ping(mmsi=mmsi, offset_ms=2 * MS_PER_MINUTE, at=drift(OPEN_SEA, metres_north=1_000)),
            ping(
                mmsi=mmsi,
                offset_ms=7 * MS_PER_MINUTE,
                at=(OPEN_SEA[0] + 5.0, OPEN_SEA[1] + 5.0),
            ),
        ]
    ]


def loiter_track() -> list[list[RawDelivery]]:
    """Eight hours under two knots inside a few hundred metres, in open sea."""
    mmsi = 219000104
    pings = [
        ping(
            mmsi=mmsi,
            offset_ms=step * 10 * MS_PER_MINUTE,
            at=drift(OPEN_SEA, metres_north=(step % 5) * 20),
            sog=0.8,
        )
        for step in range(49)
    ]
    return [pings]


def draught_track() -> list[list[RawDelivery]]:
    """A three-metre draught change, with ninety minutes between the two readings.

    The interval the rule measures is between the two differing draughts, not across the track, so
    the pings are spaced beyond the one-hour minimum rather than merely spanning it.
    """
    mmsi = 219000105
    return [
        [
            ping(
                mmsi=mmsi,
                offset_ms=step * 90 * MS_PER_MINUTE,
                at=drift(OPEN_SEA, metres_north=step * 900),
                sog=1.0,
                draught=12.5 if step < 2 else 9.2,
            )
            for step in range(4)
        ]
    ]


def data_quality_track() -> list[list[RawDelivery]]:
    """A draught that changes by more than any hull has: a typo, not a transfer.

    AIS draught is typed in by hand and routinely wrong, so a nineteen-metre change is reported as
    a data-quality problem rather than counted as evasion.
    """
    mmsi = 219000106
    return [
        [
            ping(
                mmsi=mmsi,
                offset_ms=step * 90 * MS_PER_MINUTE,
                at=drift(OPEN_SEA, metres_north=step * 900),
                sog=1.0,
                draught=1.0 if step < 2 else 20.0,
            )
            for step in range(4)
        ]
    ]


def identity_change_track() -> list[list[RawDelivery]]:
    """One hull, one IMO, a new name, call sign and flag while at sea."""
    mmsi = 219000107
    before = [
        ping(
            mmsi=mmsi,
            offset_ms=step * 30 * MS_PER_MINUTE,
            at=drift(OPEN_SEA, metres_north=step * 500),
            imo=IMO,
            vessel_name="SYNTHETIC ALPHA",
            call_sign="OZAA",
            flag="DK",
        )
        for step in range(4)
    ]
    after = [
        ping(
            mmsi=mmsi,
            offset_ms=(4 + step) * 30 * MS_PER_MINUTE,
            at=drift(OPEN_SEA, metres_north=(4 + step) * 500),
            imo=IMO,
            vessel_name="SYNTHETIC BETA",
            call_sign="OZBB",
            flag="RU",
        )
        for step in range(4)
    ]
    return [before, after]


def clone_track() -> list[list[RawDelivery]]:
    """One MMSI reporting from two oceans within ten minutes."""
    mmsi = 219000108
    return [
        [
            ping(mmsi=mmsi, offset_ms=0, at=OPEN_SEA),
            ping(mmsi=mmsi, offset_ms=2 * MS_PER_MINUTE, at=drift(OPEN_SEA, metres_north=600)),
            ping(mmsi=mmsi, offset_ms=5 * MS_PER_MINUTE, at=(OPEN_SEA[0] + 9.0, OPEN_SEA[1])),
        ]
    ]


def sts_track() -> list[list[RawDelivery]]:
    """Two hulls, 200 m apart, both barely moving, for an hour, in open sea."""
    first, second = 219000109, 219000110
    pings: list[RawDelivery] = []
    for step in range(13):
        offset = step * 5 * MS_PER_MINUTE
        pings.append(
            ping(
                mmsi=first,
                offset_ms=offset,
                at=drift(OPEN_SEA, metres_north=(step % 3) * 15),
                sog=0.5,
            )
        )
        pings.append(
            ping(
                mmsi=second,
                offset_ms=offset,
                at=drift(OPEN_SEA, metres_north=200 + (step % 3) * 15),
                sog=0.6,
            )
        )
    return [pings]


def dark_gap_track() -> list[list[RawDelivery]]:
    """A hull trusted, then silent for six hours in a two-hour corridor, then the clock moves on.

    Two pings thirty seconds apart earn the MMSI out of probation, because one report from a
    never-before-seen MMSI is as likely to be a decoding artefact as a vessel. The silence is then
    real, and the watermark reaching past the threshold is what confirms it.
    """
    mmsi = 219000111
    warm_up = [
        ping(mmsi=mmsi, offset_ms=0, at=CORRIDOR, sog=9.0),
        ping(mmsi=mmsi, offset_ms=60_000, at=drift(CORRIDOR, metres_north=280), sog=9.0),
        ping(mmsi=mmsi, offset_ms=2 * 60_000, at=drift(CORRIDOR, metres_north=560), sog=9.0),
    ]
    after = [
        ping(
            mmsi=mmsi,
            offset_ms=8 * MS_PER_HOUR + step * MS_PER_MINUTE,
            at=drift(CORRIDOR, metres_north=1_000 + step * 280),
            sog=9.0,
        )
        for step in range(3)
    ]
    return [warm_up, after]


def dark_sar_track() -> list[list[RawDelivery]]:
    """One hull reporting honestly in mid-Atlantic, so the radar sweep has an AIS picture.

    The contact the sweep carries is forty kilometres away from it. Nothing reported there, so
    the hull the satellite saw was present and not reporting.
    """
    mmsi = 219000222
    return [
        [
            ping(
                mmsi=mmsi,
                offset_ms=step * 10 * MS_PER_MINUTE,
                at=drift(OPEN_SEA, metres_north=step * 1_000),
                sog=12.0,
            )
            for step in range(4)
        ]
    ]


def dark_sar_sweep() -> tuple[SarSweep, ...]:
    """A Sentinel-1 scene over the same water, with one contact nothing accounts for."""
    sensed_ms = T0_MS + 30 * MS_PER_MINUTE
    scene = scene_from_corners(
        "S1A_IW_GRDH_SYNTHETIC_OPEN_SEA",
        sensed_from_ms=sensed_ms,
        sensed_to_ms=sensed_ms + 25_000,
        corners=[(34.0, -41.0), (34.0, -39.0), (36.0, -39.0), (36.0, -41.0)],
        origin="SYNTHETIC: a footprint for the gate test, not an acquisition",
    )
    # 40 km east of the hull's track: far outside the 1 km matching radius, and far enough that
    # no reporting interval or positional error explains it.
    contact = (OPEN_SEA[0], OPEN_SEA[1] + 0.44)
    return (SarSweep(scene=scene, detections=synthetic_detections(scene, [contact])),)


BEHAVIOURS: dict[DetectionCode, Any] = {
    DetectionCode.PORT_CALL: port_call_track,
    DetectionCode.ZONE_ENTRY: zone_entry_track,
    DetectionCode.SPOOF_JUMP: spoof_track,
    DetectionCode.LOITERING: loiter_track,
    DetectionCode.DRAUGHT_SHIFT: draught_track,
    DetectionCode.DATA_QUALITY: data_quality_track,
    DetectionCode.IDENTITY_CHANGE: identity_change_track,
    DetectionCode.IDENTITY_CLONE: clone_track,
    DetectionCode.STS_MEETING: sts_track,
    DetectionCode.DARK_GAP: dark_gap_track,
    DetectionCode.DARK_SAR: dark_sar_track,
}

#: Behaviours whose evidence is not AIS. A sweep is offered alongside the deliveries.
SWEEPS: dict[DetectionCode, Any] = {DetectionCode.DARK_SAR: dark_sar_sweep}


def sweeps_for(code: DetectionCode) -> tuple[SarSweep, ...]:
    """The radar sweeps this behaviour needs, if any."""
    build = SWEEPS.get(code)
    return () if build is None else build()


class TestEachBehaviourReachesGold:
    """One behaviour at a time, from raw deliveries to a row in Gold."""

    @pytest.mark.parametrize("code", sorted(BEHAVIOURS, key=str))
    def test_the_behaviour_produces_its_code_in_gold(
        self, code: DetectionCode, tmp_path: Path
    ) -> None:
        pipeline = run(tmp_path, BEHAVIOURS[code](), sweeps=sweeps_for(code))
        assert str(code) in codes_in_gold(pipeline), (
            f"{code} never reached gold.vessel_alerts; "
            f"codes present: {sorted(codes_in_gold(pipeline))}"
        )

    @pytest.mark.parametrize("code", sorted(BEHAVIOURS, key=str))
    def test_the_run_accounts_for_every_delivery_and_finding(
        self, code: DetectionCode, tmp_path: Path
    ) -> None:
        pipeline = run(tmp_path, BEHAVIOURS[code](), sweeps=sweeps_for(code))
        receipt = pipeline.receipt
        assert sum(receipt.dispositions.values()) == receipt.offered
        assert receipt.unaccounted == 0

    @pytest.mark.parametrize("code", sorted(BEHAVIOURS, key=str))
    def test_every_alert_row_carries_what_an_investigator_needs(
        self, code: DetectionCode, tmp_path: Path
    ) -> None:
        pipeline = run(tmp_path, BEHAVIOURS[code](), sweeps=sweeps_for(code))
        rows = pipeline.alert_rows()
        assert rows
        for row in rows:
            assert row["code"]
            assert row["subject_key"]
            assert row["version"] >= 1
            # An alert nobody can explain is an alert nobody will act on. A finding cites the rule
            # version it was judged under; a dark window, which the streaming lifecycle publishes
            # rather than the engine, cites the threshold it crossed.
            payload = row["payload"]
            assert payload.get("rule_version") or payload.get("threshold_ms"), row


class TestEveryCodeIsCovered:
    """The list above has to stay honest as codes are added."""

    def test_every_code_is_exercised_here(self) -> None:
        # Every one of them, with nothing named as "not yet": DARK_SAR joined the rest when the
        # Sentinel-1 scene source landed (D-116). This fails the day a code is added with no
        # behaviour behind it, which is the point of it.
        assert set(DetectionCode) == set(BEHAVIOURS)

    def test_the_whole_set_reaches_gold_in_one_run(self, tmp_path: Path) -> None:
        """Every behaviour at once, through one pipeline, as a live worker would see them."""
        batches: list[list[RawDelivery]] = []
        for build in BEHAVIOURS.values():
            for index, batch in enumerate(build()):
                while len(batches) <= index:
                    batches.append([])
                batches[index].extend(batch)
        # Each batch is offered in event-time order, as a feed would deliver it.
        ordered = [sorted(batch, key=lambda item: item.received_ts_ms) for batch in batches]
        every_sweep = tuple(sweep for build in SWEEPS.values() for sweep in build())
        pipeline = run(tmp_path, ordered, sweeps=every_sweep)
        missing = {str(code) for code in BEHAVIOURS} - codes_in_gold(pipeline)
        assert missing == set(), f"missing from gold.vessel_alerts: {sorted(missing)}"
