"""Module 3: the six source adapters (features D1, D2).

Each adapter is tested on the shape its source actually publishes, including the format traps
that silently corrupt data rather than failing: day-first dates, longitude-first coordinates,
AIS second-of-minute masquerading as a timestamp, tenths encoding, and fixed-point coordinates.

``extract`` is pure, so these tests need no network.
"""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest

from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import FixedClock, from_epoch_ms, iso
from tideline.ingest.adapters import (
    ADAPTER_CLASSES,
    AishubAdapter,
    AisstreamAdapter,
    DigitrafficAdapter,
    DmaAdapter,
    KystverketAdapter,
    MarineCadastreAdapter,
    build_extractors,
    historical_sources,
    live_sources,
)
from tideline.ingest.adapters.aishub import decode_coordinate, parse_aishub_time
from tideline.ingest.adapters.aisstream import parse_aisstream_time
from tideline.ingest.adapters.dma import parse_dma_timestamp
from tideline.ingest.adapters.marinecadastre import parse_imo, parse_marinecadastre_timestamp
from tideline.ingest.adapters.synthetic import ChaosAdapter, DemoAdapter
from tideline.ingest.dispositions import Disposition
from tideline.ingest.validate import IngestBoundary

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


# --------------------------------------------------------------------------- registry ----


class TestRegistry:
    def test_all_six_sources_are_registered(self) -> None:
        assert set(ADAPTER_CLASSES) == {
            "dma",
            "marinecadastre",
            "digitraffic",
            "kystverket",
            "aisstream",
            "aishub",
        }

    def test_live_and_historical_sets(self) -> None:
        assert live_sources() == ["aishub", "aisstream", "digitraffic", "kystverket"]
        assert historical_sources() == ["dma", "marinecadastre"]

    def test_every_adapter_has_a_licence_registration(self) -> None:
        for adapter in build_extractors().values():
            assert adapter.registration.licence_id

    def test_credential_requiring_sources_are_declared(self) -> None:
        assert AisstreamAdapter.needs_credential is True
        assert AishubAdapter.needs_credential is True
        assert DigitrafficAdapter.needs_credential is False

    def test_historical_adapters_derive_received_time_from_event_time(self) -> None:
        """Stamping 'now' would mark a whole backfill DEFERRED and break replay (ADR 0001)."""
        adapter = DmaAdapter()
        assert adapter.received_ts_ms(1_796_169_600_000) == 1_796_169_660_000

    def test_live_backoff_is_deterministic_and_capped(self) -> None:
        adapter = DigitrafficAdapter()
        assert adapter.reconnect_delay_seconds(0) == 0.0
        assert adapter.reconnect_delay_seconds(1) == 1.0
        assert adapter.reconnect_delay_seconds(4) == 8.0
        assert adapter.reconnect_delay_seconds(50) == adapter.reconnect_max_seconds


# -------------------------------------------------------------------------------- DMA ----

DMA_HEADER = (
    "# Timestamp,Type of mobile,MMSI,Latitude,Longitude,Navigational status,ROT,SOG,COG,"
    "Heading,IMO,Callsign,Name,Ship type,Cargo type,Width,Length,"
    "Type of position fixing device,Draught,Destination,ETA,Data source type,A,B,C,D\n"
)
DMA_ROW = (
    "02/12/2026 04:15:30,Class A,219000001,55.676100,12.568300,Under way using engine,"
    "0.0,11.4,183.2,183,9074729,OZSV,MAERSK EDMONTON,Tanker,Unknown,32,200,GPS,12.5,"
    "ROTTERDAM,02/12/2026 18:00:00,AIS,100,100,16,16\n"
)


def dma_row() -> dict[str, str]:
    """Return the single parsed row of the DMA fixture."""
    adapter = DmaAdapter()
    rows = list(adapter.read_rows(io.StringIO(DMA_HEADER + DMA_ROW)))
    assert len(rows) == 1
    return dict(rows[0])


