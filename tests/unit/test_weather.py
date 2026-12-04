"""Module 9: marine weather as a suppression input (feature M5).

The headline claim, and the one every class here returns to: **unknown weather suppresses
nothing**. A store with no sample for a position must say so, and a verdict that is not KNOWN
must never report heavy weather, because a detector asks this question in order to decide whether
to stay quiet and a surveillance product that goes quiet on missing data has failed without
telling anybody.

The fetch test uses an httpx mock transport, so no test in this file opens a socket.
"""

from __future__ import annotations

import httpx
import pytest

from tideline.common.errors import AdapterError
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_HOUR, FixedClock, from_epoch_ms
from tideline.reference.geo import Point
from tideline.reference.weather import (
    HEAVY_WAVE_M,
    HEAVY_WIND_KN,
    MAX_AGE_MS,
    MAX_DISTANCE_KM,
    Confidence,
    MarineConditions,
    MarineWeather,
    WeatherVerdict,
    beaufort,
    fetch_conditions,
    parse_open_meteo,
    weather_from_rows,
)

pytestmark = pytest.mark.unit

#: 2026-01-01T12:00:00Z.
NOON_MS = 1_767_225_600_000 + 12 * MS_PER_HOUR

#: A position in the Skagerrak, where the Baltic feed has coverage.
AT_SEA = Point(lat=57.5, lon=10.5)
FAR_AWAY = Point(lat=1.5, lon=103.5)


def sample(
    *,
    point: Point = AT_SEA,
    ts_ms: int = NOON_MS,
    wind_kn: float | None = 12.0,
    wave_m: float | None = 1.2,
) -> MarineConditions:
    """One model sample."""
    return MarineConditions(
        lat=point.lat,
        lon=point.lon,
        ts_ms=ts_ms,
        wind_kn=wind_kn,
        wave_m=wave_m,
        source="open_meteo",
        licence="cc-by-4.0",
    )


class TestBeaufort:
    """Wind speed as a force, because that is how a report reads."""

    @pytest.mark.parametrize(
        ("knots", "force"),
        [(0.0, 0), (0.9, 0), (3.0, 1), (10.0, 3), (20.0, 5), (34.0, 8), (50.0, 10), (70.0, 12)],
    )
    def test_the_scale_boundaries_are_right(self, knots: float, force: int) -> None:
        assert beaufort(knots) == force

    def test_an_unknown_wind_has_no_force(self) -> None:
        assert beaufort(None) is None
        assert beaufort(-1.0) is None


class TestConditions:
    """One sample.""" ""

    def test_heavy_weather_is_either_wind_or_sea(self) -> None:
        assert sample(wind_kn=HEAVY_WIND_KN, wave_m=0.5).is_heavy
        assert sample(wind_kn=5.0, wave_m=HEAVY_WAVE_M).is_heavy
        assert not sample(wind_kn=HEAVY_WIND_KN - 1, wave_m=HEAVY_WAVE_M - 0.1).is_heavy

    def test_a_sample_with_no_measurement_is_empty(self) -> None:
        assert sample(wind_kn=None, wave_m=None).is_empty
        assert not sample(wind_kn=None, wave_m=2.0).is_empty

    def test_a_sample_with_no_measurement_is_not_calm(self) -> None:
        # Absent is not zero. A zero would read as a flat calm and could suppress a finding.
        assert not sample(wind_kn=None, wave_m=None).is_heavy

    def test_a_row_carries_its_provenance_and_its_cell(self) -> None:
        row = sample().to_row()
        assert row["source"] == "open_meteo"
        assert row["licence"] == "cc-by-4.0"
        assert row["beaufort"] == 4
        assert len(row["cell"]) > 0
        assert row["ts"].startswith("2026-01-01T12:00")


class TestLookup:
    """Finding the sample that is about this position and this moment."""

    def test_a_sample_at_the_position_and_hour_is_known(self) -> None:
        verdict = MarineWeather([sample()]).assessment(AT_SEA, NOON_MS)
        assert verdict.confidence is Confidence.KNOWN
        assert verdict.is_known
        assert verdict.distance_km == pytest.approx(0.0, abs=0.01)

    def test_a_sample_a_few_kilometres_away_is_still_about_this_position(self) -> None:
        verdict = MarineWeather([sample()]).assessment(Point(lat=57.55, lon=10.55), NOON_MS)
        assert verdict.is_known
        assert verdict.distance_km is not None
        assert verdict.distance_km < 10.0

    def test_a_sample_from_the_other_side_of_the_world_is_not_used(self) -> None:
        verdict = MarineWeather([sample()]).assessment(FAR_AWAY, NOON_MS)
        assert verdict.confidence is Confidence.UNKNOWN
        assert verdict.conditions is None

    def test_a_sample_too_old_is_reported_as_stale_and_not_relied_on(self) -> None:
        verdict = MarineWeather([sample(wind_kn=45.0, wave_m=6.0)]).assessment(
            AT_SEA, NOON_MS + MAX_AGE_MS + MS_PER_HOUR
        )
        assert verdict.confidence is Confidence.STALE
        assert verdict.conditions is not None
        assert not verdict.is_heavy
        assert not verdict.may_suppress

    def test_an_empty_store_knows_nothing(self) -> None:
        verdict = MarineWeather().assessment(AT_SEA, NOON_MS)
        assert verdict.confidence is Confidence.UNKNOWN
        assert not verdict.is_known
        assert "no sample" in verdict.explain()

    def test_the_closest_sample_wins_and_the_answer_does_not_depend_on_order(self) -> None:
        near = sample(point=Point(lat=57.51, lon=10.51), wind_kn=10.0)
        far = sample(point=Point(lat=57.80, lon=10.90), wind_kn=40.0)
        forwards = MarineWeather([near, far]).assessment(AT_SEA, NOON_MS)
        backwards = MarineWeather([far, near]).assessment(AT_SEA, NOON_MS)
        assert forwards.to_row() == backwards.to_row()
        assert forwards.conditions is not None
        assert forwards.conditions.wind_kn == 10.0

    def test_the_limits_are_the_caller_s_to_tighten(self) -> None:
        # A detector working a crowded strait may want a tighter grid than the default.
        store = MarineWeather([sample()])
        nearby = Point(lat=57.55, lon=10.55)
        assert store.assessment(nearby, NOON_MS).confidence is Confidence.KNOWN
        # Nothing within four times a 1 km limit, so the honest answer is that nothing is known.
        assert store.assessment(nearby, NOON_MS, max_distance_km=1.0).confidence is (
            Confidence.UNKNOWN
        )
        assert (
            store.assessment(AT_SEA, NOON_MS + 2 * MS_PER_HOUR, max_age_ms=MS_PER_HOUR).confidence
            is Confidence.STALE
        )
        assert MAX_DISTANCE_KM > 1.0

    def test_samples_come_out_in_a_deterministic_order(self) -> None:
        first = sample(ts_ms=NOON_MS)
        second = sample(ts_ms=NOON_MS + MS_PER_HOUR)
        assert MarineWeather([first, second]).to_rows() == MarineWeather([second, first]).to_rows()
        assert len(MarineWeather([first, second])) == 2


