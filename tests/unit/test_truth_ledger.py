"""Tests for the chaos truth ledger.

The ledger is the only thing the oracle is allowed to read, so two properties matter above all
others: it cannot be edited after the fact without that being detectable, and it refuses to hold
a record that contradicts itself. A ledger that failed either one could be made to agree with any
pipeline at all.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import T0_MS
from tideline.chaos.truth_ledger import (
    GENESIS_HASH,
    TRUTH_TABLES,
    BehaviourKind,
    TruthBehaviour,
    TruthDelivery,
    TruthFact,
    TruthLedger,
    TruthSource,
    TruthVessel,
    fact_identity,
)
from tideline.common.errors import ProofFailure
from tideline.common.timeutil import MS_PER_MINUTE

pytestmark = pytest.mark.unit

PARAMS = {"lateness_ms": 900_000, "hot_threshold_ms": 840_000}


def ledger() -> TruthLedger:
    """Return an empty ledger for scenario ``t01``."""
    return TruthLedger(scenario="t01", seed=7, params=dict(PARAMS))


def vessel(*, mmsi: int = 219000001, warmup: int = 2) -> TruthVessel:
    """Return a hull declaration."""
    return TruthVessel(
        vessel_key=f"mmsi:{mmsi}",
        mmsi=mmsi,
        tenant="alpha-bank",
        dark_gap_threshold_ms=7_200_000,
        warmup_facts=warmup,
    )


def fact(*, mmsi: int = 219000001, sequence: int = 0, minutes: float = 0.0) -> TruthFact:
    """Return a fact for a hull at *minutes* past the reference instant."""
    event_ts_ms = T0_MS + int(minutes * MS_PER_MINUTE)
    payload = {"mmsi": mmsi, "event_ts_ms": event_ts_ms, "lat": 55.0, "lon": 12.0}
    return TruthFact(
        fact_id=fact_identity(scenario="t01", mmsi=mmsi, sequence=sequence),
        scenario="t01",
        vessel_key=f"mmsi:{mmsi}",
        mmsi=mmsi,
        tenant="alpha-bank",
        sequence=sequence,
        event_ts_ms=event_ts_ms,
        behaviour=BehaviourKind.UNDERWAY,
        event_id=f"{sequence:032d}",
        payload_hash=f"{sequence:064d}",
        payload=payload,
        lat=55.0,
        lon=12.0,
    )


def delivery(record: TruthFact, *, seq: int, faults: tuple[str, ...] = ()) -> TruthDelivery:
    """Return the delivery of a fact at arrival position *seq*."""
    return TruthDelivery(
        delivery_seq=seq,
        fact_id=record.fact_id,
        delivery_id=f"delivery-{seq}",
        source="chaos",
        received_ts_ms=record.event_ts_ms + 45_000,
        copy_index=0,
        faults=faults,
        delivered_event_id=record.event_id,
        delivered_payload_hash=record.payload_hash,
        payload=record.payload,
    )


def populated(*, faults: tuple[str, ...] = ()) -> TruthLedger:
    """Return a ledger with one hull, three facts and three clean deliveries."""
    book = ledger()
    book.record_source(TruthSource(source="chaos", registered=True, fidelity="SYNTHETIC"))
    book.record_vessel(vessel())
    for index in range(3):
        item = fact(sequence=index, minutes=index)
        book.record_fact(item)
        book.record_delivery(delivery(item, seq=index, faults=faults if index == 2 else ()))
    return book


class TestRecording:
    """What the ledger accepts and what it refuses."""

    def test_an_empty_ledger_has_the_genesis_digest(self) -> None:
        assert ledger().chain_digest == GENESIS_HASH
        assert ledger().head is None

    def test_recording_grows_the_chain(self) -> None:
        book = populated()
        # one source + one vessel + three facts + three deliveries
        assert len(book) == 8
        assert book.verify() == 8

    def test_a_repeated_fact_id_is_refused(self) -> None:
        book = ledger()
        book.record_vessel(vessel())
        book.record_fact(fact())
        with pytest.raises(ProofFailure, match="recorded twice"):
            book.record_fact(fact())

    def test_a_delivery_for_an_unknown_fact_is_refused(self) -> None:
        book = ledger()
        book.record_vessel(vessel())
        with pytest.raises(ProofFailure, match="never recorded"):
            book.record_delivery(delivery(fact(), seq=0))

    def test_arrival_sequence_must_be_contiguous(self) -> None:
        book = ledger()
        book.record_vessel(vessel())
        item = fact()
        book.record_fact(item)
        with pytest.raises(ProofFailure, match="contiguous"):
            book.record_delivery(delivery(item, seq=4))

    def test_params_are_required_rather_than_defaulted(self) -> None:
        with pytest.raises(KeyError):
            ledger().param("dedup_window_ms")


class TestIntegrity:
    """A ledger that has been edited cannot pass verification."""

    def test_editing_a_payload_breaks_the_chain(self) -> None:
        book = populated()
        entries = book.entries()
        # Entry 2 is the first fact: source, vessel, fact, delivery, ... Reached into the private
        # chain the way a tamperer would, not through the API.
        assert entries[2]["payload"]["kind"] == "fact"
        book._chain[2]["payload"]["row"]["event_ts_ms"] = 1
        with pytest.raises(ProofFailure, match="altered"):
            book.verify()
        # The copy handed out earlier is untouched, so a caller cannot edit the ledger through it.
        assert entries[2]["payload"]["row"]["event_ts_ms"] != 1

    def test_deleting_an_entry_breaks_the_chain(self) -> None:
        book = populated()
        del book._chain[2]
        with pytest.raises(ProofFailure, match="altered"):
            book.verify()

    def test_relabelling_an_entry_breaks_the_chain(self) -> None:
        # The entry kind is inside the hashed payload on purpose: a delivery relabelled as a fact
        # would change every count derived from the ledger.
        book = populated()
        book._chain[2]["payload"]["kind"] = "delivery"
        with pytest.raises(ProofFailure, match="altered"):
            book.verify()

    def test_the_digest_changes_when_the_content_does(self) -> None:
        first = populated().digest()
        second = populated(faults=("LATE",)).digest()
        assert first != second


class TestConsistency:
    """The ledger checks its own story before anything is derived from it."""

    def test_a_clean_ledger_is_consistent(self) -> None:
        populated().assert_consistent()

    def test_a_dark_gap_with_facts_inside_it_is_refused(self) -> None:
        book = populated()
        book.record_behaviour(
            TruthBehaviour(
                behaviour_id="t01:219000001:0",
                scenario="t01",
                vessel_key="mmsi:219000001",
                mmsi=219000001,
                kind=BehaviourKind.DARK_GAP,
                from_ts_ms=T0_MS - MS_PER_MINUTE,
                to_ts_ms=T0_MS + 5 * MS_PER_MINUTE,
                expect_finding=True,
            )
        )
        with pytest.raises(ProofFailure, match="declares a dark gap"):
            book.assert_consistent()

    def test_an_outage_that_withheld_nothing_is_refused(self) -> None:
        book = populated()
        book.record_behaviour(
            TruthBehaviour(
                behaviour_id="t01:219000001:1",
                scenario="t01",
                vessel_key="mmsi:219000001",
                mmsi=219000001,
                kind=BehaviourKind.PROVIDER_OUTAGE,
                from_ts_ms=T0_MS + 600 * MS_PER_MINUTE,
                to_ts_ms=T0_MS + 700 * MS_PER_MINUTE,
                expect_finding=True,
            )
        )
        with pytest.raises(ProofFailure, match="no facts inside it"):
            book.assert_consistent()

    def test_a_faulted_warmup_fact_is_refused(self) -> None:
        # A hull is on MMSI probation until it has reported twice, so perturbing its first
        # positions would mean nothing about it could ever be detected.
        book = populated(faults=())
        book2 = ledger()
        book2.record_source(TruthSource(source="chaos", registered=True))
        book2.record_vessel(vessel(warmup=3))
        for index in range(3):
            item = fact(sequence=index, minutes=index)
            book2.record_fact(item)
            book2.record_delivery(delivery(item, seq=index, faults=("LATE",) if index else ()))
        with pytest.raises(ProofFailure, match="carries faults"):
            book2.assert_consistent()
        book.assert_consistent()

    def test_a_fact_for_an_undeclared_hull_is_refused(self) -> None:
        book = ledger()
        book.record_source(TruthSource(source="chaos", registered=True))
        book.record_fact(fact(mmsi=538000111, sequence=0))
        with pytest.raises(ProofFailure, match="unknown hull"):
            book.assert_consistent()


class TestTables:
    """What the oracle is handed."""

    def test_every_declared_table_is_present(self) -> None:
        tables = populated().tables()
        assert set(tables) == set(TRUTH_TABLES)

    def test_delivery_rows_flatten_the_fields_the_oracle_validates(self) -> None:
        row = populated().tables()["truth_deliveries"][0]
        for column in (
            "delivered_mmsi",
            "delivered_event_ts_ms",
            "delivered_lat",
            "delivered_lon",
            "delivered_imo",
            "delivered_nav_status",
            "delivered_message_type",
        ):
            assert column in row

    def test_a_withheld_fact_has_no_delivery(self) -> None:
        book = ledger()
        book.record_source(TruthSource(source="chaos", registered=True))
        book.record_vessel(vessel())
        kept, withheld = fact(sequence=0), fact(sequence=1, minutes=1)
        book.record_fact(kept)
        book.record_fact(withheld)
        book.record_delivery(delivery(kept, seq=0))
        assert book.dropped_fact_ids() == frozenset({withheld.fact_id})
        assert book.delivered_fact_ids() == frozenset({kept.fact_id})

    def test_facts_for_a_hull_come_back_in_event_order(self) -> None:
        book = ledger()
        book.record_vessel(vessel())
        for sequence, minutes in ((0, 5.0), (1, 1.0), (2, 3.0)):
            book.record_fact(fact(sequence=sequence, minutes=minutes))
        times = [item.event_ts_ms for item in book.facts_for("mmsi:219000001")]
        assert times == sorted(times)

    def test_params_are_rows_not_columns(self) -> None:
        rows = populated().tables()["truth_params"]
        assert {row["key"] for row in rows} == set(PARAMS)


class TestPersistence:
    """Writing a ledger out for later inspection."""

    def test_writing_produces_one_file_per_table_and_a_manifest(self, tmp_path: Path) -> None:
        book = populated()
        manifest = book.write(tmp_path / "truth")
        assert manifest.is_file()
        for name in TRUTH_TABLES:
            assert (tmp_path / "truth" / f"{name}.jsonl").is_file()
        assert (tmp_path / "truth" / "_chain.jsonl").is_file()

    def test_the_manifest_carries_the_chain_head(self, tmp_path: Path) -> None:
        import json

        book = populated()
        manifest = json.loads(book.write(tmp_path / "truth").read_text(encoding="utf-8"))
        assert manifest["head"] == book.chain_digest
        assert manifest["digest"] == book.digest()
        assert manifest["delivery_count"] == 3


class TestBehaviourKind:
    """The behaviour taxonomy."""

    @pytest.mark.parametrize(
        ("kind", "silent"),
        [
            (BehaviourKind.DARK_GAP, True),
            (BehaviourKind.PROVIDER_OUTAGE, True),
            (BehaviourKind.UNDERWAY, False),
            (BehaviourKind.MOORED, False),
            (BehaviourKind.LOITER, False),
        ],
    )
    def test_which_behaviours_produce_silence(self, kind: BehaviourKind, silent: bool) -> None:
        assert kind.produces_silence is silent

    def test_fact_identity_is_deterministic_and_scoped(self) -> None:
        first = fact_identity(scenario="s01", mmsi=1, sequence=0)
        assert first == fact_identity(scenario="s01", mmsi=1, sequence=0)
        assert first != fact_identity(scenario="s02", mmsi=1, sequence=0)
        assert first != fact_identity(scenario="s01", mmsi=2, sequence=0)
        assert first != fact_identity(scenario="s01", mmsi=1, sequence=1)