class TestDma:
    def test_timestamps_are_parsed_day_first(self) -> None:
        """02/12/2026 is 2 December, not 12 February. Month-first parsing mis-dates the feed."""
        assert iso(parse_dma_timestamp("02/12/2026 04:15:30")) == "2026-12-02T04:15:30.000Z"

    def test_an_unrecognised_timestamp_is_refused_not_guessed(self) -> None:
        with pytest.raises(ValueError, match="unrecognised"):
            parse_dma_timestamp("December 2nd 2026")
        with pytest.raises(ValueError, match="missing"):
            parse_dma_timestamp("Unknown")

    def test_a_full_row_maps_onto_canonical_fields(self) -> None:
        fields = DmaAdapter().extract(dma_row())
        assert fields.mmsi == 219000001
        assert iso(fields.event_ts_ms) == "2026-12-02T04:15:30.000Z"
        assert fields.lat == pytest.approx(55.6761)
        assert fields.lon == pytest.approx(12.5683)
        assert fields.sog == pytest.approx(11.4)
        assert fields.cog == pytest.approx(183.2)
        assert fields.heading == 183
        assert fields.imo == 9074729
        assert fields.call_sign == "OZSV"
        assert fields.vessel_name == "MAERSK EDMONTON"
        assert fields.draught == pytest.approx(12.5)
        assert fields.destination == "ROTTERDAM"

    def test_text_navigational_status_becomes_an_itu_code(self) -> None:
        assert DmaAdapter().extract(dma_row()).nav_status == 0
        row = dma_row() | {"Navigational status": "Moored"}
        assert DmaAdapter().extract(row).nav_status == 5

    def test_text_ship_type_maps_into_the_tanker_range(self) -> None:
        assert DmaAdapter().extract(dma_row()).ship_type == 80
        assert DmaAdapter().extract(dma_row() | {"Ship type": "Cargo"}).ship_type == 70

    def test_unknown_tokens_become_none(self) -> None:
        row = dma_row() | {"Draught": "Unknown", "IMO": "", "Destination": "Unknown"}
        fields = DmaAdapter().extract(row)
        assert fields.draught is None
        assert fields.imo is None
        assert fields.destination is None

    def test_a_base_station_is_not_a_vessel(self) -> None:
        """A fixed base station would otherwise look like a permanently moored ship."""
        with pytest.raises(ValueError, match="not a vessel"):
            DmaAdapter().extract(dma_row() | {"Type of mobile": "Base Station"})

    def test_an_aid_to_navigation_is_not_a_vessel(self) -> None:
        """A buoy would otherwise look like a vessel loitering forever."""
        with pytest.raises(ValueError, match="not a vessel"):
            DmaAdapter().extract(dma_row() | {"Type of mobile": "AtoN"})

    def test_class_b_is_a_vessel(self) -> None:
        fields = DmaAdapter().extract(dma_row() | {"Type of mobile": "Class B"})
        assert fields.message_type == 18

    def test_a_missing_mmsi_raises_so_the_boundary_can_quarantine_it(self) -> None:
        with pytest.raises(ValueError, match="MMSI"):
            DmaAdapter().extract(dma_row() | {"MMSI": ""})

    def test_reading_a_file_numbers_deliveries_for_deterministic_replay(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "aisdk-2026-12-02.csv"
        path.write_text(DMA_HEADER + DMA_ROW + DMA_ROW, encoding="utf-8")
        deliveries = list(DmaAdapter().read_file(path, receiver="dma-national"))
        assert [delivery.sequence for delivery in deliveries] == [0, 1]
        assert all(delivery.source == "dma" for delivery in deliveries)
        assert all(delivery.receiver == "dma-national" for delivery in deliveries)

    def test_an_unparseable_row_still_becomes_a_delivery(self) -> None:
        """A row dropped by the adapter would never be counted, so pillar 1 could not see it."""
        adapter = DmaAdapter()
        rows = iter([{"MMSI": "", "# Timestamp": "nonsense"}])
        deliveries = list(adapter.deliveries_from_rows(rows))
        assert len(deliveries) == 1


# ---------------------------------------------------------------------- MarineCadastre ----

MC_HEADER = (
    "MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName,IMO,CallSign,VesselType,Status,"
    "Length,Width,Draft,Cargo,TransceiverClass\n"
)
MC_ROW = (
    "367123450,2026-12-02T04:15:30,29.74210,-95.08330,0.1,211.3,215,SEABULK TRADER,"
    "IMO9183456,WDE1234,80,5,183,32,11.3,0,A\n"
)


def mc_row() -> dict[str, str | None]:
    """Return the single parsed row of the MarineCadastre fixture."""
    rows = list(MarineCadastreAdapter().read_rows(io.StringIO(MC_HEADER + MC_ROW)))
    assert len(rows) == 1
    return dict(rows[0])


class TestMarineCadastre:
    def test_a_timestamp_without_an_offset_is_treated_as_utc(self) -> None:
        """Parsing it as local time would shift every US position by the reader's offset."""
        assert iso(parse_marinecadastre_timestamp("2026-12-02T04:15:30")) == (
            "2026-12-02T04:15:30.000Z"
        )

    def test_a_missing_timestamp_is_refused(self) -> None:
        with pytest.raises(ValueError, match="BaseDateTime"):
            parse_marinecadastre_timestamp("")

    def test_a_full_row_maps_onto_canonical_fields(self) -> None:
        fields = MarineCadastreAdapter().extract(mc_row())
        assert fields.mmsi == 367123450
        assert fields.lat == pytest.approx(29.7421)
        assert fields.lon == pytest.approx(-95.0833)
        assert fields.sog == pytest.approx(0.1)
        assert fields.nav_status == 5
        assert fields.ship_type == 80
        assert fields.vessel_name == "SEABULK TRADER"
        assert fields.draught == pytest.approx(11.3)
        assert fields.message_type == 1

    def test_the_imo_prefix_is_stripped(self) -> None:
        assert parse_imo("IMO9183456") == 9183456
        assert parse_imo("9183456") == 9183456
        assert parse_imo("") is None
        assert parse_imo(None) is None
        assert parse_imo("IMO") is None

    def test_rate_of_turn_is_absent_because_the_source_does_not_publish_it(self) -> None:
        assert MarineCadastreAdapter().extract(mc_row()).rot is None

    def test_blank_cells_become_none(self) -> None:
        row = mc_row() | {"Heading": None, "Draft": None, "VesselName": None}
        fields = MarineCadastreAdapter().extract(row)
        assert fields.heading is None
        assert fields.draught is None
        assert fields.vessel_name is None

    def test_class_b_transceiver_maps_to_message_type_18(self) -> None:
        assert (
            MarineCadastreAdapter().extract(mc_row() | {"TransceiverClass": "B"}).message_type == 18
        )


# ------------------------------------------------------------------------- Digitraffic ----


def digitraffic_feature() -> dict[str, object]:
    """Return one Digitraffic GeoJSON feature."""
    return {
        "mmsi": 230123456,
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [24.9384, 60.1699]},
        "properties": {
            "mmsi": 230123456,
            "sog": 12.3,
            "cog": 95.4,
            "navStat": 0,
            "rot": 0,
            "posAcc": True,
            "raim": False,
            "heading": 96,
            "timestamp": 30,
            "timestampExternal": 1_796_184_930_000,
        },
    }