class TestSuppression:
    """What a detector is allowed to do with the answer."""

    def test_established_heavy_weather_may_suppress(self) -> None:
        verdict = MarineWeather([sample(wind_kn=40.0, wave_m=5.0)]).assessment(AT_SEA, NOON_MS)
        assert verdict.is_heavy
        assert verdict.may_suppress
        assert "40 kn" in verdict.explain()

    def test_calm_known_weather_does_not_suppress(self) -> None:
        verdict = MarineWeather([sample()]).assessment(AT_SEA, NOON_MS)
        assert verdict.is_known
        assert not verdict.may_suppress

    def test_unknown_weather_never_suppresses(self) -> None:
        # The rule the module exists to enforce.
        assert not MarineWeather().assessment(AT_SEA, NOON_MS).may_suppress

    def test_only_a_known_verdict_may_ever_suppress(self) -> None:
        for confidence in Confidence:
            verdict = WeatherVerdict(
                confidence=confidence, conditions=sample(wind_kn=60.0, wave_m=9.0)
            )
            assert verdict.may_suppress is (confidence is Confidence.KNOWN)

    def test_a_verdict_is_explainable_even_when_nothing_was_known(self) -> None:
        row = MarineWeather().assessment(AT_SEA, NOON_MS).to_row()
        assert row["confidence"] == "UNKNOWN"
        assert row["heavy"] is False
        assert row["conditions"] is None
        assert row["explanation"]


class TestParsing:
    """Reading Open-Meteo's response."""

    PAYLOAD = {
        "latitude": 57.5,
        "longitude": 10.5,
        "hourly": {
            "time": ["2026-01-01T12:00", "2026-01-01T13:00", "2026-01-01T14:00"],
            "wave_height": [1.2, 4.5, None],
            "swell_wave_height": [0.8, 2.1, None],
            "wind_speed_10m": [12.0, 38.0, None],
            "wind_gusts_10m": [18.0, 51.0, None],
        },
    }

    def test_the_hourly_arrays_become_samples(self) -> None:
        samples = parse_open_meteo(self.PAYLOAD)
        assert len(samples) == 3
        assert samples[0].ts_ms == NOON_MS
        assert samples[1].wind_kn == 38.0
        assert samples[1].is_heavy

    def test_a_missing_value_stays_missing(self) -> None:
        last = parse_open_meteo(self.PAYLOAD)[2]
        assert last.wind_kn is None
        assert last.wave_m is None
        assert last.is_empty

    def test_parsed_samples_carry_the_source_s_licence(self) -> None:
        first = parse_open_meteo(self.PAYLOAD)[0]
        assert first.source == "open_meteo"
        assert first.licence == "cc-by-4.0"
        assert first.source_fidelity is SourceFidelity.OFFICIAL_REGISTER

    def test_a_response_without_an_hourly_block_is_refused(self) -> None:
        with pytest.raises(AdapterError):
            parse_open_meteo({"latitude": 1.0, "longitude": 2.0})

    def test_a_response_without_a_position_is_refused(self) -> None:
        with pytest.raises(AdapterError):
            parse_open_meteo({"hourly": {"time": ["2026-01-01T12:00"]}})

    def test_rows_round_trip_through_storage(self) -> None:
        store = MarineWeather(parse_open_meteo(self.PAYLOAD))
        rebuilt = weather_from_rows(store.to_rows())
        assert rebuilt.to_rows() == store.to_rows()


class TestFetching:
    """The one function that opens a connection, exercised without one."""

    def test_a_forecast_is_fetched_parsed_and_asked_for_in_knots(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(dict(request.url.params))
            return httpx.Response(200, json=TestParsing.PAYLOAD)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        samples = fetch_conditions(
            AT_SEA, client=client, clock=FixedClock(from_epoch_ms(NOON_MS)), hours=3
        )
        assert len(samples) == 3
        assert seen["wind_speed_unit"] == "kn"
        assert seen["timezone"] == "UTC"
        assert seen["latitude"].startswith("57.5")

    def test_a_service_that_fails_raises_rather_than_inventing_calm_weather(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="unavailable")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(AdapterError):
            fetch_conditions(AT_SEA, client=client)

    def test_a_response_that_is_not_json_raises(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not json")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(AdapterError):
            fetch_conditions(AT_SEA, client=client)
