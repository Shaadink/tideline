"""Publishing ingest outcomes to the stream: routing, partitioning and idempotence.

Three things are proved here, because all three are load-bearing for the three-pillar proof:

* **every** disposition reaches the audit topic, since pillar 1 reconciles those counts and a
  decision that never left the process cannot be reconciled;
* the partition key is the MMSI as reported, so per-vessel ordering and the event-time timers hold;
* the Kafka configuration that makes delivery exactly-once-ish is fixed, not tunable, and a failed
  delivery cannot be flushed away quietly.
"""

from __future__ import annotations

from typing import Any

import orjson
import pytest

from tests.factories import T0_MS, ais_payload, delivery, extractors
from tideline.common.config import Settings, get_settings
from tideline.common.hashing import payload_hash
from tideline.ingest.contracts import QuarantineCause
from tideline.ingest.dispositions import Disposition, DispositionRecord, Lane
from tideline.ingest.producer import (
    MAX_MESSAGE_BYTES,
    AisPublisher,
    InMemorySink,
    KafkaSink,
    Message,
    ProducerError,
)
from tideline.ingest.validate import IngestBoundary, IngestOutcome


@pytest.fixture
def settings() -> Settings:
    """The hermetic test settings."""
    return get_settings()


@pytest.fixture
def boundary() -> IngestBoundary:
    """A fresh ingest boundary with passthrough extractors."""
    return IngestBoundary(extractors=extractors())


@pytest.fixture
def sink() -> InMemorySink:
    """A fresh in-memory sink."""
    return InMemorySink()


@pytest.fixture
def publisher(sink: InMemorySink, settings: Settings) -> AisPublisher:
    """A publisher writing to the in-memory sink."""
    return AisPublisher(sink, settings)


def quarantine_record(**overrides: Any) -> DispositionRecord:
    """Return a quarantine disposition record with overridable fields."""
    values: dict[str, Any] = {
        "delivery_id": "d" * 32,
        "event_id": None,
        "payload_hash": "p" * 64,
        "disposition": Disposition.QUARANTINED,
        "lane": Lane.NONE,
        "source": "dma",
        "received_ts_ms": T0_MS + 60_000,
        "event_ts_ms": T0_MS,
        "cause": QuarantineCause.RANGE,
    }
    values.update(overrides)
    return DispositionRecord(**values)


class TestMessage:
    """Encoding and digests."""

    def test_the_encoding_is_key_order_independent(self) -> None:
        # Byte-identical republishes are what make the pillar 2 replay comparison meaningful.
        first = Message("t", "k", {"b": 2, "a": 1})
        second = Message("t", "k", {"a": 1, "b": 2})
        assert first.encode() == second.encode()
        assert first.value_digest == second.value_digest

    def test_the_encoding_is_valid_json(self) -> None:
        message = Message("t", "k", {"mmsi": 219000001, "lat": 55.1})
        assert orjson.loads(message.encode()) == {"mmsi": 219000001, "lat": 55.1}

    def test_the_digest_is_the_canonical_payload_hash(self) -> None:
        value = {"mmsi": 219000001, "sog": 11.4}
        assert Message("t", "k", value).value_digest == payload_hash(value)

    def test_headers_default_to_empty(self) -> None:
        assert Message("t", "k", {}).headers == {}


class TestInMemorySink:
    """The sink the pure-Python driver genuinely uses."""

    def test_messages_are_kept_in_order(self, sink: InMemorySink) -> None:
        for index in range(3):
            sink.send(Message("topic.a", str(index), {"n": index}))
        assert [message.key for message in sink.messages] == ["0", "1", "2"]

    def test_by_topic_and_keys_for_filter(self, sink: InMemorySink) -> None:
        sink.send(Message("topic.a", "k1", {"n": 1}))
        sink.send(Message("topic.b", "k2", {"n": 2}))
        sink.send(Message("topic.a", "k3", {"n": 3}))
        assert [message.key for message in sink.by_topic("topic.a")] == ["k1", "k3"]
        assert sink.keys_for("topic.b") == ["k2"]

    def test_clear_forgets_everything(self, sink: InMemorySink) -> None:
        sink.send(Message("topic.a", "k", {"n": 1}))
        sink.clear()
        assert sink.messages == ()

    def test_nothing_is_ever_pending(self, sink: InMemorySink) -> None:
        assert sink.flush() == 0

    def test_an_oversized_message_is_refused(self, sink: InMemorySink) -> None:
        # The broker would reject it, so a test must not be allowed to pass on it.
        with pytest.raises(ProducerError, match="size limit") as caught:
            sink.send(Message("topic.a", "k", {"blob": "x" * (MAX_MESSAGE_BYTES + 100)}))
        assert caught.value.context["limit_bytes"] == MAX_MESSAGE_BYTES
        assert sink.messages == ()