class TestDigitraffic:
    def test_geojson_coordinates_are_longitude_first(self) -> None:
        """Reading them latitude-first would place Helsinki traffic off Somalia."""
        fields = DigitrafficAdapter().extract(digitraffic_feature())
        assert fields.lat == pytest.approx(60.1699)
        assert fields.lon == pytest.approx(24.9384)

    def test_the_external_timestamp_is_epoch_milliseconds(self) -> None:
        fields = DigitrafficAdapter().extract(digitraffic_feature())
        assert fields.event_ts_ms == 1_796_184_930_000

    def test_the_ais_second_of_minute_field_is_never_used_as_an_event_time(self) -> None:
        """properties.timestamp is 0-59 seconds. Using it would place every position in 1970."""
        feature = digitraffic_feature()
        properties = dict(feature["properties"])  # type: ignore[arg-type]
        del properties["timestampExternal"]
        feature["properties"] = properties
        with pytest.raises(ValueError, match="second-of-minute"):
            DigitrafficAdapter().extract(feature)

    def test_a_bare_properties_block_from_mqtt_also_works(self) -> None:
        properties = dict(digitraffic_feature()["properties"])  # type: ignore[arg-type]
        properties |= {"lat": 60.1699, "lon": 24.9384}
        fields = DigitrafficAdapter().extract(properties)
        assert fields.mmsi == 230123456
        assert fields.lat == pytest.approx(60.1699)

    def test_draught_is_converted_from_decimetres_to_metres(self) -> None:
        feature = digitraffic_feature()
        feature["properties"] = dict(feature["properties"]) | {"draught": 125}  # type: ignore[arg-type]
        assert DigitrafficAdapter().extract(feature).draught == pytest.approx(12.5)

    def test_a_snapshot_yields_one_delivery_per_feature(self) -> None:
        document = {"type": "FeatureCollection", "features": [digitraffic_feature()] * 3}
        deliveries = list(DigitrafficAdapter().deliveries_from_snapshot(document, received_ts_ms=1))
        assert [delivery.sequence for delivery in deliveries] == [0, 1, 2]
        assert all(delivery.received_ts_ms == 1 for delivery in deliveries)

    def test_repeated_snapshot_rows_are_left_for_the_boundary_to_label(self) -> None:
        """Filtering duplicates here would hide them from the conservation count."""
        document = {"type": "FeatureCollection", "features": [digitraffic_feature()] * 2}
        boundary = IngestBoundary(extractors=build_extractors())
        outcomes = [
            boundary.offer(delivery)
            for delivery in DigitrafficAdapter().deliveries_from_snapshot(
                document, received_ts_ms=1_796_184_990_000
            )
        ]
        assert [outcome.disposition for outcome in outcomes] == [
            Disposition.ACCEPTED,
            Disposition.DUPLICATE,
        ]

    def test_a_changed_response_shape_fails_loudly(self) -> None:
        """An empty yield would look like an outage; a raise is honest."""
        with pytest.raises(ValueError, match="features"):
            list(DigitrafficAdapter().features({"type": "Something"}))


