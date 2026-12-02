"""Silver: normalisation, enrichment and the two admission gates.

The rule that shapes every test here is that Silver **marks and never drops**. A rate-capped
position, a position from an MMSI still on probation and a static message with no position all
become Silver rows; what changes is whether they are eligible for detection and what reason the row
carries. So each gate is tested twice: once that it fires, and once that the row survives it.
"""

from __future__ import annotations

import pytest

from tests.factories import T0_MS, envelope, track
from tideline.common.timeutil import MS_PER_HOUR, MS_PER_MINUTE
from tideline.reference.geo import H3_RES_PORT, H3_RES_STS, H3_RES_ZONE, Point
from tideline.reference.ports import PortRegistry
from tideline.reference.zones_h3 import MOORED_GAP_HOURS, OPEN_SEA_GAP_HOURS, ZoneRegistry
from tideline.streaming.silver import (
    PROBATION_MIN_SEPARATION_MS,
    PROBATION_TTL_MS,
    RATE_CAP_PER_VESSEL_MINUTE,
    SILVER_SCHEMA_VERSION,
    SilverNormaliser,
    Suppression,
    silver_fingerprint,
)

# Rotterdam, inside the port radius and in no risk corridor.
ROTTERDAM_LAT, ROTTERDAM_LON = 51.92, 4.48
# Mid-Black-Sea: a risk corridor, no port.
BLACK_SEA_LAT, BLACK_SEA_LON = 44.0, 35.0
# Fujairah offshore anchorage.
ANCHORAGE_LAT, ANCHORAGE_LON = 25.15, 56.45
# Open ocean: no zone, no port.
OCEAN_LAT, OCEAN_LON = -30.0, -20.0


@pytest.fixture
def normaliser() -> SilverNormaliser:
    """A normaliser over the bundled reference data."""
    return SilverNormaliser()


def confirm(normaliser: SilverNormaliser, *, mmsi: int = 219000001, lat: float, lon: float) -> int:
    """Take a vessel through probation and return the next free event time.

    Two positions a minute apart leave probation; the second minute is returned so a following
    test is not charged for the warm-up against the rate cap.
    """
    normaliser.normalise(envelope(mmsi=mmsi, event_ts_ms=T0_MS, lat=lat, lon=lon))
    normaliser.normalise(envelope(mmsi=mmsi, event_ts_ms=T0_MS + MS_PER_MINUTE, lat=lat, lon=lon))
    return T0_MS + 2 * MS_PER_MINUTE


