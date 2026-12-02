"""The truth ledger: what the chaos generator *meant* to happen.

This module is the hinge of the whole correctness proof. Architecture rule 6 says the DuckDB
oracle reads **only** the truth ledger and never pipeline output, so the ledger has to carry
everything an independent recomputation needs and nothing that the pipeline produced:

* ``truth_vessels``    - the hulls in the scenario and the dark-gap threshold each one declares;
* ``truth_facts``      - every physical observation the simulated world contained;
* ``truth_deliveries`` - every delivery actually handed to the ingest boundary, in arrival order,
  with the faults that were applied to it and the payload as delivered;
* ``truth_behaviours`` - the intent behind the facts ("this hull goes dark from T1 to T2"), which
  lets the proof check that the scenario planted what its author claims;
* ``truth_sources``    - the feeds used and whether each is registered, so the oracle can decide
  policy rejections without importing the licence registry;
* ``truth_params``     - the rule constants in force for this run.

A fact with no delivery row was dropped by a fault and the pipeline never saw it; that asymmetry
is the point, because it is how an outage is modelled. Everything here is append-only and
hash-chained, so a ledger that was edited after the fact cannot pass :meth:`TruthLedger.verify`
and therefore cannot be used to "prove" anything.

Nothing in this module imports from ``tideline.streaming`` or ``tideline.ingest``: the ledger is
written before the pipeline runs and must stay independent of it. The identity helpers it does use
(``event_id``, ``payload_hash``) are the published identity *rule* from architecture rule 4, not
pipeline behaviour.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from tideline.common.errors import ProofFailure
from tideline.common.hashing import canonical_json, hash_chain, sha256_text, verify_hash_chain

#: Schema version of the ledger tables, bumped whenever a column changes meaning.
TRUTH_SCHEMA_VERSION: Final[int] = 1

#: Opening link of the ledger's hash chain.
GENESIS_HASH: Final[str] = "0" * 64

#: The table names the oracle may read, in load order (parents before children).
TRUTH_TABLES: Final[tuple[str, ...]] = (
    "truth_params",
    "truth_sources",
    "truth_vessels",
    "truth_facts",
    "truth_deliveries",
    "truth_behaviours",
)


class BehaviourKind(StrEnum):
    """What a scripted segment of a vessel's track is meant to represent."""

    #: Steaming normally, reporting on schedule.
    UNDERWAY = "UNDERWAY"
    #: Alongside or at anchor, reporting with speed near zero.
    MOORED = "MOORED"
    #: Drifting slowly in open water for a long stretch.
    LOITER = "LOITER"
    #: The transmitter stops: the hull emits no facts at all for the segment.
    DARK_GAP = "DARK_GAP"
    #: An implausible position jump.
    SPOOF_JUMP = "SPOOF_JUMP"
    #: Two hulls alongside each other at low speed.
    STS_MEETING = "STS_MEETING"
    #: A reported draught change while offshore.
    DRAUGHT_SHIFT = "DRAUGHT_SHIFT"
    #: The hull enters a port's radius and reports there.
    PORT_CALL = "PORT_CALL"
    #: The hull keeps transmitting but the provider stops delivering.
    PROVIDER_OUTAGE = "PROVIDER_OUTAGE"

    @property
    def produces_silence(self) -> bool:
        """True when the pipeline should see no positions for the duration.

        A dark gap and a provider outage look identical from inside the platform - that is exactly
        why both are worth generating - but they are different facts about the world: in an outage
        the hull really did transmit, and the facts exist in the ledger with no delivery.
        """
        return self in (BehaviourKind.DARK_GAP, BehaviourKind.PROVIDER_OUTAGE)


@dataclass(frozen=True, slots=True)
class TruthSource:
    """A feed the scenario delivered from, and whether it is a registered source."""

    source: str
    registered: bool
    fidelity: str | None = None
    licence: str | None = None

    def to_row(self) -> dict[str, Any]:
        """Return the ledger row form."""
        return {
            "source": self.source,
            "registered": self.registered,
            "fidelity": self.fidelity,
            "licence": self.licence,
        }


@dataclass(frozen=True, slots=True)
class TruthVessel:
    """One hull in the scenario, with the rules it declares about itself."""

    vessel_key: str
    mmsi: int
    tenant: str
    dark_gap_threshold_ms: int
    warmup_facts: int
    name: str | None = None
    imo: int | None = None
    ship_type: int | None = None

    def to_row(self) -> dict[str, Any]:
        """Return the ledger row form."""
        return {
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "tenant": self.tenant,
            "dark_gap_threshold_ms": self.dark_gap_threshold_ms,
            "warmup_facts": self.warmup_facts,
            "name": self.name,
            "imo": self.imo,
            "ship_type": self.ship_type,
        }