# -------------------------------------------------------------------------- Kystverket ----


def kystverket_message() -> dict[str, object]:
    """Return one Kystverket position report."""
    return {
        "messageType": "PositionReport",
        "mmsi": 257123456,
        "msgtime": "2026-12-02T04:15:30+00:00",
        "latitude": 70.6632,
        "longitude": 23.6819,
        "speedOverGround": 9.8,
        "courseOverGround": 48.1,
        "trueHeading": 49,
        "navigationalStatus": 0,
        "rateOfTurn": 2.0,
    }


class TestKystverket:
    def test_an_offset_bearing_timestamp_is_converted(self) -> None:
        fields = KystverketAdapter().extract(kystverket_message())
        assert iso(fields.event_ts_ms) == "2026-12-02T04:15:30.000Z"

    def test_a_zulu_timestamp_works_too(self) -> None:
        message = kystverket_message() | {"msgtime": "2026-12-02T04:15:30Z"}
        assert iso(KystverketAdapter().extract(message).event_ts_ms) == "2026-12-02T04:15:30.000Z"

    def test_a_non_utc_offset_is_converted_not_truncated(self) -> None:
        message = kystverket_message() | {"msgtime": "2026-12-02T06:15:30+02:00"}
        assert iso(KystverketAdapter().extract(message).event_ts_ms) == "2026-12-02T04:15:30.000Z"

    def test_spelled_out_field_names_map_correctly(self) -> None:
        fields = KystverketAdapter().extract(kystverket_message())
        assert fields.sog == pytest.approx(9.8)
        assert fields.cog == pytest.approx(48.1)
        assert fields.heading == 49
        assert fields.rot == pytest.approx(2.0)

    def test_the_string_message_type_becomes_a_numeric_code(self) -> None:
        assert KystverketAdapter().extract(kystverket_message()).message_type == 1
        static = kystverket_message() | {"messageType": "StaticData"}
        assert KystverketAdapter().extract(static).message_type == 5

    def test_a_non_vessel_message_is_refused(self) -> None:
        with pytest.raises(ValueError, match="not a vessel"):
            KystverketAdapter().extract(kystverket_message() | {"messageType": "SafetyMessage"})

    def test_a_missing_msgtime_is_refused(self) -> None:
        message = kystverket_message()
        del message["msgtime"]
        with pytest.raises(ValueError, match="msgtime"):
            KystverketAdapter().extract(message)

    def test_an_unparseable_eta_does_not_cost_a_valid_position(self) -> None:
        message = kystverket_message() | {"eta": "whenever"}
        assert KystverketAdapter().extract(message).eta_ts_ms is None