class TestConstruction:
    """Bounds and registry injection."""

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"rate_cap_per_minute": 0}, "rate cap must be positive"),
            ({"state_horizon_ms": 0}, "state horizon must be positive"),
            ({"state_capacity": 0}, "state capacity must be positive"),
        ],
    )
    def test_non_positive_bounds_are_refused(self, kwargs: dict[str, int], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            SilverNormaliser(**kwargs)  # type: ignore[arg-type]

    def test_an_empty_registry_is_honoured_not_replaced(self) -> None:
        # An empty registry is falsy, so `ports or port_registry()` would silently re-enrich rows
        # the caller meant to leave unenriched. The same bug as the dedup index in module 2.
        normaliser = SilverNormaliser(ports=PortRegistry(()), zones=ZoneRegistry(()))
        row = normaliser.normalise(envelope(lat=ROTTERDAM_LAT, lon=ROTTERDAM_LON))
        assert row.zone_ids == ()
        assert row.port_locode is None
        assert row.dark_gap_threshold_hours == OPEN_SEA_GAP_HOURS


class TestEnrichment:
    """The reference-data join."""

    def test_a_position_in_a_port_names_the_port(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope(lat=ROTTERDAM_LAT, lon=ROTTERDAM_LON))
        assert row.port_locode == "NLRTM"
        assert row.port_kind == "PORT"
        assert not row.in_anchorage

    def test_a_position_in_an_anchorage_sets_the_anchorage_flag(
        self, normaliser: SilverNormaliser
    ) -> None:
        # This flag is what suppresses the loiter detector: lying still in an anchorage is what
        # anchorages are for.
        row = normaliser.normalise(envelope(lat=ANCHORAGE_LAT, lon=ANCHORAGE_LON))
        assert row.in_anchorage
        assert row.port_locode is not None

    def test_a_position_in_a_risk_corridor_carries_the_short_threshold(
        self, normaliser: SilverNormaliser
    ) -> None:
        row = normaliser.normalise(envelope(lat=BLACK_SEA_LAT, lon=BLACK_SEA_LON))
        assert "black-sea" in row.zone_ids
        assert row.in_elevated_risk_zone
        assert row.dark_gap_threshold_hours == 2.0

    def test_open_ocean_carries_the_default_threshold(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope(lat=OCEAN_LAT, lon=OCEAN_LON))
        assert row.zone_ids == ()
        assert not row.in_elevated_risk_zone
        assert row.dark_gap_threshold_hours == OPEN_SEA_GAP_HOURS

    def test_a_moored_vessel_in_a_corridor_gets_the_moored_threshold(
        self, normaliser: SilverNormaliser
    ) -> None:
        # The row must carry the threshold that actually applies, not the zone's headline number,
        # because the dark-gap detector reads it from the row.
        row = normaliser.normalise(envelope(lat=BLACK_SEA_LAT, lon=BLACK_SEA_LON, nav_status=5))
        assert row.is_moored_or_anchored
        assert row.dark_gap_threshold_hours == MOORED_GAP_HOURS

    def test_the_three_h3_resolutions_are_all_present(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope(lat=ROTTERDAM_LAT, lon=ROTTERDAM_LON))
        point = Point(ROTTERDAM_LAT, ROTTERDAM_LON)
        assert row.h3_sts == point.cell(H3_RES_STS)
        assert row.h3_port == point.cell(H3_RES_PORT)
        assert row.h3_zone == point.cell(H3_RES_ZONE)

    def test_provenance_and_classification_ride_along(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope(ship_type=80))
        assert row.source == "dma"
        assert row.source_fidelity == "TERRESTRIAL_HISTORICAL"
        assert row.licence
        assert row.is_tanker
        assert not row.is_cargo
        assert not row.is_synthetic


class TestContinuity:
    """Gap, distance, bearing and implied speed."""

    def test_the_first_position_has_no_continuity(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope())
        assert row.gap_ms is None
        assert row.distance_km is None
        assert row.bearing_deg is None
        assert row.implied_speed_knots is None

    def test_the_second_position_measures_the_run(self, normaliser: SilverNormaliser) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS + MS_PER_HOUR, lat=55.1, lon=12.0))
        assert row.gap_ms == MS_PER_HOUR
        assert row.distance_km == pytest.approx(11.12, abs=0.05)
        assert row.bearing_deg == pytest.approx(0.0, abs=1e-6)
        assert row.implied_speed_knots == pytest.approx(6.0, abs=0.05)

    def test_a_stationary_vessel_has_no_bearing(self, normaliser: SilverNormaliser) -> None:
        # A bearing from a zero-length run is arbitrary; reporting one would invite a detector to
        # read meaning into noise.
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS + 60_000, lat=55.0, lon=12.0))
        assert row.distance_km == 0.0
        assert row.bearing_deg is None
        assert row.implied_speed_knots == 0.0

    def test_a_teleport_shows_up_as_an_impossible_implied_speed(
        self, normaliser: SilverNormaliser
    ) -> None:
        # This is the number the spoof detector reads. 400 km in a minute is ~13,000 knots.
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS + 60_000, lat=58.6, lon=12.0))
        assert row.implied_speed_knots is not None
        assert row.implied_speed_knots > 1_000

    def test_the_gap_is_measured_per_hull(self, normaliser: SilverNormaliser) -> None:
        normaliser.normalise(envelope(mmsi=219000001, event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(
            envelope(mmsi=219000002, event_ts_ms=T0_MS + MS_PER_HOUR, lat=55.0, lon=12.0)
        )
        assert row.gap_ms is None

    def test_a_static_message_does_not_reset_the_position_history(
        self, normaliser: SilverNormaliser
    ) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        normaliser.normalise(
            envelope(event_ts_ms=T0_MS + 60_000, lat=None, lon=None, sog=None, cog=None)
        )
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS + 120_000, lat=55.1, lon=12.0))
        assert row.distance_km == pytest.approx(11.12, abs=0.05)
        # The implied speed is measured from the last *position*, two minutes back, not from the
        # static message in between.
        assert row.implied_speed_knots == pytest.approx(180.0, abs=1.0)


