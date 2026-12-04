"""What a screening question is, and what an answer is allowed to claim (feature M8).

A bank sends a hull and asks whether it may proceed. The answer is the most consequential thing
this product emits, so the shapes here are built around one distinction that most screening APIs
blur:

**An identifier match is a fact. A name match is a lead.**

An IMO number is issued once and never reused, so an exact IMO hit against a published list is a
statement about the world. A name resemblance is a statement about two strings - "NORDIC EMBER"
against "NORDIK AMBER" - and shipping names are short, transliterated from several scripts and
routinely reused. A product that returns both as "MATCH" with a confidence number teaches its
customers to treat 0.91 as a decision, and the first false positive that stops a legitimate cargo
is the customer's problem, not the vendor's.

So :class:`Decision` has four values and the rules between them are enforced in code, not left to
a caller's judgement: a subject identified only by name can reach ``POSSIBLE_MATCH`` and never
``MATCH``; a subject with no usable identifier at all returns ``INSUFFICIENT_DATA`` rather than
``CLEAR``, because "we could not look" and "we looked and found nothing" are different answers and
only one of them is a clean bill of health.

Every answer carries both time axes, the policy version that produced it, and the caveats that
apply - so the same question asked again a year later returns the same answer, and a customer who
acted on one can show what they were told.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import iso
from tideline.entity.imo_checksum import is_valid_imo, normalise_imo
from tideline.reference.sanctions.models import ListId, Measure

#: The version of the screening rules themselves. Bumped when a rule changes what an answer
#: means, so an answer can be reproduced against the rules that produced it.
SCREENING_POLICY: Final[str] = "screen/1"

#: Below this, a name resemblance is not reported at all.
NAME_THRESHOLD: Final[float] = 0.88

#: At or above this, a name resemblance is reported as strong - still a lead, never a match.
NAME_STRONG: Final[float] = 0.95

#: The most subjects one batch may carry. A limit is kinder than a timeout: a customer with
#: 50,000 hulls pages, and knows they are paging.
MAX_BATCH: Final[int] = 1_000


class ScreeningError(TidelineError):
    """A screening request could not be answered."""

    code = "screening_error"


class MatchBasis(StrEnum):
    """Why a subject was matched to a designation.

    Ordered by what it is worth as evidence, and that ordering is used: an answer's decision is
    derived from its strongest basis, never from the number of weak ones.
    """

    #: An exact IMO hull number match. The strongest basis there is: IMO numbers are issued once
    #: and are never reassigned, so this is a statement about a ship.
    IMO = "IMO"
    #: An exact MMSI match. Strong, but MMSIs are reassigned when a vessel re-flags and are
    #: trivially spoofed, so it is corroboration rather than identity.
    MMSI = "MMSI"
    #: The names are identical after normalisation. Still only a name.
    NAME_EXACT = "NAME_EXACT"
    #: The names resemble each other. A lead.
    NAME_FUZZY = "NAME_FUZZY"
    #: An ownership or management path reaches a designated party. A lead about a company, not a
    #: finding about a hull.
    OWNERSHIP = "OWNERSHIP"

    @property
    def identifies_a_hull(self) -> bool:
        """True when this basis is about the ship rather than about a string or a company."""
        return self in (MatchBasis.IMO, MatchBasis.MMSI)

    @property
    def rank(self) -> int:
        """How strong this basis is, 0 strongest."""
        return list(MatchBasis).index(self)


class Decision(StrEnum):
    """What a customer is told."""

    #: Nothing in the lists we hold names this subject, and we had enough to look properly.
    CLEAR = "CLEAR"
    #: Something resembles this subject, or reaches it through a company. A person must look.
    POSSIBLE_MATCH = "POSSIBLE_MATCH"
    #: A published list names this hull, identified by a number that identifies ships.
    MATCH = "MATCH"
    #: We could not look: no usable identifier, or a name too short to screen on. **Not** a clean
    #: result, and never rendered as one.
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"

    @property
    def needs_a_person(self) -> bool:
        """True when the answer is not safe to act on automatically."""
        return self in (Decision.POSSIBLE_MATCH, Decision.MATCH, Decision.INSUFFICIENT_DATA)

    @property
    def is_clean(self) -> bool:
        """True only for CLEAR. Written out so no caller has to decide what counts as clean."""
        return self is Decision.CLEAR


@dataclass(frozen=True, slots=True)
class Subject:
    """What a customer asked about."""

    #: The customer's own reference, echoed back untouched so they can join the answer to their
    #: record. Never used in any matching.
    client_ref: str = ""
    imo: int | None = None
    mmsi: int | None = None
    name: str | None = None
    flag: str | None = None

    def __post_init__(self) -> None:
        """Normalise the IMO, keeping what the customer sent.

        Raises:
            ScreeningError: if the IMO is present and is not seven digits. A number that cannot
                be an IMO is a data error worth telling the customer about, not something to
                silently ignore and then report the hull as clear.
        """
        if self.imo is not None:
            parsed = normalise_imo(self.imo)
            if parsed is None:
                raise ScreeningError(
                    "the IMO number given is not seven digits",
                    imo=self.imo,
                    client_ref=self.client_ref,
                )
            object.__setattr__(self, "imo", parsed)

    @property
    def imo_is_valid(self) -> bool:
        """True when the IMO passes its own check digit."""
        return self.imo is not None and is_valid_imo(self.imo)

    @property
    def vessel_key(self) -> str:
        """The key this subject screens under, strongest identifier first."""
        if self.imo_is_valid and self.imo is not None:
            return f"imo:{self.imo}"
        if self.mmsi is not None:
            return f"mmsi:{self.mmsi}"
        return f"name:{(self.name or '').strip().casefold()}"

    @property
    def screenable(self) -> bool:
        """True when there is enough here to look properly.

        A name shorter than four characters is deliberately not screenable: at that length a
        fuzzy comparison matches most of the fleet, and a page of leads is worse than an honest
        "we could not look".
        """
        if self.imo is not None or self.mmsi is not None:
            return True
        return len((self.name or "").strip()) >= 4

    def digest(self) -> str:
        """A stable digest of what was asked, used in the answer's id."""
        return sha256_hex(
            "|".join(
                [
                    str(self.imo or ""),
                    str(self.mmsi or ""),
                    (self.name or "").strip().casefold(),
                    (self.flag or "").strip().upper(),
                ]
            ).encode()
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form, echoed back with every answer."""
        return {
            "client_ref": self.client_ref,
            "imo": self.imo,
            "imo_check_digit_valid": self.imo_is_valid,
            "mmsi": self.mmsi,
            "name": self.name,
            "flag": self.flag,
            "vessel_key": self.vessel_key,
        }


@dataclass(frozen=True, slots=True)
class Hit:
    """One reason an answer is not CLEAR."""

    basis: MatchBasis
    subject_key: str
    subject_name: str
    #: Which authority named the subject. ``None`` only for an ownership lead whose end node is
    #: not itself a row in the ledger we hold: the path is real, the list is not ours to name,
    #: and inventing one would be the worst available answer.
    list_id: ListId | None = None
    programme: str = ""
    measure: Measure | None = None
    valid_from_ms: int = 0
    assertion_id: str = ""
    #: 1.0 for an exact identifier match; the name score for a resemblance; the path confidence
    #: for an ownership lead. Never presented as a probability of anything.
    confidence: float = 1.0
    matched_value: str = ""
    source: str = ""
    licence: str = ""
    note: str = ""

    @property
    def is_definitive(self) -> bool:
        """True when this hit identifies the hull itself by a number that identifies ships."""
        return self.basis is MatchBasis.IMO

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "basis": self.basis.value,
            "definitive": self.is_definitive,
            "list_id": None if self.list_id is None else str(self.list_id),
            "subject_key": self.subject_key,
            "subject_name": self.subject_name,
            "programme": self.programme,
            "measure": None if self.measure is None else str(self.measure),
            "valid_from_ms": self.valid_from_ms,
            "valid_from": iso(self.valid_from_ms),
            "assertion_id": self.assertion_id,
            "confidence": round(self.confidence, 4),
            "matched_value": self.matched_value,
            "source": self.source,
            "licence": self.licence,
            "note": self.note,
        }


#: The sentences that go with each kind of answer. Held as data, in one place, because this is
#: the wording a customer's compliance file will quote.
EXPLANATIONS: Final[Mapping[Decision, str]] = {
    Decision.CLEAR: (
        "No subject in the sanctions lists TIDELINE holds names this vessel, as at the valid "
        "time asked about and on what was known at the system time asked about."
    ),
    Decision.MATCH: (
        "A published sanctions list names this vessel by IMO number. IMO numbers are issued "
        "once and are not reassigned, so this identifies the hull itself."
    ),
    Decision.POSSIBLE_MATCH: (
        "Something resembles this vessel, or reaches it through an ownership path. This is a "
        "lead for a person to resolve, not a finding that the vessel is designated."
    ),
    Decision.INSUFFICIENT_DATA: (
        "There was not enough identifying information to screen this subject. This is not a "
        "clean result: nothing was ruled out."
    ),
}


def decide(hits: Sequence[Hit], *, screenable: bool) -> Decision:
    """Return the decision implied by *hits*.

    The rule in one place, and the one rule that matters is the second clause: a pile of name
    resemblances never becomes a match. Only a basis that identifies a hull can do that, and only
    IMO identifies a hull well enough - an MMSI hit is corroboration, because MMSIs are
    reassigned on re-flagging and are trivially spoofed.
    """
    if not screenable:
        return Decision.INSUFFICIENT_DATA
    if not hits:
        return Decision.CLEAR
    if any(hit.basis is MatchBasis.IMO for hit in hits):
        return Decision.MATCH
    return Decision.POSSIBLE_MATCH


def result_id(
    *, subject: Subject, as_of_ms: int, known_at_ms: int, policy: str = SCREENING_POLICY
) -> str:
    """Return a deterministic id for one answer.

    Derived from the question rather than generated, so asking the same question twice returns
    the same id, a customer can deduplicate, and a webhook delivered twice is recognisable as the
    same answer rather than as a second one.
    """
    material = "|".join([subject.digest(), str(as_of_ms), str(known_at_ms), policy]).encode()
    return f"scr_{sha256_hex(material)[:32]}"


@dataclass(frozen=True, slots=True)
class ScreeningResult:
    """One answer, with everything needed to reproduce and defend it."""

    result_id: str
    subject: Subject
    decision: Decision
    as_of_ms: int
    known_at_ms: int
    hits: tuple[Hit, ...] = ()
    risk_score: float | None = None
    risk_band: str | None = None
    policy: str = SCREENING_POLICY
    lists_screened: tuple[str, ...] = ()
    caveats: tuple[str, ...] = field(default_factory=tuple)

    @property
    def strongest(self) -> Hit | None:
        """The hit that decided the answer."""
        if not self.hits:
            return None
        return min(self.hits, key=lambda hit: (hit.basis.rank, -hit.confidence))

    @property
    def explanation(self) -> str:
        """The sentence that goes with this decision."""
        return EXPLANATIONS[self.decision]

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns, the webhook carries and the pack records."""
        return {
            "result_id": self.result_id,
            "decision": self.decision.value,
            "clean": self.decision.is_clean,
            "needs_review": self.decision.needs_a_person,
            "explanation": self.explanation,
            "subject": self.subject.to_row(),
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "known_at_ms": self.known_at_ms,
            "known_at": iso(self.known_at_ms),
            "policy": self.policy,
            "lists_screened": list(self.lists_screened),
            "hits": [hit.to_row() for hit in self.hits],
            "risk_score": self.risk_score,
            "risk_band": self.risk_band,
            "caveats": list(self.caveats),
        }


@dataclass(frozen=True, slots=True)
class BatchReceipt:
    """An accounting of one batch: every subject offered reached exactly one answer.

    The same conservation discipline as the streaming lanes, for the same reason: a screening run
    that silently drops a hull tells a customer their portfolio is clean when it was never looked
    at.
    """

    offered: int
    decided: int
    rejected: int
    by_decision: Mapping[str, int] = field(default_factory=dict)

    @property
    def unaccounted(self) -> int:
        """Subjects that reached no answer and no rejection. Must be zero."""
        return self.offered - self.decided - self.rejected

    def assert_conserved(self) -> None:
        """Check nothing was lost.

        Raises:
            ScreeningError: if any subject reached neither an answer nor a rejection.
        """
        if self.unaccounted != 0:
            raise ScreeningError(
                "a screening batch lost subjects",
                offered=self.offered,
                decided=self.decided,
                rejected=self.rejected,
                unaccounted=self.unaccounted,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the row form, published with every batch."""
        return {
            "offered": self.offered,
            "decided": self.decided,
            "rejected": self.rejected,
            "unaccounted": self.unaccounted,
            "by_decision": dict(self.by_decision),
        }


@dataclass(frozen=True, slots=True)
class RejectedSubject:
    """A subject that could not be read at all, and why."""

    index: int
    reason: str
    client_ref: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "index": self.index,
            "client_ref": self.client_ref,
            "reason": self.reason,
            "raw": dict(self.raw),
        }


@dataclass(frozen=True, slots=True)
class BatchResult:
    """Everything one batch produced."""

    results: tuple[ScreeningResult, ...]
    rejected: tuple[RejectedSubject, ...]
    receipt: BatchReceipt
    as_of_ms: int
    known_at_ms: int

    @property
    def needing_review(self) -> tuple[ScreeningResult, ...]:
        """Answers a person has to look at, strongest first."""
        return tuple(
            sorted(
                (item for item in self.results if item.decision.needs_a_person),
                key=lambda item: (item.decision is not Decision.MATCH, item.result_id),
            )
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns."""
        return {
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "known_at_ms": self.known_at_ms,
            "receipt": self.receipt.to_row(),
            "results": [item.to_row() for item in self.results],
            "rejected": [item.to_row() for item in self.rejected],
            "needing_review": len(self.needing_review),
        }