# --------------------------------------------------------------------------- aisstream ----


def aisstream_message() -> dict[str, object]:
    """Return one aisstream position report."""
    return {
        "MessageType": "PositionReport",
        "MetaData": {
            "MMSI": 636092345,
            "ShipName": "VOLGA NEFT",
            "latitude": 36.1408,
            "longitude": -5.3536,
            "time_utc": "2026-12-02 04:15:30.123456789 +0000 UTC",
        },
        "Message": {
            "PositionReport": {
                "UserID": 636092345,
                "Latitude": 36.1408,
                "Longitude": -5.3536,
                "Sog": 0.4,
                "Cog": 271.5,
                "TrueHeading": 511,
                "NavigationalStatus": 1,
                "RateOfTurn": 0,
                "Timestamp": 30,
            }
        },
    }


class TestAisstream:
    def test_the_go_time_rendering_is_parsed(self) -> None:
        """Nine fractional digits plus a trailing timezone word defeat fromisoformat."""
        assert iso(parse_aisstream_time("2026-12-02 04:15:30.123456789 +0000 UTC")) == (
            "2026-12-02T04:15:30.123Z"
        )

    def test_a_zulu_rendering_is_also_accepted(self) -> None:
        assert iso(parse_aisstream_time("2026-12-02T04:15:30Z")) == "2026-12-02T04:15:30.000Z"

    def test_a_non_utc_offset_is_converted(self) -> None:
        assert iso(parse_aisstream_time("2026-12-02 06:15:30.0 +0200 CEST")) == (
            "2026-12-02T04:15:30.000Z"
        )

    def test_an_unrecognised_time_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unrecognised"):
            parse_aisstream_time("yesterday")
        with pytest.raises(ValueError, match="missing"):
            parse_aisstream_time(None)

    def test_the_nested_body_is_read_under_its_own_type_name(self) -> None:
        fields = AisstreamAdapter().extract(aisstream_message())
        assert fields.mmsi == 636092345
        assert fields.sog == pytest.approx(0.4)
        assert fields.cog == pytest.approx(271.5)
        assert fields.nav_status == 1
        assert fields.vessel_name == "VOLGA NEFT"

    def test_the_heading_sentinel_is_mapped_to_none(self) -> None:
        assert AisstreamAdapter().extract(aisstream_message()).heading is None

    def test_a_disagreeing_mmsi_is_reported_not_silently_resolved(self) -> None:
        message = aisstream_message()
        body = dict(message["Message"])  # type: ignore[arg-type]
        report = dict(body["PositionReport"]) | {"UserID": 999999999}
        message["Message"] = {"PositionReport": report}
        with pytest.raises(ValueError, match="MMSI disagreement"):
            AisstreamAdapter().extract(message)

    def test_an_unsupported_message_type_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unsupported"):
            AisstreamAdapter().extract(aisstream_message() | {"MessageType": "AidsToNavigation"})

    def test_a_zero_imo_means_not_reported(self) -> None:
        message = aisstream_message()
        message["Message"] = {
            "PositionReport": dict(message["Message"]["PositionReport"]) | {"ImoNumber": 0}  # type: ignore[index]
        }
        assert AisstreamAdapter().extract(message).imo is None

    def test_the_subscription_frame_takes_the_key_as_an_argument(self) -> None:
        """Never read from the environment inside the adapter: it keeps keys out of this object."""
        frame = AisstreamAdapter().subscription_message("test-key", [[[35.0, -6.0], [37.0, -5.0]]])
        assert frame["APIKey"] == "test-key"
        assert frame["BoundingBoxes"] == [[[35.0, -6.0], [37.0, -5.0]]]
        assert "PositionReport" in frame["FilterMessageTypes"]


# ------------------------------------------------------------------------------ AISHub ----


def aishub_record() -> dict[str, object]:
    """Return one AISHub record."""
    return {
        "MMSI": 538001234,
        "TIME": "2026-12-02 04:15:30 GMT",
        "LONGITUDE": 51.5236,
        "LATITUDE": 25.2854,
        "COG": 142.5,
        "SOG": 13.2,
        "HEADING": 143,
        "ROT": 0,
        "NAVSTAT": 0,
        "IMO": 9412345,
        "NAME": "GULF STAR",
        "CALLSIGN": "V7AB2",
        "TYPE": 80,
        "DRAUGHT": 14.2,
        "DEST": "FUJAIRAH",
    }


