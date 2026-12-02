"""Dispositions: exactly one outcome per delivery (architecture rule 3).

This is the backbone of pillar 1 of the three-pillar proof. Every delivery that enters TIDELINE
leaves the ingest boundary with exactly one :class:`Disposition`, and the counts must balance:

.. code-block:: text

    delivered == accepted + duplicate + id_collision + quarantined + deferred + policy_rejected

Nothing is dropped, nothing is counted twice, and there is no seventh outcome. A bug that loses a
row shows up as a conservation violation rather than as silence, which is the entire point.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Self

from tideline.common.errors import ProofFailure
from tideline.common.hashing import payload_hash
from tideline.ingest.contracts import FieldFailure, QuarantineCause


class Disposition(StrEnum):
    """The only six outcomes a delivery may have."""

    #: A new, valid fact. Written to Bronze and processed.
    ACCEPTED = "ACCEPTED"
    #: Same ``event_id`` and same ``payload_hash`` as a delivery already seen: one real event.
    DUPLICATE = "DUPLICATE"
    #: Same ``event_id`` but a *different* ``payload_hash``: two payloads claim one identity.
    ID_COLLISION = "ID_COLLISION"
    #: Failed validation. Written to the split quarantine with a named cause.
    QUARANTINED = "QUARANTINED"
    #: Arrived too late for the HOT lane. Processed by the deferred lane and corrects Gold.
    DEFERRED = "DEFERRED"
    #: Refused by policy rather than by shape: unregistered source, licence, rate cap, tenant rule.
    POLICY_REJECTED = "POLICY_REJECTED"

    @property
    def is_terminal_failure(self) -> bool:
        """True when the delivery produced no fact and will not be retried."""
        return self in (Disposition.QUARANTINED, Disposition.POLICY_REJECTED)

    @property
    def produces_fact(self) -> bool:
        """True when the delivery contributes a row to Bronze."""
        return self in (Disposition.ACCEPTED, Disposition.DEFERRED, Disposition.ID_COLLISION)


#: Every disposition, in the canonical order used by receipts and dashboards.
ALL_DISPOSITIONS: Final[tuple[Disposition, ...]] = (
    Disposition.ACCEPTED,
    Disposition.DUPLICATE,
    Disposition.ID_COLLISION,
    Disposition.QUARANTINED,
    Disposition.DEFERRED,
    Disposition.POLICY_REJECTED,
)


class Lane(StrEnum):
    """Which lane processed the delivery (architecture rule 1)."""

    HOT = "HOT"
    DEFERRED = "DEFERRED"
    #: The delivery never reached a lane, because it failed validation or policy first.
    NONE = "NONE"


@dataclass(frozen=True, slots=True)
class DispositionRecord:
    """The immutable record of what happened to one delivery.

    One of these exists for every delivery, including the ones that produced nothing. Together
    they are the disposition ledger that pillar 1 balances against the truth ledger.
    """

    delivery_id: str
    event_id: str | None
    payload_hash: str | None
    disposition: Disposition
    lane: Lane
    source: str
    received_ts_ms: int
    event_ts_ms: int | None = None
    #: Set when ``disposition`` is QUARANTINED.
    cause: QuarantineCause | None = None
    #: Field-level detail for quarantined deliveries.
    failures: tuple[FieldFailure, ...] = ()
    #: Set when ``disposition`` is POLICY_REJECTED.
    policy: str | None = None
    #: For DUPLICATE and ID_COLLISION: the delivery whose event_id this one matched.
    conflicts_with: str | None = None
    #: Free-form, structured context for the audit trail. Never used by business logic.
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.disposition is Disposition.QUARANTINED and self.cause is None:
            raise ValueError("a QUARANTINED disposition must name its cause")
        if self.disposition is Disposition.POLICY_REJECTED and not self.policy:
            raise ValueError("a POLICY_REJECTED disposition must name the policy")
        if self.disposition is Disposition.ID_COLLISION and not self.conflicts_with:
            raise ValueError("an ID_COLLISION disposition must name the conflicting delivery")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable form for the ledger, logs and receipts."""
        return {
            "delivery_id": self.delivery_id,
            "event_id": self.event_id,
            "payload_hash": self.payload_hash,
            "disposition": str(self.disposition),
            "lane": str(self.lane),
            "source": self.source,
            "received_ts_ms": self.received_ts_ms,
            "event_ts_ms": self.event_ts_ms,
            "cause": None if self.cause is None else str(self.cause),
            "failures": [failure.to_dict() for failure in self.failures],
            "policy": self.policy,
            "conflicts_with": self.conflicts_with,
            "context": dict(self.context),
        }

    @property
    def digest(self) -> str:
        """A canonical digest of this record, used in proof receipts."""
        return payload_hash(self.to_dict())


@dataclass(slots=True)
class DispositionCounter:
    """Mutable tally of dispositions, with the conservation equation built in (pillar 1)."""

    delivered: int = 0
    counts: dict[Disposition, int] = field(
        default_factory=lambda: dict.fromkeys(ALL_DISPOSITIONS, 0)
    )

    def observe_delivery(self, n: int = 1) -> None:
        """Record that *n* deliveries entered the boundary."""
        self.delivered += n

    def observe(self, disposition: Disposition, n: int = 1) -> None:
        """Record *n* deliveries leaving with this disposition."""
        self.counts[disposition] = self.counts.get(disposition, 0) + n

    def record(self, record: DispositionRecord) -> None:
        """Record one :class:`DispositionRecord`, counting both its arrival and its outcome."""
        self.observe_delivery()
        self.observe(record.disposition)

    @property
    def dispositioned(self) -> int:
        """Total deliveries that received a disposition."""
        return sum(self.counts.values())

    @property
    def unaccounted(self) -> int:
        """Deliveries that arrived but received no disposition. Must be zero."""
        return self.delivered - self.dispositioned

    def assert_conserved(self, *, context: str = "") -> None:
        """Raise if any delivery is unaccounted for.

        Raises:
            ProofFailure: naming the shortfall. This is never caught and ignored.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "conservation violated: deliveries do not balance against dispositions",
                context=context,
                delivered=self.delivered,
                dispositioned=self.dispositioned,
                unaccounted=self.unaccounted,
                counts={str(key): value for key, value in self.counts.items()},
            )

    def merge(self, other: DispositionCounter) -> Self:
        """Add another counter into this one and return self."""
        self.delivered += other.delivered
        for disposition, count in other.counts.items():
            self.counts[disposition] = self.counts.get(disposition, 0) + count
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return the tally in the canonical receipt shape."""
        return {
            "delivered": self.delivered,
            "dispositioned": self.dispositioned,
            "unaccounted": self.unaccounted,
            "by_disposition": {
                str(disposition): self.counts.get(disposition, 0)
                for disposition in ALL_DISPOSITIONS
            },
        }

    @classmethod
    def from_records(cls, records: Iterable[DispositionRecord]) -> DispositionCounter:
        """Build a counter from a sequence of records."""
        counter = cls()
        for record in records:
            counter.record(record)
        return counter


def conservation_equation() -> str:
    """Return the conservation equation as text, for receipts and documentation."""
    terms = " + ".join(str(disposition).lower() for disposition in ALL_DISPOSITIONS)
    return f"delivered == {terms}"
