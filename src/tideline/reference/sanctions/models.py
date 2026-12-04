"""One bitemporal sanctions assertion (features M1 and M4, architecture rule 2).

An assertion is never "entity X is sanctioned". It is "list L, as published at ``valid_from_ms``
and as known to us from ``system_from_ms``, says that subject X is designated under programme P".
That distinction is the product: it is what lets TIDELINE answer *what did we know at system time
S about valid time T*, which is the question a bank's audit asks after a payment it should not
have made.

Field semantics come from ``contracts/sanctions_assertion.v1.yaml``; this module is the in-memory
representation of that contract.

Two decisions are worth stating here:

* **The identity excludes both system times.** ``assertion_id`` is derived from the list, the
  subject, the programme, the valid-from and the snapshot hash. Re-ingesting the same publication
  therefore produces the same id and is a duplicate, not a new fact, however many times it is
  replayed. When the publisher changes something, the snapshot hash changes with it, so the
  correction is a different assertion that *restates* the first - which is exactly what a
  restatement is.
* **Names are carried, keys are joined.** A designated vessel is matched on IMO where the list
  gives one, never on its name; names are for the fuzzy screening layer, which is allowed to be
  wrong and is scored accordingly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tideline.common.hashing import sha256_text
from tideline.common.licences import SourceFidelity, source_for
from tideline.common.timeutil import SENTINEL_END_MS

#: Separator for the identity hash; the same one the rest of TIDELINE hashes with.
_FIELD_SEPARATOR: Final[str] = "|"
#: Length of an assertion id, as the contract fixes it.
ASSERTION_ID_LENGTH: Final[int] = 32


class ListId(StrEnum):
    """The sanctions lists TIDELINE ingests. All free, all official publications."""

    OFAC_SDN = "ofac_sdn"
    OFAC_CONS = "ofac_cons"
    UK_SANCTIONS = "uk_sanctions"
    EU_SANCTIONS = "eu_sanctions"
    UN_SANCTIONS = "un_sanctions"

    @property
    def publisher(self) -> str:
        """Who publishes this list."""
        return _PUBLISHERS[self]


_PUBLISHERS: Final[Mapping[ListId, str]] = {
    ListId.OFAC_SDN: "US Treasury OFAC",
    ListId.OFAC_CONS: "US Treasury OFAC",
    ListId.UK_SANCTIONS: "UK OFSI",
    ListId.EU_SANCTIONS: "European Commission",
    ListId.UN_SANCTIONS: "UN Security Council",
}


class SubjectType(StrEnum):
    """What kind of thing is designated."""

    VESSEL = "VESSEL"
    PERSON = "PERSON"
    ENTITY = "ENTITY"
    AIRCRAFT = "AIRCRAFT"
    UNKNOWN = "UNKNOWN"

    @property
    def is_person(self) -> bool:
        """True for subjects whose fields carry personal data."""
        return self is SubjectType.PERSON


class Measure(StrEnum):
    """What the designation actually does."""

    ASSET_FREEZE = "ASSET_FREEZE"
    TRAVEL_BAN = "TRAVEL_BAN"
    SECTORAL = "SECTORAL"
    PORT_BAN = "PORT_BAN"
    VESSEL_BLOCKING = "VESSEL_BLOCKING"
    OTHER = "OTHER"


class RestatementReason(StrEnum):
    """Why a published assertion was corrected.

    Part of the audit record, not a log message: an investigator asking why yesterday's screening
    answer differs from today's is entitled to a machine-readable reason.
    """

    PUBLISHER_CORRECTION = "PUBLISHER_CORRECTION"
    DELISTING = "DELISTING"
    AMENDMENT = "AMENDMENT"
    INGEST_ERROR = "INGEST_ERROR"
    LATE_PUBLICATION = "LATE_PUBLICATION"

    @property
    def ends_validity(self) -> bool:
        """True for the reason that ends the fact in the world rather than our record of it."""
        return self is RestatementReason.DELISTING


def assertion_id(
    *,
    list_id: str,
    subject_key: str,
    programme: str,
    valid_from_ms: int,
    snapshot_hash: str,
) -> str:
    """Return the deterministic id of one assertion.

    The snapshot hash is part of the identity on purpose. Two publications that say the same thing
    collapse to one assertion; a publication that changed anything is a new assertion that
    restates the old, and the hash is the evidence of which file it came from.
    """
    parts = (list_id, subject_key, programme, str(valid_from_ms), snapshot_hash)
    return sha256_text(_FIELD_SEPARATOR.join(parts))[:ASSERTION_ID_LENGTH]


class SanctionsAssertion(BaseModel):
    """One designation fact, carrying both time axes and its evidence."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )

    # --- identity and evidence ---
    assertion_id: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    list_id: ListId
    snapshot_hash: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    snapshot_published_ms: int | None = None

    # --- subject ---
    subject_key: str = Field(min_length=1, max_length=128)
    subject_type: SubjectType
    subject_name: str = Field(min_length=1, max_length=400)
    subject_aliases: tuple[str, ...] = ()
    imo: int | None = Field(default=None, ge=1_000_000, le=9_999_999)
    mmsi: int | None = Field(default=None, ge=1, le=999_999_999)
    call_sign: str | None = Field(default=None, max_length=16)
    flag: str | None = Field(default=None, max_length=3)
    country: str | None = Field(default=None, max_length=3)
    date_of_birth: str | None = Field(default=None, max_length=32)
    linked_entities: tuple[str, ...] = ()

    # --- designation ---
    programme: str = Field(min_length=1, max_length=120)
    measure: Measure = Measure.ASSET_FREEZE
    legal_basis: str | None = Field(default=None, max_length=400)
    remarks: str | None = Field(default=None, max_length=4000)

    # --- valid time: when the fact was true in the world ---
    valid_from_ms: int
    valid_to_ms: int = SENTINEL_END_MS

    # --- system time: when TIDELINE believed it ---
    system_from_ms: int
    system_to_ms: int = SENTINEL_END_MS
    restates_assertion_id: str | None = Field(
        default=None, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$"
    )
    restatement_reason: RestatementReason | None = None

    # --- provenance (architecture rule 10) ---
    source: str
    source_fidelity: SourceFidelity
    licence: str
    raw_entry: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        """Check both axes run forwards and the provenance is registered.

        Raises:
            ValueError: if either interval ends before it starts, or the source is unregistered.
        """
        if self.valid_to_ms <= self.valid_from_ms:
            raise ValueError(
                f"valid time ends before it starts: {self.valid_from_ms} >= {self.valid_to_ms}"
            )
        if self.system_to_ms <= self.system_from_ms:
            raise ValueError(
                f"system time ends before it starts: {self.system_from_ms} >= {self.system_to_ms}"
            )
        source_for(self.source)  # raises LicenceError when unknown
        if self.date_of_birth is not None and not self.subject_type.is_person:
            raise ValueError("date_of_birth is only meaningful for a PERSON subject")
        return self

    @property
    def is_current_belief(self) -> bool:
        """True while this row is what TIDELINE currently believes."""
        return self.system_to_ms == SENTINEL_END_MS

    @property
    def is_in_force(self) -> bool:
        """True while the designation itself has no end, as this assertion knows it."""
        return self.valid_to_ms == SENTINEL_END_MS

    def is_in_force_at(self, at_ms: int) -> bool:
        """True when the designation was in force at *at_ms* in valid time.

        Half-open, ``[valid_from, valid_to)``, as every interval in TIDELINE is: a designation
        that ends at midnight is not in force at midnight, and the row that replaces it is. Two
        rows that both claimed the same instant would double-count a vessel's exposure.
        """
        return self.valid_from_ms <= at_ms < self.valid_to_ms

    @property
    def is_synthetic(self) -> bool:
        """True when this row came from generated data and must be labelled as such."""
        return self.source_fidelity is SourceFidelity.SYNTHETIC

    @property
    def identity(self) -> tuple[str, str, str]:
        """The ledger's grain: one list, one subject, one programme."""
        return (str(self.list_id), self.subject_key, self.programme)

    def vessel_keys(self) -> tuple[str, ...]:
        """Every key this assertion can be joined to a vessel by, strongest first.

        A name is never a key. The screening layer may match on names, but it does so knowing the
        answer is a probability; a ledger join that used a name would make a false positive look
        like a fact.
        """
        keys: list[str] = []
        if self.imo is not None:
            keys.append(f"imo:{self.imo}")
        if self.mmsi is not None:
            keys.append(f"mmsi:{self.mmsi}")
        return tuple(keys)

    def to_row(self) -> dict[str, Any]:
        """Return the Delta/Postgres row form."""
        return {
            "assertion_id": self.assertion_id,
            "list_id": str(self.list_id),
            "snapshot_hash": self.snapshot_hash,
            "snapshot_published_ms": self.snapshot_published_ms,
            "subject_key": self.subject_key,
            "subject_type": str(self.subject_type),
            "subject_name": self.subject_name,
            "subject_aliases": list(self.subject_aliases),
            "imo": self.imo,
            "mmsi": self.mmsi,
            "call_sign": self.call_sign,
            "flag": self.flag,
            "country": self.country,
            "date_of_birth": self.date_of_birth,
            "linked_entities": list(self.linked_entities),
            "programme": self.programme,
            "measure": str(self.measure),
            "legal_basis": self.legal_basis,
            "remarks": self.remarks,
            "valid_from_ms": self.valid_from_ms,
            "valid_to_ms": self.valid_to_ms,
            "system_from_ms": self.system_from_ms,
            "system_to_ms": self.system_to_ms,
            "restates_assertion_id": self.restates_assertion_id,
            "restatement_reason": (
                None if self.restatement_reason is None else str(self.restatement_reason)
            ),
            "source": self.source,
            "source_fidelity": str(self.source_fidelity),
            "licence": self.licence,
        }

    def substance(self) -> dict[str, Any]:
        """What this assertion *says*, with no bookkeeping in it.

        Excludes both system times, the restatement trail and the snapshot it came from, so two
        publications that assert the same designation compare equal. That comparison is what lets
        a daily re-ingest report honestly that nothing changed.
        """
        row = self.to_row()
        for key in (
            "assertion_id",
            "snapshot_hash",
            "snapshot_published_ms",
            "system_from_ms",
            "system_to_ms",
            "restates_assertion_id",
            "restatement_reason",
        ):
            row.pop(key)
        return row


def sort_assertions(assertions: Sequence[SanctionsAssertion]) -> tuple[SanctionsAssertion, ...]:
    """Return assertions in a deterministic order: list, subject, programme, then both axes."""
    return tuple(
        sorted(
            assertions,
            key=lambda item: (
                str(item.list_id),
                item.subject_key,
                item.programme,
                item.valid_from_ms,
                item.system_from_ms,
                item.assertion_id,
            ),
        )
    )