class TestAishub:
    def test_a_gmt_timestamp_is_parsed(self) -> None:
        assert iso(parse_aishub_time("2026-12-02 04:15:30 GMT")) == "2026-12-02T04:15:30.000Z"

    def test_a_unix_seconds_timestamp_is_scaled_to_milliseconds(self) -> None:
        assert parse_aishub_time(1_796_184_930) == 1_796_184_930_000

    def test_a_missing_time_is_refused(self) -> None:
        with pytest.raises(ValueError, match="TIME"):
            parse_aishub_time("")

    def test_decimal_degree_coordinates_pass_through(self) -> None:
        assert decode_coordinate(51.5236, field="LONGITUDE") == pytest.approx(51.5236)
        assert decode_coordinate(-95.08, field="LONGITUDE") == pytest.approx(-95.08)

    def test_legacy_fixed_point_coordinates_are_decoded(self) -> None:
        """Values above 180 cannot be degrees, so they are 1/600000 minutes."""
        assert decode_coordinate(15_171_600, field="LONGITUDE") == pytest.approx(25.286, abs=1e-3)

    def test_a_blank_coordinate_is_none(self) -> None:
        assert decode_coordinate("", field="LATITUDE") is None
        assert decode_coordinate(None, field="LATITUDE") is None

    def test_a_full_record_maps_onto_canonical_fields(self) -> None:
        fields = AishubAdapter().extract(aishub_record())
        assert fields.mmsi == 538001234
        assert fields.lat == pytest.approx(25.2854)
        assert fields.sog == pytest.approx(13.2)
        assert fields.draught == pytest.approx(14.2)
        assert fields.destination == "FUJAIRAH"
        assert fields.imo == 9412345

    def test_tenths_encoding_is_detected_by_implausibility(self) -> None:
        record = aishub_record() | {"SOG": "132", "DRAUGHT": "142"}
        fields = AishubAdapter().extract(record)
        assert fields.sog == pytest.approx(13.2)
        assert fields.draught == pytest.approx(14.2)

    def test_a_plausible_integer_is_not_divided(self) -> None:
        record = aishub_record() | {"SOG": "13"}
        assert AishubAdapter().extract(record).sog == pytest.approx(13.0)

    def test_undefined_navigational_status_becomes_none(self) -> None:
        assert AishubAdapter().extract(aishub_record() | {"NAVSTAT": 15}).nav_status is None

    def test_a_zero_imo_means_not_reported(self) -> None:
        assert AishubAdapter().extract(aishub_record() | {"IMO": 0}).imo is None

    def test_records_are_read_from_the_two_element_response(self) -> None:
        document = [{"ERROR": False, "RECORDS": 1}, [aishub_record()]]
        assert len(AishubAdapter().records(document)) == 1

    def test_an_error_response_raises_rather_than_looking_like_a_quiet_sea(self) -> None:
        document = [{"ERROR": True, "ERROR_MESSAGE": "rate limit"}, []]
        with pytest.raises(ValueError, match="rate limit"):
            AishubAdapter().records(document)

    def test_an_unexpected_shape_raises(self) -> None:
        with pytest.raises(ValueError, match="unexpected"):
            AishubAdapter().records("not a response")


# ------------------------------------------------------------- end to end through ingest ----


