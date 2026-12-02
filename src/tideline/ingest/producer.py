"""Publishing deliveries to the stream (feature M1, A2).

The producer is the last step of ingest: an :class:`~tideline.ingest.validate.IngestOutcome`
becomes zero or more messages on Redpanda (locally) or the Azure Event Hubs Kafka endpoint (in
cloud). Two decisions carry weight.

**Partition key is the vessel, not the event.** Every message for one vessel must land in one
partition, because the stateful core keeps per-vessel state and event-time timers: if two
positions for the same hull arrive in different partitions they can be processed out of order by
different tasks, and a dark-gap timer could fire against stale state. Keying on ``event_id``
would spread one vessel across every partition and spread its state with it. The key is therefore
the **MMSI as reported** — not ``vessel_key``, because a vessel's IMO can appear mid-stream once a
static message arrives, and a key that changes shape mid-stream would move the vessel to a
different partition exactly when an identity change is being detected.

**Routing is by disposition, not by content.** The boundary has already decided; the producer only
carries the decision to the right topic. Dispositions that produce no fact still produce a
message on the disposition topic, because pillar 1 reconciles those counts and a decision that
never left the process cannot be reconciled.

| Disposition | Topic |
|---|---|
| ``ACCEPTED``, ``ID_COLLISION`` | ``tideline.ais.raw.v1`` |
| ``DEFERRED`` | ``tideline.ais.deferred.v1`` |
| ``QUARANTINED`` | ``tideline.ais.quarantine.v1`` |
| ``DUPLICATE``, ``POLICY_REJECTED`` | audit topic only |
| every disposition | ``tideline.audit.v1`` (the disposition ledger) |
"""

from __future__ import annotations

import abc
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

import orjson

from tideline.common.config import Settings, get_settings
from tideline.common.errors import TidelineError
from tideline.common.hashing import payload_hash
from tideline.ingest.dispositions import Disposition, DispositionRecord
from tideline.ingest.validate import IngestOutcome

#: Maximum message size accepted by the topics created in docker/redpanda/create-topics.sh.
MAX_MESSAGE_BYTES: Final[int] = 1_048_576


class ProducerError(TidelineError):
    """A message could not be published."""

    code = "producer_error"


@dataclass(frozen=True, slots=True)
class Message:
    """One message ready for the stream."""

    topic: str
    key: str
    value: Mapping[str, Any]
    headers: Mapping[str, str] = field(default_factory=dict)

    def encode(self) -> bytes:
        """Return the canonical JSON encoding of the value.

        Sorted keys so that a message published twice is byte-identical, which is what makes the
        replay comparisons in pillar 2 meaningful.
        """
        return orjson.dumps(self.value, option=orjson.OPT_SORT_KEYS)

    @property
    def value_digest(self) -> str:
        """Digest of the value, used for de-duplication checks in tests and proofs."""
        return payload_hash(self.value)


class MessageSink(Protocol):
    """Where messages go. Implemented by Kafka, by the in-memory sink, and by the chaos harness."""

    def send(self, message: Message) -> None:
        """Publish one message."""
        ...

    def flush(self, timeout_seconds: float = 10.0) -> int:
        """Block until queued messages are acknowledged; return the number still pending."""
        ...


class InMemorySink:
    """Collects messages in order. Used by tests, the oracle and chaos scenarios.

    This is not a mock of production behaviour — it is the sink the pure-Python driver genuinely
    uses (ADR 0003), which is why the correctness suite needs no broker.
    """

    __slots__ = ("_messages",)

    def __init__(self) -> None:
        self._messages: list[Message] = []

    def send(self, message: Message) -> None:
        """Append a message.

        Raises:
            ProducerError: if the encoded message exceeds the topic limit, matching what a real
                broker would do rather than letting tests pass on messages Kafka would reject.
        """
        size = len(message.encode())
        if size > MAX_MESSAGE_BYTES:
            raise ProducerError(
                "message exceeds the topic size limit",
                topic=message.topic,
                key=message.key,
                size_bytes=size,
                limit_bytes=MAX_MESSAGE_BYTES,
            )
        self._messages.append(message)

    def flush(self, timeout_seconds: float = 10.0) -> int:
        """Nothing is buffered, so nothing is ever pending."""
        return 0

    @property
    def messages(self) -> Sequence[Message]:
        """Every message sent, in order."""
        return tuple(self._messages)

    def by_topic(self, topic: str) -> list[Message]:
        """Return the messages sent to one topic, in order."""
        return [message for message in self._messages if message.topic == topic]

    def keys_for(self, topic: str) -> list[str]:
        """Return the partition keys used on one topic, in order."""
        return [message.key for message in self.by_topic(topic)]

    def clear(self) -> None:
        """Forget everything sent so far."""
        self._messages.clear()