class TestRouting:
    """One disposition in, the right topics out."""

    def test_an_accepted_delivery_goes_to_raw_and_audit(
        self,
        publisher: AisPublisher,
        sink: InMemorySink,
        boundary: IngestBoundary,
        settings: Settings,
    ) -> None:
        outcome = boundary.offer(delivery())
        assert outcome.disposition is Disposition.ACCEPTED
        sent = publisher.publish(outcome)
        assert [message.topic for message in sent] == [
            settings.topic_ais_raw,
            settings.topic_audit,
        ]
        assert len(sink.messages) == 2

    def test_a_deferred_delivery_goes_to_the_deferred_topic(
        self, publisher: AisPublisher, boundary: IngestBoundary, settings: Settings
    ) -> None:
        outcome = boundary.offer(delivery(delay_minutes=20.0))
        assert outcome.disposition is Disposition.DEFERRED
        assert [message.topic for message in publisher.publish(outcome)] == [
            settings.topic_ais_deferred,
            settings.topic_audit,
        ]

    def test_a_quarantined_delivery_goes_to_the_quarantine_topic(
        self, publisher: AisPublisher, boundary: IngestBoundary, settings: Settings
    ) -> None:
        outcome = boundary.offer(delivery(payload=ais_payload(lat=120.0)))
        assert outcome.disposition is Disposition.QUARANTINED
        assert [message.topic for message in publisher.publish(outcome)] == [
            settings.topic_ais_quarantine,
            settings.topic_audit,
        ]

    def test_an_identity_collision_still_produces_a_fact(
        self, publisher: AisPublisher, boundary: IngestBoundary, settings: Settings
    ) -> None:
        # Same identity inputs, a different non-identity field: both payloads are kept, because
        # discarding one would lose the evidence that the clash happened.
        first = ais_payload(heading=180)
        second = ais_payload(heading=200)
        boundary.offer(delivery(payload=first))
        outcome = boundary.offer(delivery(payload=second))
        assert outcome.disposition is Disposition.ID_COLLISION
        assert [message.topic for message in publisher.publish(outcome)] == [
            settings.topic_ais_raw,
            settings.topic_audit,
        ]

    def test_a_duplicate_reaches_the_audit_topic_only(
        self, publisher: AisPublisher, boundary: IngestBoundary, settings: Settings
    ) -> None:
        payload = ais_payload()
        boundary.offer(delivery(payload=payload))
        outcome = boundary.offer(delivery(payload=payload))
        assert outcome.disposition is Disposition.DUPLICATE
        sent = publisher.publish(outcome)
        assert [message.topic for message in sent] == [settings.topic_audit]

    def test_a_policy_rejection_reaches_the_audit_topic_only(
        self, publisher: AisPublisher, boundary: IngestBoundary, settings: Settings
    ) -> None:
        outcome = boundary.offer(delivery(source="unregistered-feed"))
        assert outcome.disposition is Disposition.POLICY_REJECTED
        assert [message.topic for message in publisher.publish(outcome)] == [settings.topic_audit]

    @pytest.mark.parametrize("disposition", list(Disposition))
    def test_every_disposition_reaches_the_audit_topic(
        self,
        publisher: AisPublisher,
        sink: InMemorySink,
        settings: Settings,
        disposition: Disposition,
    ) -> None:
        # Pillar 1 reconciles the audit topic against the counter, so this must hold for all six
        # dispositions and not only for the ones the happy path produces.
        record = quarantine_record(
            disposition=disposition,
            lane=Lane.HOT if disposition is Disposition.ACCEPTED else Lane.NONE,
            cause=QuarantineCause.RANGE if disposition is Disposition.QUARANTINED else None,
            policy="source_registration" if disposition is Disposition.POLICY_REJECTED else None,
            conflicts_with="e" * 32 if disposition is Disposition.ID_COLLISION else None,
        )
        publisher.publish(IngestOutcome(record=record))
        audit = sink.by_topic(settings.topic_audit)
        assert len(audit) == 1
        assert audit[0].headers["kind"] == "disposition"
        assert audit[0].value["disposition"] == str(disposition)

    def test_an_unknown_disposition_has_no_data_topic(self, publisher: AisPublisher) -> None:
        assert publisher.topic_for(Disposition.DUPLICATE) is None
        assert publisher.topic_for(Disposition.POLICY_REJECTED) is None

    def test_the_data_message_carries_the_bronze_row(
        self, publisher: AisPublisher, boundary: IngestBoundary, settings: Settings
    ) -> None:
        outcome = boundary.offer(delivery())
        sent = publisher.publish(outcome)
        row = sent[0].value
        assert outcome.envelope is not None
        assert row["event_id"] == outcome.envelope.event_id
        assert row["dt"] and row["hour"] is not None
        assert sent[0].headers == {
            "disposition": "ACCEPTED",
            "lane": "HOT",
            "source": "dma",
            "contract": "ais_position.v1",
        }
        assert settings.topic_ais_raw == sent[0].topic

    def test_a_record_without_an_envelope_publishes_the_record_itself(
        self, publisher: AisPublisher, boundary: IngestBoundary
    ) -> None:
        outcome = boundary.offer(delivery(payload={"nothing": "useful"}))
        assert outcome.envelope is None
        sent = publisher.publish(outcome)
        assert sent[0].value["disposition"] == str(outcome.disposition)