class TestThroughTheBoundary:
    """Every adapter's output must survive the full ingest boundary."""

    @pytest.mark.parametrize(
        ("source", "payload"),
        [
            ("dma", None),
            ("marinecadastre", None),
            ("digitraffic", None),
            ("kystverket", None),
            ("aisstream", None),
            ("aishub", None),
        ],
    )
    def test_a_good_payload_is_accepted(self, source: str, payload: None) -> None:
        payloads = {
            "dma": dma_row(),
            "marinecadastre": mc_row(),
            "digitraffic": digitraffic_feature(),
            "kystverket": kystverket_message(),
            "aisstream": aisstream_message(),
            "aishub": aishub_record(),
        }
        adapter = ADAPTER_CLASSES[source]()
        event_ts = adapter.extract(payloads[source]).event_ts_ms
        delivery = adapter.deliver(payloads[source], received_ts_ms=event_ts + 60_000)
        boundary = IngestBoundary(extractors=build_extractors())
        outcome = boundary.offer(delivery)
        assert outcome.disposition is Disposition.ACCEPTED, outcome.record.failures
        assert outcome.envelope is not None
        assert outcome.envelope.source == source
        boundary.counter.assert_conserved(context=source)

    def test_every_source_produces_its_declared_provenance(self) -> None:
        payloads = {
            "dma": dma_row(),
            "digitraffic": digitraffic_feature(),
            "aisstream": aisstream_message(),
        }
        boundary = IngestBoundary(extractors=build_extractors())
        for source, payload in payloads.items():
            adapter = ADAPTER_CLASSES[source]()
            event_ts = adapter.extract(payload).event_ts_ms
            outcome = boundary.offer(adapter.deliver(payload, received_ts_ms=event_ts + 60_000))
            assert outcome.envelope is not None
            assert outcome.envelope.licence == adapter.registration.licence_id


# ------------------------------------------------------- generated feeds: chaos and demo ----

CANONICAL_PAYLOAD = {
    "mmsi": 219000001,
    "event_ts_ms": 1_796_169_600_000,
    "lat": 55.6761,
    "lon": 12.5683,
    "sog": 11.4,
    "cog": 183.2,
    "heading": 183,
    "rot": 0,
    "nav_status": 0,
    "imo": 9123453,
    "call_sign": "OZSV",
    "vessel_name": "NORDIC DAWN",
    "ship_type": 80,
    "flag": "DK",
    "draught": 12.5,
    "destination": "ROTTERDAM",
    "eta_ts_ms": 1_796_220_000_000,
    "message_type": 1,
}


