"""Module 2: the canonical envelope, identity and AIS sentinel handling."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tests.factories import T0_MS, ais_payload, delivery
from tideline.common.errors import LicenceError
from tideline.common.hashing import event_id as compute_event_id
from tideline.common.licences import SourceFidelity
from tideline.ingest.envelope import (
    COG_NOT_AVAILABLE,
    HEADING_NOT_AVAILABLE,
    ROT_NOT_AVAILABLE,
    SOG_NOT_AVAILABLE,
    AisPosition,
    EnvelopeFields,
    RawDelivery,
    build_envelope,
    normalise_cog,
    normalise_draught,
    normalise_eta,
    normalise_heading,
    normalise_rot,
    normalise_sog,
    normalise_text,
)

pytestmark = pytest.mark.unit


def _fields(**overrides: object) -> EnvelopeFields:
    base: dict[str, object] = {
        "mmsi": 219000001,
        "event_ts_ms": T0_MS,
        "lat": 55.6761,
        "lon": 12.5683,
        "sog": 11.4,
        "cog": 183.2,
    }
    base.update(overrides)
    return EnvelopeFields(**base)  # type: ignore[arg-type]


class TestSentinels:
    """AIS 'not available' codes must become null exactly once, at the boundary."""

    def test_speed_sentinel_becomes_null(self) -> None:
        assert normalise_sog(SOG_NOT_AVAILABLE) is None
        assert normalise_sog(103.0) is None

    def test_speed_zero_is_a_measurement_not_an_absence(self) -> None:
        """A moored vessel reports 0.0 kn. That is data, not a missing value."""
        assert normalise_sog(0.0) == 0.0

    def test_negative_speed_noise_is_clamped_not_dropped(self) -> None:
        assert normalise_sog(-0.1) == 0.0

    def test_course_sentinel_becomes_null_and_360_folds_to_zero(self) -> None:
        assert normalise_cog(COG_NOT_AVAILABLE) is None
        assert normalise_cog(359.9) == pytest.approx(359.9)
        assert normalise_cog(0.0) == 0.0

    def test_heading_sentinel_becomes_null(self) -> None:
        assert normalise_heading(HEADING_NOT_AVAILABLE) is None
        assert normalise_heading(183) == 183
        assert normalise_heading(400) is None

    def test_rate_of_turn_sentinel_becomes_null(self) -> None:
        assert normalise_rot(ROT_NOT_AVAILABLE) is None
        assert normalise_rot(0.0) == 0.0

    def test_zero_draught_is_absent_not_zero_metres(self) -> None:
        """No floating vessel has a zero draught, so 0 means the crew never set the field."""
        assert normalise_draught(0.0) is None
        assert normalise_draught(12.5) == 12.5

    def test_ais_text_padding_is_stripped(self) -> None:
        assert normalise_text("EVER GIVEN@@@@@@", max_length=120) == "EVER GIVEN"
        assert normalise_text("@@@@@@", max_length=120) is None
        assert normalise_text("   ", max_length=120) is None
        assert normalise_text(None, max_length=120) is None

    def test_text_is_truncated_to_the_contract_length(self) -> None:
        assert normalise_text("x" * 200, max_length=16) == "x" * 16

    def test_unset_eta_becomes_null(self) -> None:
        assert normalise_eta(0) is None
        assert normalise_eta(-1) is None
        assert normalise_eta(T0_MS) == T0_MS


class TestIdentity:
    """Architecture rule 4: deterministic event_id, receiver excluded."""

    def test_identity_is_reproducible(self) -> None:
        envelope = build_envelope(delivery(), _fields())
        assert envelope.event_id == envelope.recompute_event_id()

    def test_two_receivers_of_one_transmission_share_an_event_id(self) -> None:
        """The whole point of excluding the receiver: one event, two deliveries."""
        payload = ais_payload()
        first = build_envelope(delivery(payload=payload, receiver="station-01"), _fields())
        second = build_envelope(delivery(payload=payload, receiver="station-99"), _fields())
        assert first.event_id == second.event_id

    def test_different_receivers_still_produce_different_delivery_ids(self) -> None:
        payload = ais_payload()
        first = delivery(payload=payload, receiver="station-01")
        second = delivery(payload=payload, receiver="station-99")
        assert first.delivery_id != second.delivery_id

    def test_identity_changes_when_position_changes_beyond_quantisation(self) -> None:
        base = build_envelope(delivery(), _fields())
        moved = build_envelope(delivery(), _fields(lat=55.67611))
        assert base.event_id != moved.event_id

    def test_identity_is_stable_within_quantisation(self) -> None:
        """1e-5 degrees is the declared precision, so smaller differences are the same event."""
        base = build_envelope(delivery(), _fields(lat=55.676100))
        jitter = build_envelope(delivery(), _fields(lat=55.6761004))
        assert base.event_id == jitter.event_id

    def test_absent_speed_and_zero_speed_are_different_events(self) -> None:
        absent = build_envelope(delivery(), _fields(sog=None))
        moored = build_envelope(delivery(), _fields(sog=0.0))
        assert absent.event_id != moored.event_id

    def test_sentinel_speed_and_absent_speed_are_the_same_event(self) -> None:
        """Two sources encoding 'no speed' differently must agree on identity."""
        absent = build_envelope(delivery(), _fields(sog=None))
        sentinel = build_envelope(delivery(), _fields(sog=SOG_NOT_AVAILABLE))
        assert absent.event_id == sentinel.event_id

    def test_identity_matches_the_documented_formula(self) -> None:
        fields = _fields()
        expected = compute_event_id(
            source="dma",
            mmsi=219000001,
            event_ts_ms=T0_MS,
            lat=55.6761,
            lon=12.5683,
            sog=11.4,
            cog=183.2,
        )
        assert build_envelope(delivery(), fields).event_id == expected

    def test_event_id_is_32_lowercase_hex(self) -> None:
        envelope = build_envelope(delivery(), _fields())
        assert len(envelope.event_id) == 32
        assert envelope.event_id == envelope.event_id.lower()
        int(envelope.event_id, 16)


class TestProvenance:
    """Architecture rule 10: every row carries source, fidelity and licence."""

    def test_provenance_is_stamped_from_the_registry(self) -> None:
        envelope = build_envelope(delivery(source="dma"), _fields())
        assert envelope.source == "dma"
        assert envelope.source_fidelity is SourceFidelity.TERRESTRIAL_HISTORICAL
        assert envelope.licence == "dma-public"

    def test_live_source_gets_live_fidelity(self) -> None:
        envelope = build_envelope(delivery(source="digitraffic"), _fields())
        assert envelope.source_fidelity is SourceFidelity.TERRESTRIAL_LIVE

    def test_generated_source_is_marked_synthetic(self) -> None:
        envelope = build_envelope(delivery(source="chaos"), _fields())
        assert envelope.source_fidelity is SourceFidelity.SYNTHETIC
        assert envelope.is_synthetic is True

    def test_unregistered_source_is_refused(self) -> None:
        with pytest.raises(LicenceError):
            build_envelope(
                RawDelivery(source="mystery-feed", payload=ais_payload(), received_ts_ms=T0_MS),
                _fields(),
            )


class TestEnvelopeInvariants:
    def test_frozen(self) -> None:
        envelope = build_envelope(delivery(), _fields())
        with pytest.raises(ValidationError):
            envelope.mmsi = 1  # type: ignore[misc]

    def test_extra_fields_are_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            AisPosition(
                event_id="0" * 32,
                payload_hash="0" * 64,
                source="dma",
                source_fidelity=SourceFidelity.TERRESTRIAL_HISTORICAL,
                licence="dma-public",
                event_ts_ms=T0_MS,
                received_ts_ms=T0_MS,
                mmsi=1,
                surprise="x",  # type: ignore[call-arg]
            )

    def test_half_a_position_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            build_envelope(delivery(), _fields(lat=55.0, lon=None))

    def test_vessel_key_prefers_imo_because_imo_survives_identity_change(self) -> None:
        with_imo = build_envelope(delivery(), _fields(imo=9074729))
        without = build_envelope(delivery(), _fields())
        assert with_imo.vessel_key == "imo:9074729"
        assert without.vessel_key == "mmsi:219000001"

    def test_delay_is_received_minus_event(self) -> None:
        envelope = build_envelope(delivery(delay_minutes=7), _fields())
        assert envelope.delay_ms == 7 * 60_000

    def test_flag_is_upper_cased(self) -> None:
        envelope = build_envelope(delivery(), _fields(flag="dk"))
        assert envelope.flag == "DK"

    def test_ship_type_classification(self) -> None:
        tanker = build_envelope(delivery(), _fields(ship_type=80))
        cargo = build_envelope(delivery(), _fields(ship_type=70))
        other = build_envelope(delivery(), _fields(ship_type=37))
        assert (tanker.is_tanker, tanker.is_cargo) == (True, False)
        assert (cargo.is_tanker, cargo.is_cargo) == (False, True)
        assert (other.is_tanker, other.is_cargo) == (False, False)

    def test_moored_detection_uses_reported_status(self) -> None:
        anchored = build_envelope(delivery(), _fields(nav_status=1))
        moored = build_envelope(delivery(), _fields(nav_status=5))
        sailing = build_envelope(delivery(), _fields(nav_status=8))
        assert anchored.is_moored_or_anchored
        assert moored.is_moored_or_anchored
        assert not sailing.is_moored_or_anchored

    def test_bronze_row_carries_event_time_partitions(self) -> None:
        envelope = build_envelope(delivery(), _fields())
        row = envelope.to_bronze_row()
        assert row["dt"] == "2026-12-02"
        assert row["hour"] == 0
        assert row["event_id"] == envelope.event_id

    def test_raw_payload_is_kept_for_replay_and_can_be_suppressed(self) -> None:
        kept = build_envelope(delivery(), _fields())
        assert kept.raw_payload is not None
        dropped = build_envelope(delivery(), _fields(), keep_raw_payload=False)
        assert dropped.raw_payload is None

    def test_ingest_time_defaults_to_received_time(self) -> None:
        envelope = build_envelope(delivery(delay_minutes=3), _fields())
        assert envelope.ingest_ts_ms == envelope.received_ts_ms

    def test_explicit_ingest_time_is_kept_as_system_time(self) -> None:
        envelope = build_envelope(delivery(), _fields(), ingest_ts_ms=T0_MS + 999)
        assert envelope.ingest_ts_ms == T0_MS + 999