class KafkaSink:
    """Publishes to Redpanda or the Event Hubs Kafka endpoint with idempotent delivery.

    Configuration is fixed rather than tunable: ``acks=all`` and
    ``enable.idempotence=true`` are correctness requirements, not performance preferences. A
    producer that can silently lose or duplicate a message makes pillars 1 and 2 unprovable.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        """Create the sink and connect lazily on first send."""
        self._settings = get_settings() if settings is None else settings
        self._producer: Any | None = None
        self._errors: list[str] = []

    def _config(self) -> dict[str, Any]:
        """Return the confluent-kafka producer configuration."""
        settings = self._settings
        config: dict[str, Any] = {
            "bootstrap.servers": settings.kafka_bootstrap,
            "security.protocol": settings.kafka_security_protocol,
            "enable.idempotence": True,
            "acks": "all",
            "max.in.flight.requests.per.connection": 5,
            "retries": 10,
            "retry.backoff.ms": 200,
            "compression.type": "zstd",
            "linger.ms": 50,
            "batch.size": 262_144,
            "message.max.bytes": MAX_MESSAGE_BYTES,
            "client.id": f"tideline-{settings.env}",
        }
        if settings.kafka_sasl_mechanism:
            config["sasl.mechanism"] = settings.kafka_sasl_mechanism
            config["sasl.username"] = settings.kafka_sasl_username
            config["sasl.password"] = settings.kafka_sasl_password.get_secret_value()
        return config

    def _ensure_producer(self) -> Any:
        """Create the underlying producer on first use.

        Raises:
            ProducerError: if confluent-kafka is not installed.
        """
        if self._producer is None:
            try:
                from confluent_kafka import Producer
            except ImportError as exc:  # pragma: no cover - the kafka extra is installed in CI
                raise ProducerError(
                    "confluent-kafka is not installed; install the 'kafka' extra"
                ) from exc
            self._producer = Producer(self._config())
        return self._producer

    def _on_delivery(self, error: Any, _message: Any) -> None:
        """Record a delivery failure so :meth:`flush` can refuse to report success."""
        if error is not None:
            self._errors.append(str(error))

    def send(self, message: Message) -> None:
        """Queue one message for delivery."""
        producer = self._ensure_producer()
        payload = message.encode()
        if len(payload) > MAX_MESSAGE_BYTES:
            raise ProducerError(
                "message exceeds the topic size limit",
                topic=message.topic,
                size_bytes=len(payload),
            )
        producer.produce(
            topic=message.topic,
            key=message.key.encode("utf-8"),
            value=payload,
            headers=[(name, value.encode("utf-8")) for name, value in message.headers.items()],
            on_delivery=self._on_delivery,
        )
        producer.poll(0)

    def flush(self, timeout_seconds: float = 10.0) -> int:
        """Block for acknowledgements.

        Raises:
            ProducerError: if any delivery failed. Returning quietly after a failed delivery would
                let a run claim conservation it cannot demonstrate.
        """
        producer = self._ensure_producer()
        pending = int(producer.flush(timeout_seconds))
        if self._errors:
            errors = list(self._errors)
            self._errors.clear()
            raise ProducerError("one or more messages failed to deliver", errors=errors[:10])
        return pending


class Publisher(abc.ABC):
    """Shared routing logic for turning outcomes into messages."""

    def __init__(self, sink: MessageSink, settings: Settings | None = None) -> None:
        self._sink = sink
        self._settings = get_settings() if settings is None else settings

    @property
    def sink(self) -> MessageSink:
        """The sink messages are written to."""
        return self._sink

    @abc.abstractmethod
    def publish(self, outcome: IngestOutcome) -> list[Message]:
        """Publish one outcome and return the messages that were sent."""


class AisPublisher(Publisher):
    """Routes AIS ingest outcomes to their topics."""

    def topic_for(self, disposition: Disposition) -> str | None:
        """Return the data topic for a disposition, or None when it produces no data message."""
        settings = self._settings
        if disposition in (Disposition.ACCEPTED, Disposition.ID_COLLISION):
            return settings.topic_ais_raw
        if disposition is Disposition.DEFERRED:
            return settings.topic_ais_deferred
        if disposition is Disposition.QUARANTINED:
            return settings.topic_ais_quarantine
        return None

    def partition_key(self, record: DispositionRecord, envelope: Any | None) -> str:
        """Return the partition key: the MMSI as reported.

        Keyed on MMSI so every message for one hull is ordered within one partition, which the
        per-vessel state and the event-time timers depend on. Deliveries with no readable MMSI
        fall back to the delivery id, so they are still published rather than dropped — they only
        ever go to the quarantine topic, where ordering does not matter.
        """
        if envelope is not None:
            return str(envelope.mmsi)
        raw = record.context.get("mmsi")
        if isinstance(raw, int):
            return str(raw)
        return record.delivery_id

    def publish(self, outcome: IngestOutcome) -> list[Message]:
        """Publish one outcome: its data message (if any) and always its disposition record."""
        record = outcome.record
        envelope = outcome.envelope
        sent: list[Message] = []

        topic = self.topic_for(record.disposition)
        if topic is not None:
            value: Mapping[str, Any]
            value = envelope.to_bronze_row() if envelope is not None else record.to_dict()
            message = Message(
                topic=topic,
                key=self.partition_key(record, envelope),
                value=value,
                headers={
                    "disposition": str(record.disposition),
                    "lane": str(record.lane),
                    "source": record.source,
                    "contract": "ais_position.v1",
                },
            )
            self._sink.send(message)
            sent.append(message)

        # The disposition ledger always gets a row: pillar 1 reconciles these counts, and a
        # decision that never left the process cannot be reconciled.
        audit = Message(
            topic=self._settings.topic_audit,
            key=self.partition_key(record, envelope),
            value=record.to_dict(),
            headers={"kind": "disposition", "disposition": str(record.disposition)},
        )
        self._sink.send(audit)
        sent.append(audit)
        return sent

    def publish_all(self, outcomes: Iterable[IngestOutcome]) -> int:
        """Publish many outcomes and return the number of messages sent."""
        return sum(len(self.publish(outcome)) for outcome in outcomes)

    def flush(self, timeout_seconds: float = 10.0) -> int:
        """Flush the sink."""
        return self._sink.flush(timeout_seconds)