class TestOutOfOrder:
    """A row below the vessel's own high-water mark."""

    def test_an_out_of_order_row_is_flagged_and_gets_no_continuity(
        self, normaliser: SilverNormaliser
    ) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS + MS_PER_HOUR, lat=55.0, lon=12.0))
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.1, lon=12.0))
        assert row.out_of_order
        assert row.gap_ms is None
        assert row.implied_speed_knots is None

    def test_an_out_of_order_row_does_not_rewind_the_vessel_state(
        self, normaliser: SilverNormaliser
    ) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS + MS_PER_HOUR, lat=55.0, lon=12.0))
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=50.0, lon=12.0))
        state = normaliser.state_for(219000001)
        assert state is not None
        assert state.last_event_ts_ms == T0_MS + MS_PER_HOUR
        assert state.last_lat == 55.0

    def test_an_in_order_row_after_an_out_of_order_one_measures_from_the_high_water_mark(
        self, normaliser: SilverNormaliser
    ) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        normaliser.normalise(envelope(event_ts_ms=T0_MS - MS_PER_HOUR, lat=40.0, lon=12.0))
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS + 60_000, lat=55.01, lon=12.0))
        assert not row.out_of_order
        assert row.gap_ms == 60_000


class TestRateCap:
    """At most 40 positions per vessel per event-minute, and the row still exists."""

    def test_positions_within_the_cap_are_eligible(self, normaliser: SilverNormaliser) -> None:
        start = confirm(normaliser, lat=55.0, lon=12.0)
        rows = [
            normaliser.normalise(
                envelope(event_ts_ms=start + index, lat=55.0 + index * 1e-4, lon=12.0)
            )
            for index in range(RATE_CAP_PER_VESSEL_MINUTE)
        ]
        assert all(row.eligible_for_detection for row in rows)

    def test_the_excess_is_marked_but_still_produced(self, normaliser: SilverNormaliser) -> None:
        start = confirm(normaliser, lat=55.0, lon=12.0)
        for index in range(RATE_CAP_PER_VESSEL_MINUTE):
            normaliser.normalise(
                envelope(event_ts_ms=start + index, lat=55.0 + index * 1e-4, lon=12.0)
            )
        row = normaliser.normalise(
            envelope(event_ts_ms=start + RATE_CAP_PER_VESSEL_MINUTE, lat=56.0, lon=12.0)
        )
        assert Suppression.RATE_CAPPED in row.suppressions
        assert not row.eligible_for_detection
        # The row exists: dropping it would break the conservation equation.
        assert row.event_id

    def test_the_budget_resets_each_event_minute(self, normaliser: SilverNormaliser) -> None:
        start = confirm(normaliser, lat=55.0, lon=12.0)
        for index in range(RATE_CAP_PER_VESSEL_MINUTE + 5):
            normaliser.normalise(
                envelope(event_ts_ms=start + index, lat=55.0 + index * 1e-4, lon=12.0)
            )
        row = normaliser.normalise(envelope(event_ts_ms=start + MS_PER_MINUTE, lat=55.5, lon=12.0))
        assert row.eligible_for_detection

    def test_the_budget_is_per_vessel(self, normaliser: SilverNormaliser) -> None:
        start = confirm(normaliser, mmsi=219000001, lat=55.0, lon=12.0)
        for index in range(RATE_CAP_PER_VESSEL_MINUTE + 2):
            normaliser.normalise(
                envelope(
                    mmsi=219000001, event_ts_ms=start + index, lat=55.0 + index * 1e-4, lon=12.0
                )
            )
        other = normaliser.normalise(
            envelope(mmsi=219000002, event_ts_ms=start, lat=55.0, lon=12.0)
        )
        assert Suppression.RATE_CAPPED not in other.suppressions

    def test_out_of_order_rows_are_not_charged_to_the_current_minute(
        self, normaliser: SilverNormaliser
    ) -> None:
        # Otherwise one burst of late data could suppress every live position for that minute.
        start = confirm(normaliser, lat=55.0, lon=12.0)
        for index in range(RATE_CAP_PER_VESSEL_MINUTE + 10):
            normaliser.normalise(
                envelope(event_ts_ms=start - MS_PER_HOUR + index, lat=54.0, lon=12.0)
            )
        row = normaliser.normalise(envelope(event_ts_ms=start + 1_000, lat=55.2, lon=12.0))
        assert row.eligible_for_detection

    def test_a_lower_cap_can_be_configured(self) -> None:
        normaliser = SilverNormaliser(rate_cap_per_minute=1)
        start = confirm(normaliser, lat=55.0, lon=12.0)
        first = normaliser.normalise(envelope(event_ts_ms=start, lat=55.0, lon=12.0))
        second = normaliser.normalise(envelope(event_ts_ms=start + 1, lat=55.01, lon=12.0))
        assert first.eligible_for_detection
        assert Suppression.RATE_CAPPED in second.suppressions

    def test_suppression_reasons_are_counted(self, normaliser: SilverNormaliser) -> None:
        normaliser.normalise(envelope())
        assert normaliser.suppressed_by[str(Suppression.MMSI_PROBATION)] == 1