class TestPartitioning:
    """Per-vessel ordering depends entirely on this key."""

    def test_the_key_is_the_mmsi_as_reported(
        self, publisher: AisPublisher, sink: InMemorySink, boundary: IngestBoundary
    ) -> None:
        outcome = boundary.offer(delivery(payload=ais_payload(mmsi=219000001)))
        publisher.publish(outcome)
        assert {message.key for message in sink.messages} == {"219000001"}

    def test_the_key_does_not_change_when_an_imo_appears(
        self, publisher: AisPublisher, sink: InMemorySink, boundary: IngestBoundary
    ) -> None:
        # vessel_key gains the IMO once a static message arrives. Keying on it would move the
        # vessel to another partition exactly when an identity change is being detected.
        without = boundary.offer(delivery(payload=ais_payload(event_ts_ms=T0_MS)))
        with_imo = boundary.offer(
            delivery(payload=ais_payload(event_ts_ms=T0_MS + 60_000, imo=9000001))
        )
        assert without.envelope is not None and with_imo.envelope is not None
        assert without.envelope.vessel_key != with_imo.envelope.vessel_key
        publisher.publish(without)
        publisher.publish(with_imo)
        assert set(sink.keys_for(get_settings().topic_audit)) == {"219000001"}

    def test_every_message_for_one_vessel_shares_one_key(
        self, publisher: AisPublisher, sink: InMemorySink, boundary: IngestBoundary
    ) -> None:
        for minute in range(5):
            publisher.publish(delivery_outcome(boundary, event_ts_ms=T0_MS + minute * 60_000))
        assert len({message.key for message in sink.messages}) == 1

    def test_a_record_with_an_mmsi_only_in_its_context_uses_it(
        self, publisher: AisPublisher
    ) -> None:
        record = quarantine_record(context={"mmsi": 219000777})
        sent = publisher.publish(IngestOutcome(record=record))
        assert {message.key for message in sent} == {"219000777"}

    def test_a_record_with_no_readable_mmsi_falls_back_to_the_delivery_id(
        self, publisher: AisPublisher
    ) -> None:
        # Such deliveries only ever reach the quarantine topic, where ordering does not matter,
        # and publishing them under a fallback key is better than dropping them.
        record = quarantine_record(delivery_id="f" * 32)
        sent = publisher.publish(IngestOutcome(record=record))
        assert {message.key for message in sent} == {"f" * 32}

    def test_a_non_integer_mmsi_in_context_is_not_used_as_a_key(
        self, publisher: AisPublisher
    ) -> None:
        record = quarantine_record(delivery_id="a" * 32, context={"mmsi": "not-a-number"})
        sent = publisher.publish(IngestOutcome(record=record))
        assert {message.key for message in sent} == {"a" * 32}