@dataclass(frozen=True, slots=True)
class TruthFact:
    """One observation the simulated world contained, whether or not it was delivered."""

    fact_id: str
    scenario: str
    vessel_key: str
    mmsi: int
    tenant: str
    sequence: int
    event_ts_ms: int
    behaviour: BehaviourKind
    event_id: str
    payload_hash: str
    payload: Mapping[str, Any]
    lat: float | None = None
    lon: float | None = None
    sog: float | None = None
    cog: float | None = None
    nav_status: int | None = None
    draught: float | None = None
    delivered_copies: int = 0

    def to_row(self) -> dict[str, Any]:
        """Return the ledger row form."""
        return {
            "fact_id": self.fact_id,
            "scenario": self.scenario,
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "tenant": self.tenant,
            "sequence": self.sequence,
            "event_ts_ms": self.event_ts_ms,
            "behaviour": str(self.behaviour),
            "event_id": self.event_id,
            "payload_hash": self.payload_hash,
            "payload_json": canonical_json(self.payload).decode("utf-8"),
            "lat": self.lat,
            "lon": self.lon,
            "sog": self.sog,
            "cog": self.cog,
            "nav_status": self.nav_status,
            "draught": self.draught,
        }


@dataclass(frozen=True, slots=True)
class TruthDelivery:
    """One delivery attempt, exactly as it was handed to the ingest boundary.

    ``delivery_seq`` is the arrival order the pipeline saw, which is the order the dedup and lane
    rules depend on. ``copy_index`` is 0 for a fact's first delivery and counts up for the extra
    copies a duplicate fault made. ``payload_structural`` records whether the delivered bytes are
    structurally usable at all - a property of the bytes, not of the pipeline - because a payload
    missing its mmsi key cannot be judged from column ranges alone.
    """

    delivery_seq: int
    fact_id: str
    delivery_id: str
    source: str
    received_ts_ms: int
    copy_index: int
    faults: tuple[str, ...]
    delivered_event_id: str
    delivered_payload_hash: str
    payload: Mapping[str, Any]
    receiver: str | None = None
    sequence: int | None = None
    mutated: bool = False
    payload_structural: bool = True

    def to_row(self) -> dict[str, Any]:
        """Return the ledger row form, flattening the fields the oracle validates in SQL."""
        payload = self.payload
        return {
            "delivery_seq": self.delivery_seq,
            "fact_id": self.fact_id,
            "delivery_id": self.delivery_id,
            "source": self.source,
            "receiver": self.receiver,
            "sequence": self.sequence,
            "received_ts_ms": self.received_ts_ms,
            "copy_index": self.copy_index,
            "mutated": self.mutated,
            "payload_structural": self.payload_structural,
            "faults": ",".join(self.faults),
            "delivered_event_id": self.delivered_event_id,
            "delivered_payload_hash": self.delivered_payload_hash,
            "delivered_mmsi": _as_int(payload.get("mmsi")),
            "delivered_imo": _as_int(payload.get("imo")),
            "delivered_nav_status": _as_int(payload.get("nav_status")),
            "delivered_message_type": _as_int(payload.get("message_type")),
            "delivered_event_ts_ms": _as_int(payload.get("event_ts_ms")),
            "delivered_lat": _as_float(payload.get("lat")),
            "delivered_lon": _as_float(payload.get("lon")),
            "delivered_sog": _as_float(payload.get("sog")),
            "delivered_cog": _as_float(payload.get("cog")),
            "payload_json": canonical_json(payload).decode("utf-8"),
        }


@dataclass(frozen=True, slots=True)
class TruthBehaviour:
    """A declared intention: what the scenario author says this stretch of track means.

    Declared intent is checked against the generated facts by
    :meth:`TruthLedger.assert_consistent`, so a scenario that claims a five-hour dark gap but
    emits positions all the way through fails before any pillar is evaluated. Without that check
    a broken scenario would quietly prove nothing.
    """

    behaviour_id: str
    scenario: str
    vessel_key: str
    mmsi: int
    kind: BehaviourKind
    from_ts_ms: int
    to_ts_ms: int
    expect_finding: bool
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def span_ms(self) -> int:
        """How long the declared behaviour lasts."""
        return self.to_ts_ms - self.from_ts_ms

    def to_row(self) -> dict[str, Any]:
        """Return the ledger row form."""
        return {
            "behaviour_id": self.behaviour_id,
            "scenario": self.scenario,
            "vessel_key": self.vessel_key,
            "mmsi": self.mmsi,
            "kind": str(self.kind),
            "from_ts_ms": self.from_ts_ms,
            "to_ts_ms": self.to_ts_ms,
            "span_ms": self.span_ms,
            "expect_finding": self.expect_finding,
            "detail_json": json.dumps(dict(self.detail), sort_keys=True),
        }