class TestProbation:
    """A new MMSI is provisional until it has proved it is a transmitter."""

    def test_the_first_position_is_provisional(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope())
        assert row.provisional
        assert Suppression.MMSI_PROBATION in row.suppressions
        assert not row.eligible_for_detection

    def test_a_second_position_far_enough_apart_confirms_the_mmsi(
        self, normaliser: SilverNormaliser
    ) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(
            envelope(event_ts_ms=T0_MS + PROBATION_MIN_SEPARATION_MS, lat=55.01, lon=12.0)
        )
        assert not row.provisional
        assert row.eligible_for_detection

    def test_a_second_position_too_close_together_stays_provisional(
        self, normaliser: SilverNormaliser
    ) -> None:
        # Two pings one second apart are what a decoding artefact looks like, not a vessel.
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(envelope(event_ts_ms=T0_MS + 1_000, lat=55.001, lon=12.0))
        assert row.provisional

    def test_a_static_message_cannot_end_probation(self, normaliser: SilverNormaliser) -> None:
        normaliser.normalise(envelope(event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        row = normaliser.normalise(
            envelope(
                event_ts_ms=T0_MS + PROBATION_MIN_SEPARATION_MS,
                lat=None,
                lon=None,
                sog=None,
                cog=None,
            )
        )
        assert row.provisional
        assert Suppression.NO_POSITION in row.suppressions

    def test_a_confirmed_mmsi_stays_confirmed(self, normaliser: SilverNormaliser) -> None:
        start = confirm(normaliser, lat=55.0, lon=12.0)
        row = normaliser.normalise(envelope(event_ts_ms=start, lat=55.02, lon=12.0))
        assert not row.provisional

    def test_silence_longer_than_the_ttl_returns_the_mmsi_to_probation(
        self, normaliser: SilverNormaliser
    ) -> None:
        # MMSI values are recycled; a long-dormant number reappearing deserves the same
        # scepticism as a new one.
        start = confirm(normaliser, lat=55.0, lon=12.0)
        row = normaliser.normalise(
            envelope(event_ts_ms=start + PROBATION_TTL_MS + 60_000, lat=55.0, lon=12.0)
        )
        assert row.provisional

    def test_silence_shorter_than_the_ttl_does_not(self, normaliser: SilverNormaliser) -> None:
        start = confirm(normaliser, lat=55.0, lon=12.0)
        row = normaliser.normalise(
            envelope(event_ts_ms=start + PROBATION_TTL_MS - 60_000, lat=55.0, lon=12.0)
        )
        assert not row.provisional


class TestNoPosition:
    """Static messages are facts too."""

    def test_a_static_message_has_no_geography(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(
            envelope(lat=None, lon=None, sog=None, cog=None, vessel_name="NORDIC STAR")
        )
        assert Suppression.NO_POSITION in row.suppressions
        assert row.h3_sts is None
        assert row.zone_ids == ()
        assert row.dark_gap_threshold_hours is None
        assert row.vessel_name == "NORDIC STAR"

    def test_no_position_is_not_a_quality_gate(self) -> None:
        assert not Suppression.NO_POSITION.is_quality_gate
        assert Suppression.RATE_CAPPED.is_quality_gate
        assert Suppression.MMSI_PROBATION.is_quality_gate


class TestStateBounds:
    """State must not grow without limit."""

    def test_quiet_vessels_are_evicted_on_event_time(self) -> None:
        normaliser = SilverNormaliser(state_horizon_ms=MS_PER_HOUR)
        normaliser.normalise(envelope(mmsi=219000001, event_ts_ms=T0_MS, lat=55.0, lon=12.0))
        assert normaliser.tracked_vessels == 1
        normaliser.normalise(
            envelope(mmsi=219000002, event_ts_ms=T0_MS + 3 * MS_PER_HOUR, lat=55.0, lon=12.0)
        )
        assert normaliser.state_for(219000001) is None
        assert normaliser.state_for(219000002) is not None

    def test_eviction_uses_event_time_not_wall_clock(self) -> None:
        # A replay of historical data must evict exactly what the live run evicted, so the horizon
        # is measured against the data's own clock.
        normaliser = SilverNormaliser(state_horizon_ms=MS_PER_HOUR)
        for index in range(3):
            normaliser.normalise(
                envelope(
                    mmsi=219000001 + index, event_ts_ms=T0_MS + index * 60_000, lat=55.0, lon=12.0
                )
            )
        assert normaliser.tracked_vessels == 3

    def test_the_hard_capacity_drops_the_oldest_hulls(self) -> None:
        normaliser = SilverNormaliser(state_capacity=3)
        for index in range(6):
            normaliser.normalise(
                envelope(
                    mmsi=219000001 + index,
                    event_ts_ms=T0_MS + index * 1_000,
                    lat=55.0,
                    lon=12.0,
                )
            )
        assert normaliser.tracked_vessels <= 3
        assert normaliser.state_for(219000001) is None
        assert normaliser.state_for(219000006) is not None

    def test_capacity_eviction_is_deterministic(self) -> None:
        def run() -> list[int]:
            normaliser = SilverNormaliser(state_capacity=4)
            for index in range(10):
                normaliser.normalise(
                    envelope(
                        mmsi=219000001 + index,
                        event_ts_ms=T0_MS + index * 1_000,
                        lat=55.0,
                        lon=12.0,
                    )
                )
            return sorted(
                mmsi for mmsi in range(219000001, 219000011) if normaliser.state_for(mmsi)
            )

        assert run() == run()


class TestBatch:
    """Batch accounting: Silver marks, never drops."""

    def test_every_offered_envelope_produces_exactly_one_row(
        self, normaliser: SilverNormaliser
    ) -> None:
        batch = normaliser.normalise_all(track(count=7))
        assert len(batch.rows) == 7
        assert batch.offered == 7
        assert batch.unaccounted == 0

    def test_input_order_is_preserved(self, normaliser: SilverNormaliser) -> None:
        envelopes = track(count=5)
        batch = normaliser.normalise_all(envelopes)
        assert [row.event_id for row in batch.rows] == [item.event_id for item in envelopes]

    def test_eligible_and_suppressed_partition_the_batch(
        self, normaliser: SilverNormaliser
    ) -> None:
        batch = normaliser.normalise_all(track(count=5))
        assert len(batch.eligible) + len(batch.suppressed) == len(batch.rows)
        # The first two positions are the probation warm-up, so they are suppressed.
        assert len(batch.suppressed) == 1
        assert len(batch.eligible) == 4

    def test_suppression_counters_are_reported_on_the_batch(
        self, normaliser: SilverNormaliser
    ) -> None:
        batch = normaliser.normalise_all(track(count=3))
        assert batch.suppressed_by[str(Suppression.MMSI_PROBATION)] == 1

    def test_an_empty_batch_is_accounted_for(self, normaliser: SilverNormaliser) -> None:
        batch = normaliser.normalise_all([])
        assert batch.rows == ()
        assert batch.unaccounted == 0


class TestRowForm:
    """What reaches Delta and Postgres."""

    def test_the_row_renders_enums_and_tuples_plainly(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope(lat=BLACK_SEA_LAT, lon=BLACK_SEA_LON)).to_row()
        assert row["suppressions"] == ["MMSI_PROBATION"]
        assert isinstance(row["zone_ids"], list)
        assert row["silver_schema_version"] == SILVER_SCHEMA_VERSION
        assert row["source_fidelity"] == "TERRESTRIAL_HISTORICAL"

    def test_the_row_carries_the_partition_keys(self, normaliser: SilverNormaliser) -> None:
        row = normaliser.normalise(envelope()).to_row()
        assert row["dt"] == "2026-12-02"
        assert row["hour"] == 0


class TestFingerprint:
    """The digest the proof receipts carry."""

    def test_the_fingerprint_is_order_independent(self, normaliser: SilverNormaliser) -> None:
        rows = normaliser.normalise_all(track(count=5)).rows
        assert silver_fingerprint(rows) == silver_fingerprint(tuple(reversed(rows)))

    def test_the_fingerprint_is_multiplicity_sensitive(self, normaliser: SilverNormaliser) -> None:
        rows = normaliser.normalise_all(track(count=3)).rows
        assert silver_fingerprint(rows) != silver_fingerprint((*rows, rows[0]))

    def test_a_different_set_of_rows_has_a_different_fingerprint(
        self, normaliser: SilverNormaliser
    ) -> None:
        first = normaliser.normalise_all(track(count=3)).rows
        second = normaliser.normalise_all(track(count=3, start_ts_ms=T0_MS + MS_PER_HOUR)).rows
        assert silver_fingerprint(first) != silver_fingerprint(second)