class TestBulkPublishing:
    """Many outcomes at once."""

    def test_publish_all_counts_every_message(
        self, publisher: AisPublisher, sink: InMemorySink, boundary: IngestBoundary
    ) -> None:
        outcomes = [
            delivery_outcome(boundary, event_ts_ms=T0_MS + minute * 60_000) for minute in range(4)
        ]
        assert publisher.publish_all(outcomes) == 8
        assert len(sink.messages) == 8

    def test_flush_delegates_to_the_sink(self, publisher: AisPublisher) -> None:
        assert publisher.flush() == 0

    def test_the_sink_is_exposed(self, publisher: AisPublisher, sink: InMemorySink) -> None:
        assert publisher.sink is sink


class TestKafkaConfiguration:
    """Correctness settings must not be tunable."""

    def test_idempotence_and_full_acknowledgement_are_fixed(self, settings: Settings) -> None:
        config = KafkaSink(settings)._config()
        assert config["enable.idempotence"] is True
        assert config["acks"] == "all"
        assert config["message.max.bytes"] == MAX_MESSAGE_BYTES

    def test_in_flight_requests_stay_within_the_idempotence_limit(self, settings: Settings) -> None:
        # Above five, librdkafka cannot preserve order under retry and idempotence is lost.
        assert KafkaSink(settings)._config()["max.in.flight.requests.per.connection"] <= 5

    def test_no_credential_is_configured_without_a_mechanism(self, settings: Settings) -> None:
        config = KafkaSink(settings)._config()
        assert "sasl.username" not in config
        assert "sasl.password" not in config

    def test_a_configured_mechanism_adds_the_credential(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TIDELINE_KAFKA_SASL_MECHANISM", "PLAIN")
        monkeypatch.setenv("TIDELINE_KAFKA_SASL_USERNAME", "$ConnectionString")
        monkeypatch.setenv("TIDELINE_KAFKA_SASL_PASSWORD", "secret-value")
        config = KafkaSink(Settings())._config()
        assert config["sasl.mechanism"] == "PLAIN"
        assert config["sasl.password"] == "secret-value"

    def test_a_failed_delivery_cannot_be_flushed_away(self, settings: Settings) -> None:
        sink = KafkaSink(settings)
        sink._producer = _FakeProducer()
        sink._on_delivery(RuntimeError("broker refused the write"), None)
        with pytest.raises(ProducerError, match="failed to deliver") as caught:
            sink.flush(0.1)
        assert "broker refused the write" in caught.value.context["errors"][0]

    def test_a_clean_flush_reports_the_pending_count(self, settings: Settings) -> None:
        sink = KafkaSink(settings)
        sink._producer = _FakeProducer(pending=3)
        assert sink.flush(0.1) == 3

    def test_an_oversized_message_is_refused_before_the_broker(self, settings: Settings) -> None:
        sink = KafkaSink(settings)
        sink._producer = _FakeProducer()
        with pytest.raises(ProducerError, match="size limit"):
            sink.send(Message("t", "k", {"blob": "x" * (MAX_MESSAGE_BYTES + 100)}))

    def test_a_message_is_produced_with_encoded_key_and_headers(self, settings: Settings) -> None:
        sink = KafkaSink(settings)
        producer = _FakeProducer()
        sink._producer = producer
        sink.send(Message("t", "219000001", {"n": 1}, {"disposition": "ACCEPTED"}))
        assert producer.produced[0]["key"] == b"219000001"
        assert producer.produced[0]["headers"] == [("disposition", b"ACCEPTED")]
        assert producer.polled >= 1


class _FakeProducer:
    """A stand-in for confluent_kafka.Producer, used only to test this module's own logic."""

    def __init__(self, *, pending: int = 0) -> None:
        self.produced: list[dict[str, Any]] = []
        self.polled = 0
        self._pending = pending

    def produce(self, **kwargs: Any) -> None:
        """Record the produce call."""
        self.produced.append(kwargs)

    def poll(self, _timeout: float) -> int:
        """Count the poll."""
        self.polled += 1
        return 0

    def flush(self, _timeout: float) -> int:
        """Return the configured pending count."""
        return self._pending


def delivery_outcome(boundary: IngestBoundary, *, event_ts_ms: int) -> IngestOutcome:
    """Offer one accepted delivery at a given event time."""
    return boundary.offer(delivery(payload=ais_payload(event_ts_ms=event_ts_ms)))