def _as_int(value: object) -> int | None:
    """Return *value* as an int when it plausibly is one, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _as_float(value: object) -> float | None:
    """Return *value* as a float when it plausibly is one, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def fact_identity(*, scenario: str, mmsi: int, sequence: int) -> str:
    """Return the deterministic id of a generated fact.

    Derived from the scenario, the hull and the per-hull ordinal, so the same scenario always
    produces the same fact ids and a proof receipt from one run can be compared with another.
    """
    return sha256_text(f"{scenario}|{mmsi}|{sequence}")[:32]


class TruthLedger:
    """Append-only, hash-chained record of a generated scenario.

    Deliberately dumb: it records, validates its own internal consistency, and hands out tables.
    It computes no expectations - that is the oracle's job, and keeping the two apart is what
    stops the proof from comparing a program with itself.
    """

    __slots__ = (
        "_behaviours",
        "_chain",
        "_deliveries",
        "_facts",
        "_params",
        "_scenario",
        "_seed",
        "_sources",
        "_vessels",
    )

    def __init__(self, *, scenario: str, seed: int, params: Mapping[str, int]) -> None:
        """Create an empty ledger for one scenario run.

        Args:
            scenario: scenario id, for example ``s01``.
            seed: the seed every random choice in the run was derived from.
            params: the rule constants in force, as integers in milliseconds or counts.
        """
        self._scenario = scenario
        self._seed = seed
        self._params = dict(params)
        self._vessels: dict[str, TruthVessel] = {}
        self._sources: dict[str, TruthSource] = {}
        self._facts: dict[str, TruthFact] = {}
        self._deliveries: list[TruthDelivery] = []
        self._behaviours: list[TruthBehaviour] = []
        self._chain: list[dict[str, Any]] = []

    def __len__(self) -> int:
        return len(self._chain)

    # --- identity -------------------------------------------------------------------------

    @property
    def scenario(self) -> str:
        """The scenario this ledger describes."""
        return self._scenario

    @property
    def seed(self) -> int:
        """The seed the run was generated from."""
        return self._seed

    @property
    def params(self) -> dict[str, int]:
        """The rule constants in force during the run."""
        return dict(self._params)

    def param(self, key: str) -> int:
        """Return one recorded parameter.

        Raises:
            KeyError: if the parameter was never recorded. A missing rule constant would make the
                oracle guess, so it is an error rather than a default.
        """
        return self._params[key]

    # --- recording ------------------------------------------------------------------------

    def record_source(self, source: TruthSource) -> None:
        """Record a feed the scenario delivers from."""
        self._sources[source.source] = source
        self._append("source", source.to_row())

    def record_vessel(self, vessel: TruthVessel) -> None:
        """Record a hull taking part in the scenario."""
        self._vessels[vessel.vessel_key] = vessel
        self._append("vessel", vessel.to_row())

    def record_fact(self, fact: TruthFact) -> None:
        """Record one observation the world contained.

        Raises:
            ProofFailure: if the same fact id is recorded twice. Two facts sharing an id would
                make every count derived from the ledger ambiguous.
        """
        if fact.fact_id in self._facts:
            raise ProofFailure(
                "a fact id was recorded twice in the truth ledger",
                scenario=self._scenario,
                fact_id=fact.fact_id,
            )
        self._facts[fact.fact_id] = fact
        self._append("fact", fact.to_row())

    def record_delivery(self, delivery: TruthDelivery) -> None:
        """Record one delivery handed to the pipeline.

        Raises:
            ProofFailure: if the delivery refers to an unknown fact, or if its arrival sequence is
                not the next one. Arrival order is a rule input, so a gap in it would silently
                change what the oracle computes.
        """
        if delivery.fact_id not in self._facts:
            raise ProofFailure(
                "a delivery refers to a fact that was never recorded",
                scenario=self._scenario,
                fact_id=delivery.fact_id,
            )
        expected = len(self._deliveries)
        if delivery.delivery_seq != expected:
            raise ProofFailure(
                "delivery sequence is not contiguous",
                scenario=self._scenario,
                expected_seq=expected,
                actual_seq=delivery.delivery_seq,
            )
        self._deliveries.append(delivery)
        self._append("delivery", delivery.to_row())

    def record_behaviour(self, behaviour: TruthBehaviour) -> None:
        """Record a declared intention about a stretch of a hull's track."""
        self._behaviours.append(behaviour)
        self._append("behaviour", behaviour.to_row())

    # --- reading --------------------------------------------------------------------------

    @property
    def vessels(self) -> tuple[TruthVessel, ...]:
        """Every hull, in insertion order."""
        return tuple(self._vessels.values())

    @property
    def sources(self) -> tuple[TruthSource, ...]:
        """Every feed used."""
        return tuple(self._sources.values())

    @property
    def facts(self) -> tuple[TruthFact, ...]:
        """Every generated fact, in generation order."""
        return tuple(self._facts.values())

    @property
    def deliveries(self) -> tuple[TruthDelivery, ...]:
        """Every delivery, in arrival order."""
        return tuple(self._deliveries)

    @property
    def behaviours(self) -> tuple[TruthBehaviour, ...]:
        """Every declared behaviour."""
        return tuple(self._behaviours)

    def fact(self, fact_id: str) -> TruthFact | None:
        """Return one fact by id."""
        return self._facts.get(fact_id)

    def facts_for(self, vessel_key: str) -> tuple[TruthFact, ...]:
        """Return a hull's facts in event-time order."""
        return tuple(
            sorted(
                (fact for fact in self._facts.values() if fact.vessel_key == vessel_key),
                key=lambda fact: (fact.event_ts_ms, fact.sequence),
            )
        )

    def delivered_fact_ids(self) -> frozenset[str]:
        """Fact ids that reached the pipeline at least once."""
        return frozenset(delivery.fact_id for delivery in self._deliveries)

    def dropped_fact_ids(self) -> frozenset[str]:
        """Fact ids the world contained but the pipeline never saw."""
        return frozenset(self._facts) - self.delivered_fact_ids()

    def tables(self) -> dict[str, list[dict[str, Any]]]:
        """Return the ledger as the tables the oracle loads.

        This is the only channel between the generator and the oracle. If something is not in
        here, the oracle cannot see it, which is what architecture rule 6 asks for.
        """
        return {
            "truth_params": [
                {"key": key, "value_int": value} for key, value in sorted(self._params.items())
            ],
            "truth_sources": [source.to_row() for source in self._sources.values()],
            "truth_vessels": [vessel.to_row() for vessel in self._vessels.values()],
            "truth_facts": [fact.to_row() for fact in self._facts.values()],
            "truth_deliveries": [delivery.to_row() for delivery in self._deliveries],
            "truth_behaviours": [behaviour.to_row() for behaviour in self._behaviours],
        }

    # --- integrity ------------------------------------------------------------------------

    @property
    def head(self) -> str | None:
        """The hash of the most recent entry, or None for an empty ledger."""
        if not self._chain:
            return None
        return str(self._chain[-1]["row_hash"])

    @property
    def chain_digest(self) -> str:
        """The head hash, or the genesis hash for an empty ledger."""
        return self.head or GENESIS_HASH

    def entries(self) -> tuple[dict[str, Any], ...]:
        """The hash-chained entries, oldest first, as a deep copy.

        Deep because the ledger is the root of trust for the whole proof: handing out a shallow
        copy would let a caller edit a recorded payload through the nested dictionaries and leave
        the chain claiming it had verified something else.
        """
        return tuple(copy.deepcopy(entry) for entry in self._chain)

    def verify(self) -> int:
        """Recompute the hash chain and return how many entries were checked.

        Raises:
            ProofFailure: if any entry was altered or removed after it was recorded.
        """
        try:
            return verify_hash_chain(self._chain)
        except ValueError as exc:
            raise ProofFailure(
                "the truth ledger has been altered", scenario=self._scenario, detail=str(exc)
            ) from exc

    def digest(self) -> str:
        """Return a stable digest of the whole ledger."""
        return sha256_text(f"{self._scenario}|{self._seed}|{len(self._chain)}|{self.chain_digest}")

    def assert_consistent(self) -> None:
        """Check the ledger against itself before anything is derived from it.

        Four things must hold, and each one has been a real bug in a hand-written scenario:

        * every delivery belongs to a known fact and to a known hull;
        * every fact belongs to a declared hull;
        * a behaviour that declares silence really has no facts inside its window, and one that
          declares traffic really does;
        * a hull's warm-up facts are delivered first, in order and unfaulted, because the MMSI
          probation rule means a hull is not yet trusted before them.

        Raises:
            ProofFailure: with every violation it found, not just the first.
        """
        problems: list[str] = []
        for fact in self._facts.values():
            if fact.vessel_key not in self._vessels:
                problems.append(f"fact {fact.fact_id} belongs to unknown hull {fact.vessel_key}")
        for delivery in self._deliveries:
            if delivery.source not in self._sources:
                problems.append(f"delivery {delivery.delivery_seq} uses unrecorded source")
        problems.extend(self._behaviour_problems())
        problems.extend(self._warmup_problems())
        if problems:
            raise ProofFailure(
                "the truth ledger is not self-consistent",
                scenario=self._scenario,
                problems=problems[:20],
                problem_count=len(problems),
            )

    def _behaviour_problems(self) -> list[str]:
        """Check declared intent against the facts actually generated."""
        problems: list[str] = []
        for behaviour in self._behaviours:
            inside = [
                fact
                for fact in self.facts_for(behaviour.vessel_key)
                if behaviour.from_ts_ms < fact.event_ts_ms < behaviour.to_ts_ms
            ]
            if behaviour.kind is BehaviourKind.DARK_GAP and inside:
                problems.append(
                    f"behaviour {behaviour.behaviour_id} declares a dark gap but "
                    f"{len(inside)} facts fall inside it"
                )
            if behaviour.kind is BehaviourKind.PROVIDER_OUTAGE and not inside:
                problems.append(
                    f"behaviour {behaviour.behaviour_id} declares a provider outage but the hull "
                    "generated no facts inside it, so nothing was withheld"
                )
            if behaviour.kind is BehaviourKind.UNDERWAY and not inside:
                problems.append(
                    f"behaviour {behaviour.behaviour_id} declares traffic but generated no facts"
                )
        return problems

    def _warmup_problems(self) -> list[str]:
        """Check each hull's warm-up facts arrived first, in order and unperturbed."""
        problems: list[str] = []
        by_fact: dict[str, list[TruthDelivery]] = {}
        for delivery in self._deliveries:
            by_fact.setdefault(delivery.fact_id, []).append(delivery)
        for vessel in self._vessels.values():
            warmup = self.facts_for(vessel.vessel_key)[: vessel.warmup_facts]
            previous_seq = -1
            for fact in warmup:
                deliveries = by_fact.get(fact.fact_id, [])
                if len(deliveries) != 1:
                    problems.append(
                        f"hull {vessel.vessel_key} warm-up fact {fact.sequence} was delivered "
                        f"{len(deliveries)} times; it must arrive exactly once"
                    )
                    continue
                only = deliveries[0]
                if only.faults:
                    problems.append(
                        f"hull {vessel.vessel_key} warm-up fact {fact.sequence} carries faults "
                        f"{only.faults}; the hull would never become trusted"
                    )
                if only.delivery_seq <= previous_seq:
                    problems.append(
                        f"hull {vessel.vessel_key} warm-up facts arrived out of order at "
                        f"sequence {only.delivery_seq}"
                    )
                previous_seq = only.delivery_seq
        return problems

    # --- persistence ----------------------------------------------------------------------

    def write(self, directory: Path) -> Path:
        """Write the ledger to *directory* as one JSONL file per table plus a manifest.

        Returns:
            The manifest path. The manifest carries the chain head, so a ledger whose tables were
            edited on disk can be detected without reloading the whole run.
        """
        directory.mkdir(parents=True, exist_ok=True)
        for name, rows in self.tables().items():
            _write_jsonl(directory / f"{name}.jsonl", rows)
        _write_jsonl(directory / "_chain.jsonl", self._chain)
        manifest = directory / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "scenario": self._scenario,
                    "seed": self._seed,
                    "truth_schema_version": TRUTH_SCHEMA_VERSION,
                    "entries": len(self._chain),
                    "head": self.chain_digest,
                    "digest": self.digest(),
                    "fact_count": len(self._facts),
                    "delivery_count": len(self._deliveries),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        return manifest

    # --- internals ------------------------------------------------------------------------

    def _append(self, kind: str, row: Mapping[str, Any]) -> str:
        """Append one hash-chained entry and return the new head.

        The entry kind and its ordinal go *inside* the hashed payload, so reordering the ledger or
        relabelling an entry breaks the chain exactly as editing a field does.
        """
        payload = {"kind": kind, "index": len(self._chain), "row": dict(row)}
        previous = self.head
        row_hash = hash_chain(previous, payload)
        self._chain.append({"prev_hash": previous, "row_hash": row_hash, "payload": payload})
        return row_hash


def _write_jsonl(
    path: Path, rows: Sequence[Mapping[str, Any]] | Iterable[Mapping[str, Any]]
) -> None:
    """Write rows as one compact JSON object per line."""
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