class TestSynthetic:
    """The chaos and demo feeds (module 6).

    These are the only adapters whose payloads are already canonical, so the risk is the opposite
    of the other six: not mis-parsing a foreign format, but quietly helping. A generated payload
    must reach the boundary exactly as the generator wrote it, broken fields included.
    """

    def test_both_generated_feeds_declare_synthetic_fidelity(self) -> None:
        # Architecture rule 9: generated data is labelled at its source, not at the UI.
        for adapter in (ChaosAdapter(), DemoAdapter()):
            assert adapter.registration.fidelity is SourceFidelity.SYNTHETIC
            assert adapter.registration.licence_id == "tideline-synthetic"

    def test_they_are_deliberately_absent_from_the_source_registry(self) -> None:
        # A generated feed must not be selectable as a production data source, so it stays out of
        # ADAPTER_CLASSES; the chaos runner wires its extractor explicitly instead.
        assert "chaos" not in ADAPTER_CLASSES
        assert "demo" not in ADAPTER_CLASSES
        assert ChaosAdapter.source == "chaos"
        assert DemoAdapter.source == "demo"

    def test_extraction_is_literal(self) -> None:
        fields = ChaosAdapter().extract(CANONICAL_PAYLOAD)
        assert fields.mmsi == 219000001
        assert fields.event_ts_ms == 1_796_169_600_000
        assert fields.lat == 55.6761
        assert fields.lon == 12.5683
        assert fields.sog == 11.4
        assert fields.cog == 183.2
        assert fields.heading == 183
        assert fields.nav_status == 0
        assert fields.imo == 9123453
        assert fields.vessel_name == "NORDIC DAWN"
        assert fields.draught == 12.5
        assert fields.destination == "ROTTERDAM"
        assert fields.message_type == 1

    def test_absent_optional_fields_stay_absent(self) -> None:
        fields = ChaosAdapter().extract({"mmsi": 219000001, "event_ts_ms": 1_796_169_600_000})
        assert fields.lat is None
        assert fields.sog is None
        assert fields.imo is None
        assert fields.message_type is None

    def test_a_payload_with_no_mmsi_raises_rather_than_defaulting(self) -> None:
        # The boundary turns this into a parse quarantine with a cause. Defaulting the MMSI here
        # would destroy the evidence that a message was damaged.
        with pytest.raises(KeyError):
            ChaosAdapter().extract({"event_ts_ms": 1_796_169_600_000})
        with pytest.raises(KeyError):
            ChaosAdapter().extract({"mmsi": 219000001})

    @pytest.mark.parametrize(
        ("field", "value"),
        [("mmsi", "two-one-nine"), ("lat", 91.0), ("sog", 500.0), ("event_ts_ms", -1)],
    )
    def test_a_broken_field_is_passed_through_unrepaired(self, field: str, value: object) -> None:
        payload = {**CANONICAL_PAYLOAD, field: value}
        fields = ChaosAdapter().extract(payload)
        assert getattr(fields, field) == value

    def test_received_time_is_the_event_time(self) -> None:
        # Reading the wall clock would make every generated run non-reproducible and would mark a
        # whole replayed scenario DEFERRED.
        adapter = ChaosAdapter()
        assert adapter.received_ts_ms(1_796_169_600_000) == 1_796_169_600_000
        assert ChaosAdapter.historical is True
        assert ChaosAdapter.live is False

    def test_received_time_falls_back_to_the_clock_without_an_event_time(self) -> None:
        adapter = ChaosAdapter(clock=FixedClock(from_epoch_ms(1_700_000_000_000)))
        assert adapter.received_ts_ms() == 1_700_000_000_000

    def test_fetch_numbers_deliveries_in_order_and_alters_nothing(self) -> None:
        second = {**CANONICAL_PAYLOAD, "event_ts_ms": 1_796_169_660_000}
        deliveries = list(ChaosAdapter().fetch(iter([CANONICAL_PAYLOAD, second])))
        assert [delivery.sequence for delivery in deliveries] == [0, 1]
        assert [delivery.received_ts_ms for delivery in deliveries] == [
            1_796_169_600_000,
            1_796_169_660_000,
        ]
        assert deliveries[0].source == "chaos"
        assert deliveries[0].payload == CANONICAL_PAYLOAD

    def test_a_payload_with_no_event_time_still_yields_a_delivery(self) -> None:
        clock = FixedClock(from_epoch_ms(1_700_000_000_000))
        payload = {key: value for key, value in CANONICAL_PAYLOAD.items() if key != "event_ts_ms"}
        delivery = next(iter(ChaosAdapter(clock=clock).fetch(iter([payload]))))
        assert delivery.received_ts_ms == 1_700_000_000_000
        assert "event_ts_ms" not in delivery.payload

    def test_a_generated_payload_is_accepted_by_the_real_boundary(self) -> None:
        adapter = ChaosAdapter()
        boundary = IngestBoundary(extractors={"chaos": adapter})
        outcome = boundary.offer(next(iter(adapter.fetch(iter([CANONICAL_PAYLOAD])))))
        assert outcome.disposition is Disposition.ACCEPTED, outcome.record.failures
        assert outcome.envelope is not None
        assert outcome.envelope.source == "chaos"
        assert outcome.envelope.source_fidelity == str(SourceFidelity.SYNTHETIC)
        boundary.counter.assert_conserved(context="chaos")

    def test_a_damaged_generated_payload_is_quarantined_with_a_cause(self) -> None:
        adapter = ChaosAdapter()
        boundary = IngestBoundary(extractors={"chaos": adapter})
        broken = {**CANONICAL_PAYLOAD, "lat": 91.0}
        outcome = boundary.offer(next(iter(adapter.fetch(iter([broken])))))
        assert outcome.disposition is Disposition.QUARANTINED
        assert outcome.record.failures
        boundary.counter.assert_conserved(context="chaos")

    def test_a_delivery_from_an_unregistered_feed_is_rejected_on_policy(self) -> None:
        # s05 mis-routes deliveries to a feed nobody registered. No extractor exists for it, and
        # the boundary must answer POLICY_REJECTED rather than raise.
        adapter = ChaosAdapter()
        boundary = IngestBoundary(extractors={"chaos": adapter})
        delivery = replace(
            next(iter(adapter.fetch(iter([CANONICAL_PAYLOAD])))), source="rogue-feed"
        )
        outcome = boundary.offer(delivery)
        assert outcome.disposition is Disposition.POLICY_REJECTED
        boundary.counter.assert_conserved(context="rogue")
