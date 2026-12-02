"""Property tests for the identity and digest functions (architecture rules 4 and 5).

These are the functions the three-pillar proof rests on, so they are tested as *properties* over
generated input rather than on a handful of examples.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from tideline.common.hashing import (
    EVENT_ID_LENGTH,
    MISSING,
    alert_id,
    canonical_json,
    event_id,
    hash_chain,
    multiset_digest,
    payload_hash,
    quantise,
    stable_key,
    verify_hash_chain,
)

pytestmark = pytest.mark.property

# AIS-plausible value ranges.
latitudes = st.floats(min_value=-90, max_value=90, allow_nan=False, allow_infinity=False)
longitudes = st.floats(min_value=-180, max_value=180, allow_nan=False, allow_infinity=False)
speeds = st.floats(min_value=0, max_value=102.2, allow_nan=False, allow_infinity=False)
courses = st.floats(min_value=0, max_value=359.9, allow_nan=False, allow_infinity=False)
mmsis = st.integers(min_value=1, max_value=999_999_999)
timestamps = st.integers(min_value=946_684_800_000, max_value=4_102_444_800_000)
sources = st.sampled_from(["dma", "digitraffic", "kystverket", "marinecadastre", "chaos"])

json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**12), max_value=10**12),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(max_size=40),
)
json_mappings = st.dictionaries(st.text(min_size=1, max_size=12), json_scalars, max_size=8)


class TestQuantise:
    """Fixed-point quantisation must be exact, half-up, and engine independent."""

    @given(st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False))
    def test_result_is_always_an_integer(self, value: float) -> None:
        assert isinstance(quantise(value, 100_000), int)

    @given(st.integers(min_value=-(10**9), max_value=10**9))
    def test_integers_scale_exactly(self, value: int) -> None:
        assert quantise(value, 10) == value * 10

    def test_half_rounds_away_from_zero_not_to_even(self) -> None:
        """Python's round() is banker's rounding; Spark and DuckDB are half-up. We match them."""
        assert quantise(0.5, 1) == 1
        assert quantise(1.5, 1) == 2
        assert quantise(2.5, 1) == 3
        assert quantise(-0.5, 1) == -1
        assert quantise(-2.5, 1) == -3

    @given(latitudes)
    def test_quantisation_is_monotone(self, value: float) -> None:
        assume(value < 89.9)
        assert quantise(value, 100_000) <= quantise(value + 0.001, 100_000)

    @given(latitudes)
    def test_decimal_and_float_inputs_agree(self, value: float) -> None:
        assert quantise(value, 100_000) == quantise(Decimal(str(value)), 100_000)

    def test_a_non_positive_scale_is_refused(self) -> None:
        with pytest.raises(ValueError, match="positive"):
            quantise(1.0, 0)


class TestCanonicalJson:
    @given(json_mappings)
    def test_key_order_does_not_change_the_hash(self, payload: dict[str, object]) -> None:
        reversed_payload = dict(reversed(list(payload.items())))
        assert payload_hash(payload) == payload_hash(reversed_payload)

    @given(json_mappings)
    def test_explicit_nulls_and_absence_hash_the_same(self, payload: dict[str, object]) -> None:
        """Two receivers, one sparse and one explicit, must not look like an ID_COLLISION."""
        with_nulls = {**payload, "extra": None}
        assert payload_hash(payload) == payload_hash(with_nulls)

    @given(json_mappings)
    def test_canonical_json_has_no_insignificant_whitespace(
        self, payload: dict[str, object]
    ) -> None:
        rendered = canonical_json(payload)
        assert b": " not in rendered
        assert b", " not in rendered

    @given(json_mappings, json_mappings)
    def test_different_content_hashes_differently(
        self, left: dict[str, object], right: dict[str, object]
    ) -> None:
        stripped_left = {k: v for k, v in left.items() if v is not None}
        stripped_right = {k: v for k, v in right.items() if v is not None}
        assume(stripped_left != stripped_right)
        assert payload_hash(left) != payload_hash(right)

    @given(json_mappings)
    def test_hash_is_64_hex_characters(self, payload: dict[str, object]) -> None:
        digest = payload_hash(payload)
        assert len(digest) == 64
        int(digest, 16)


class TestEventId:
    @given(sources, mmsis, timestamps, latitudes, longitudes, speeds, courses)
    @settings(max_examples=200)
    def test_identity_is_deterministic(
        self,
        source: str,
        mmsi: int,
        event_ts_ms: int,
        lat: float,
        lon: float,
        sog: float,
        cog: float,
    ) -> None:
        first = event_id(
            source=source, mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon, sog=sog, cog=cog
        )
        second = event_id(
            source=source, mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon, sog=sog, cog=cog
        )
        assert first == second
        assert len(first) == EVENT_ID_LENGTH

    @given(sources, mmsis, timestamps, latitudes, longitudes)
    def test_identity_is_32_lowercase_hex(
        self, source: str, mmsi: int, event_ts_ms: int, lat: float, lon: float
    ) -> None:
        value = event_id(source=source, mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon)
        assert value == value.lower()
        int(value, 16)

    @given(mmsis, mmsis, timestamps, latitudes, longitudes)
    def test_different_vessels_get_different_ids(
        self, left: int, right: int, event_ts_ms: int, lat: float, lon: float
    ) -> None:
        assume(left != right)
        assert event_id(
            source="dma", mmsi=left, event_ts_ms=event_ts_ms, lat=lat, lon=lon
        ) != event_id(source="dma", mmsi=right, event_ts_ms=event_ts_ms, lat=lat, lon=lon)

    @given(mmsis, timestamps, latitudes, longitudes, st.text(min_size=1, max_size=20))
    def test_the_receiver_cannot_influence_identity(
        self, mmsi: int, event_ts_ms: int, lat: float, lon: float, _receiver: str
    ) -> None:
        """Architecture rule 4: the receiver is not an input, so it cannot be one."""
        import inspect

        assert "receiver" not in inspect.signature(event_id).parameters

    @given(mmsis, timestamps, latitudes, longitudes)
    def test_missing_and_zero_speed_are_distinguishable(
        self, mmsi: int, event_ts_ms: int, lat: float, lon: float
    ) -> None:
        """A moored vessel reporting 0.0 kn is not the same event as one reporting nothing."""
        absent = event_id(
            source="dma", mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon, sog=None
        )
        zero = event_id(source="dma", mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon, sog=0.0)
        assert absent != zero

    def test_the_missing_token_is_not_a_number(self) -> None:
        assert MISSING == "NA"

    @given(mmsis, timestamps, latitudes, longitudes, speeds, courses)
    def test_sub_quantisation_jitter_is_the_same_event(
        self,
        mmsi: int,
        event_ts_ms: int,
        lat: float,
        lon: float,
        sog: float,
        cog: float,
    ) -> None:
        """1e-5 degrees is the declared precision; anything finer is noise, not a new position."""
        base = event_id(
            source="dma", mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon, sog=sog, cog=cog
        )
        quantised_lat = quantise(lat, 100_000) / 100_000
        nudged = event_id(
            source="dma",
            mmsi=mmsi,
            event_ts_ms=event_ts_ms,
            lat=quantised_lat,
            lon=lon,
            sog=sog,
            cog=cog,
        )
        assert base == nudged

    @given(sources, sources, mmsis, timestamps, latitudes, longitudes)
    def test_the_same_transmission_from_two_feeds_is_two_events(
        self,
        left: str,
        right: str,
        mmsi: int,
        event_ts_ms: int,
        lat: float,
        lon: float,
    ) -> None:
        """Source is part of identity: provenance must never be collapsed away."""
        assume(left != right)
        assert event_id(
            source=left, mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon
        ) != event_id(source=right, mmsi=mmsi, event_ts_ms=event_ts_ms, lat=lat, lon=lon)


class TestAlertId:
    @given(
        st.text(min_size=1, max_size=20),
        st.text(min_size=1, max_size=40),
        st.text(min_size=1, max_size=10),
    )
    def test_alert_identity_is_deterministic(
        self, vessel: str, window: str, rule_version: str
    ) -> None:
        first = alert_id(vessel=vessel, event_window=window, rule_version=rule_version)
        second = alert_id(vessel=vessel, event_window=window, rule_version=rule_version)
        assert first == second
        assert len(first) == 64

    @given(st.text(min_size=1, max_size=20), st.text(min_size=1, max_size=40))
    def test_a_rule_upgrade_produces_a_new_alert_id(self, vessel: str, window: str) -> None:
        """Feature K6: replaying with rule_version N+1 must not overwrite the old alert."""
        assert alert_id(vessel=vessel, event_window=window, rule_version="1") != alert_id(
            vessel=vessel, event_window=window, rule_version="2"
        )

    @given(
        st.text(min_size=1, max_size=20),
        st.text(min_size=1, max_size=40),
        st.text(min_size=1, max_size=10),
    )
    def test_replay_is_idempotent(self, vessel: str, window: str, rule_version: str) -> None:
        """Architecture rule 5: the same traffic replayed yields the same alert id."""
        ids = {
            alert_id(vessel=vessel, event_window=window, rule_version=rule_version)
            for _ in range(5)
        }
        assert len(ids) == 1


class TestMultisetDigest:
    """Pillar 2 needs a digest that ignores order but counts multiplicity."""

    @given(st.lists(st.text(max_size=12), max_size=20))
    def test_order_does_not_matter(self, items: list[str]) -> None:
        assert multiset_digest(items) == multiset_digest(list(reversed(items)))

    @given(st.lists(st.text(max_size=12), max_size=20))
    def test_sorting_does_not_matter(self, items: list[str]) -> None:
        assert multiset_digest(items) == multiset_digest(sorted(items))

    @given(st.lists(st.text(max_size=12), min_size=1, max_size=20))
    def test_a_duplicate_effect_changes_the_digest(self, items: list[str]) -> None:
        """This is the whole test: emitting an alert twice must be detectable."""
        assert multiset_digest(items) != multiset_digest([*items, items[0]])

    @given(st.lists(st.text(max_size=12), min_size=1, max_size=20))
    def test_a_lost_effect_changes_the_digest(self, items: list[str]) -> None:
        assert multiset_digest(items) != multiset_digest(items[:-1])

    def test_concatenation_cannot_collide_with_separate_items(self) -> None:
        assert multiset_digest(["ab"]) != multiset_digest(["a", "b"])

    def test_empty_is_stable_and_distinct(self) -> None:
        assert multiset_digest([]) == multiset_digest([])
        assert multiset_digest([]) != multiset_digest([""])


class TestStableKey:
    @given(st.lists(st.one_of(st.text(max_size=10), st.integers(), st.none()), max_size=6))
    def test_stable_key_is_deterministic_and_32_hex(self, parts: list[object]) -> None:
        first = stable_key(*parts)
        assert first == stable_key(*parts)
        assert len(first) == 32
        int(first, 16)


class TestHashChain:
    @given(st.lists(json_mappings, min_size=1, max_size=12))
    def test_a_well_formed_chain_verifies(self, payloads: list[dict[str, object]]) -> None:
        rows: list[dict[str, object]] = []
        previous: str | None = None
        for payload in payloads:
            row_hash = hash_chain(previous, payload)
            rows.append({"prev_hash": previous, "row_hash": row_hash, "payload": payload})
            previous = row_hash
        assert verify_hash_chain(rows) == len(payloads)

    @given(st.lists(json_mappings, min_size=2, max_size=8))
    def test_altering_a_row_is_detected(self, payloads: list[dict[str, object]]) -> None:
        rows: list[dict[str, object]] = []
        previous: str | None = None
        for payload in payloads:
            row_hash = hash_chain(previous, payload)
            rows.append({"prev_hash": previous, "row_hash": row_hash, "payload": payload})
            previous = row_hash
        rows[1]["payload"] = {"tampered": True}
        with pytest.raises(ValueError, match="row_hash does not match"):
            verify_hash_chain(rows)

    @given(st.lists(json_mappings, min_size=3, max_size=8))
    def test_deleting_a_row_is_detected(self, payloads: list[dict[str, object]]) -> None:
        rows: list[dict[str, object]] = []
        previous: str | None = None
        for payload in payloads:
            row_hash = hash_chain(previous, payload)
            rows.append({"prev_hash": previous, "row_hash": row_hash, "payload": payload})
            previous = row_hash
        del rows[1]
        with pytest.raises(ValueError, match="claims prev_hash"):
            verify_hash_chain(rows)

    def test_a_row_without_a_payload_is_refused(self) -> None:
        with pytest.raises(ValueError, match="no payload"):
            verify_hash_chain([{"prev_hash": None, "row_hash": "x"}])
