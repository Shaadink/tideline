"""What a sanctions adapter is, and what it hands to the ledger (feature M1).

Each list is published in its own format - OFAC's XML, OFSI's CSV, the EU's and the UN's XML -
and each has its own idea of what a subject key, a programme and a listing date are. An adapter
knows one of those formats and nothing else. It turns a downloaded file into
:class:`~tideline.reference.sanctions.models.SanctionsAssertion` rows and reports what it could
not parse.

The discipline is the ingest boundary's, for the ingest boundary's reason: **every entry in the
file reaches exactly one outcome**. An entry that is neither parsed nor rejected is a designation
TIDELINE silently failed to know about, and from the outside that is indistinguishable from a
subject who was never listed. :class:`ParseResult` therefore counts both and refuses to add up
wrongly.

The snapshot carries its own fidelity rather than taking it from the source registry. A file
downloaded from the publisher is an ``OFFICIAL_REGISTER``; the same format produced by a fixture
or the demo generator is ``SYNTHETIC``, and has to say so wherever it is shown (architecture rule
9). Deciding that from the list id alone would let generated data inherit an official label.
"""

from __future__ import annotations

import abc
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

from tideline.common.errors import ProofFailure, TidelineError
from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity, source_for
from tideline.common.timeutil import SENTINEL_END_MS, to_epoch_ms
from tideline.entity.imo_checksum import is_valid_imo
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
    assertion_id,
    sort_assertions,
)

#: Date formats the published lists actually use, in the order they are tried.
DATE_FORMATS: Final[tuple[str, ...]] = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%Y/%m/%d",
    "%m/%d/%Y",
)


class SanctionsParseError(TidelineError):
    """A sanctions file could not be read at all."""

    code = "sanctions_parse_error"


@dataclass(frozen=True, slots=True)
class SanctionsSnapshot:
    """One downloaded publication of one list, with the evidence of what it was.

    The body is kept as bytes, not text: the hash has to be of the file as published, and a
    decoding choice made on the way in would change it.
    """

    list_id: ListId
    body: bytes
    fetched_ts_ms: int
    fidelity: SourceFidelity = SourceFidelity.OFFICIAL_REGISTER
    published_ms: int | None = None
    origin: str = ""

    @property
    def digest(self) -> str:
        """sha256 of the file exactly as published. The evidence behind every row."""
        return sha256_hex(self.body)

    @property
    def text(self) -> str:
        """The body decoded as UTF-8, tolerating the stray bad byte these files carry."""
        return self.body.decode("utf-8-sig", errors="replace")

    @property
    def is_synthetic(self) -> bool:
        """True when this snapshot was generated rather than downloaded."""
        return self.fidelity is SourceFidelity.SYNTHETIC

    @classmethod
    def from_path(
        cls,
        path: Path,
        *,
        list_id: ListId,
        fetched_ts_ms: int,
        fidelity: SourceFidelity = SourceFidelity.SYNTHETIC,
        published_ms: int | None = None,
    ) -> SanctionsSnapshot:
        """Read a snapshot from disk.

        The fidelity defaults to ``SYNTHETIC`` here deliberately: a file on this machine is a
        fixture or a cached copy until something that actually downloaded it says otherwise.
        """
        return cls(
            list_id=list_id,
            body=path.read_bytes(),
            fetched_ts_ms=fetched_ts_ms,
            fidelity=fidelity,
            published_ms=published_ms,
            origin=str(path),
        )

    def to_row(self) -> dict[str, Any]:
        """Return the provenance row recorded alongside the ingest."""
        return {
            "list_id": str(self.list_id),
            "snapshot_hash": self.digest,
            "bytes": len(self.body),
            "fetched_ts_ms": self.fetched_ts_ms,
            "published_ms": self.published_ms,
            "fidelity": str(self.fidelity),
            "origin": self.origin,
        }


@dataclass(frozen=True, slots=True)
class SubjectEntry:
    """One designation as the publisher stated it, before it becomes an assertion.

    Deliberately flat and permissive: an adapter's job is to read a format, not to judge a
    designation. Validation happens once, when the assertion is built.
    """

    subject_key: str
    subject_name: str
    subject_type: SubjectType = SubjectType.UNKNOWN
    programme: str = "UNSPECIFIED"
    measure: Measure = Measure.ASSET_FREEZE
    aliases: tuple[str, ...] = ()
    imo: int | None = None
    mmsi: int | None = None
    call_sign: str | None = None
    flag: str | None = None
    country: str | None = None
    date_of_birth: str | None = None
    linked_entities: tuple[str, ...] = ()
    legal_basis: str | None = None
    remarks: str | None = None
    valid_from_ms: int | None = None
    valid_to_ms: int = SENTINEL_END_MS
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RejectedEntry:
    """An entry the adapter could not turn into an assertion, and why."""

    index: int
    reason: str
    detail: str
    raw: Mapping[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        """Return the quarantine row form."""
        return {
            "index": self.index,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ParseResult:
    """What one parse produced. Every entry in the file falls into exactly one count."""

    list_id: ListId
    snapshot_hash: str
    seen: int
    assertions: tuple[SanctionsAssertion, ...] = ()
    rejected: tuple[RejectedEntry, ...] = ()
    duplicates: int = 0

    @property
    def accounted(self) -> int:
        """How many entries reached an outcome."""
        return len(self.assertions) + len(self.rejected) + self.duplicates

    @property
    def unaccounted(self) -> int:
        """Entries with no outcome. Must always be zero."""
        return self.seen - self.accounted

    def assert_conserved(self) -> None:
        """Check every entry in the file reached an outcome.

        Raises:
            ProofFailure: if an entry was neither parsed, rejected nor counted as a duplicate.
        """
        if self.unaccounted != 0:
            raise ProofFailure(
                "a sanctions parse did not account for every entry",
                list_id=str(self.list_id),
                seen=self.seen,
                accounted=self.accounted,
                unaccounted=self.unaccounted,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "list_id": str(self.list_id),
            "snapshot_hash": self.snapshot_hash,
            "seen": self.seen,
            "parsed": len(self.assertions),
            "rejected": len(self.rejected),
            "duplicates": self.duplicates,
            "unaccounted": self.unaccounted,
        }


class SanctionsAdapter(abc.ABC):
    """Turns one published list into assertions.

    Subclasses implement :meth:`entries`, which is pure format work. Everything else - identity,
    provenance, both time axes, conservation - happens here, once, so no list can quietly do it
    differently.
    """

    #: The list this adapter reads.
    list_id: ListId

    @property
    def source(self) -> str:
        """The registered source id, which is the list id for every real list."""
        return str(self.list_id)

    @property
    def licence_id(self) -> str:
        """The licence every row from this list carries."""
        return source_for(self.source).licence_id

    @abc.abstractmethod
    def entries(self, snapshot: SanctionsSnapshot) -> Iterator[SubjectEntry | RejectedEntry]:
        """Yield one item per entry in the file: parsed, or rejected with a reason.

        Yielding exactly one item per entry is what makes the conservation count meaningful, so
        an adapter that cannot read an entry yields a :class:`RejectedEntry` rather than skipping
        it.
        """

    def parse(
        self,
        snapshot: SanctionsSnapshot,
        *,
        system_ts_ms: int | None = None,
    ) -> ParseResult:
        """Parse a snapshot into assertions.

        Args:
            snapshot: the downloaded publication.
            system_ts_ms: when TIDELINE learned this. Defaults to when the file was fetched,
                which is the honest answer for a daily ingest and makes a replay reproducible.

        Returns:
            A result that accounts for every entry in the file.
        """
        if snapshot.list_id is not self.list_id:
            raise SanctionsParseError(
                "snapshot belongs to a different list",
                expected=str(self.list_id),
                got=str(snapshot.list_id),
            )
        known_from = snapshot.fetched_ts_ms if system_ts_ms is None else system_ts_ms
        digest = snapshot.digest
        seen = 0
        parsed: dict[str, SanctionsAssertion] = {}
        rejected: list[RejectedEntry] = []
        duplicates = 0

        for index, item in enumerate(self.entries(snapshot)):
            seen += 1
            if isinstance(item, RejectedEntry):
                rejected.append(item)
                continue
            try:
                assertion = self._assertion(
                    item, snapshot=snapshot, digest=digest, known_from=known_from
                )
            except (ValueError, TypeError) as exc:
                rejected.append(
                    RejectedEntry(
                        index=index,
                        reason="invalid_entry",
                        detail=str(exc),
                        raw=item.raw,
                    )
                )
                continue
            if assertion.assertion_id in parsed:
                # The same subject, programme and listing date twice in one file. Publishers do
                # this; it is one fact stated twice, not two designations.
                duplicates += 1
                continue
            parsed[assertion.assertion_id] = assertion

        result = ParseResult(
            list_id=self.list_id,
            snapshot_hash=digest,
            seen=seen,
            assertions=sort_assertions(tuple(parsed.values())),
            rejected=tuple(rejected),
            duplicates=duplicates,
        )
        result.assert_conserved()
        return result

    def _assertion(
        self,
        entry: SubjectEntry,
        *,
        snapshot: SanctionsSnapshot,
        digest: str,
        known_from: int,
    ) -> SanctionsAssertion:
        """Build one validated assertion from a parsed entry."""
        valid_from = entry.valid_from_ms
        if valid_from is None:
            # No listing date published. The honest fallback is the publication itself: we know
            # the designation was in force when the list that carries it was published, and we do
            # not know it was in force before that.
            valid_from = snapshot.published_ms or snapshot.fetched_ts_ms
        return SanctionsAssertion(
            assertion_id=assertion_id(
                list_id=str(self.list_id),
                subject_key=entry.subject_key,
                programme=entry.programme,
                valid_from_ms=valid_from,
                snapshot_hash=digest,
            ),
            list_id=self.list_id,
            snapshot_hash=digest,
            snapshot_published_ms=snapshot.published_ms,
            subject_key=entry.subject_key,
            subject_type=entry.subject_type,
            subject_name=entry.subject_name,
            subject_aliases=entry.aliases,
            imo=entry.imo,
            mmsi=entry.mmsi,
            call_sign=entry.call_sign,
            flag=entry.flag,
            country=entry.country,
            date_of_birth=entry.date_of_birth,
            linked_entities=entry.linked_entities,
            programme=entry.programme,
            measure=entry.measure,
            legal_basis=entry.legal_basis,
            remarks=entry.remarks,
            valid_from_ms=valid_from,
            valid_to_ms=entry.valid_to_ms,
            system_from_ms=known_from,
            system_to_ms=SENTINEL_END_MS,
            source=self.source,
            source_fidelity=snapshot.fidelity,
            licence=self.licence_id,
            raw_entry=dict(entry.raw) or None,
        )


# --- shared field helpers ---------------------------------------------------------------------


def parse_date_ms(value: str | None) -> int | None:
    """Parse a published date into epoch milliseconds, or None when it is absent or unreadable.

    Sanctions lists state dates in whatever their publisher's house style is, and a date nobody
    can parse is not a reason to lose a designation: the caller falls back to the publication
    date and says so.
    """
    text = (value or "").strip()
    if not text:
        return None
    for pattern in DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, pattern).replace(tzinfo=UTC)
        except ValueError:
            continue
        return to_epoch_ms(parsed)
    try:
        parsed_date = date.fromisoformat(text[:10])
    except ValueError:
        return None
    # tzinfo matters: ``datetime.combine`` produces a naive instant, and ``to_epoch_ms`` refuses
    # one. The UN list states its dates as "2015-07-01T00:00:00", so without this the whole
    # publication fails on its first dated designation (D-108).
    return to_epoch_ms(datetime.combine(parsed_date, datetime.min.time(), tzinfo=UTC))


def guard_xml(body: bytes) -> None:
    """Refuse XML that declares entities or a document type.

    None of these publishers emit a DTD, and an entity declaration in a file that should not have
    one is either a corrupted download or an expansion attack: the stdlib parser expands internal
    entities, so a few lines can become gigabytes. Refusing the declaration outright is a
    stronger guarantee than a size limit and needs no third-party parser.

    Raises:
        SanctionsParseError: if the body declares a doctype or an entity.
    """
    head = body[:8192].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in body.upper():
        raise SanctionsParseError(
            "sanctions XML declares a doctype or entity; refusing to parse",
            bytes=len(body),
        )


def clean_text(value: Any) -> str | None:
    """Return a trimmed, whitespace-collapsed string, or None for a blank."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def parse_imo(value: Any) -> int | None:
    """Parse an IMO number from a published field, or None when it is absent or malformed.

    Lists write IMO numbers as "IMO 9123453", "9123453" and occasionally with a stray letter.
    The checksum is *not* applied here: a list that publishes a bad IMO has still published it,
    and dropping it would lose the only join key that entry had. The entity module checks the
    checksum and grades the match accordingly (feature M5).
    """
    text = clean_text(value)
    if text is None:
        return None
    digits = "".join(character for character in text if character.isdigit())
    if len(digits) != 7:
        return None
    number = int(digits)
    return number if 1_000_000 <= number <= 9_999_999 else None


def parse_mmsi(value: Any) -> int | None:
    """Parse an MMSI from a published field, or None when it is absent or malformed."""
    text = clean_text(value)
    if text is None:
        return None
    digits = "".join(character for character in text if character.isdigit())
    if not digits or len(digits) > 9:
        return None
    number = int(digits)
    return number if 1 <= number <= 999_999_999 else None


#: Flag-state names the published lists use, with their ISO 3166-1 alpha-2 codes. The
#: ledger stores a code, not a country name, so a name that is not in here stays null
#: rather than being guessed at; the publisher's own text is kept in ``raw_entry``
#: either way. Deliberately small: it covers the flags that actually appear on
#: designated hulls in OFAC's and the UK's publications (D-110).
FLAG_CODES: Final[Mapping[str, str]] = {
    "panama": "PA",
    "liberia": "LR",
    "marshall islands": "MH",
    "cook islands": "CK",
    "comoros": "KM",
    "gabon": "GA",
    "palau": "PW",
    "cameroon": "CM",
    "tanzania": "TZ",
    "united republic of tanzania": "TZ",
    "sierra leone": "SL",
    "togo": "TG",
    "barbados": "BB",
    "belize": "BZ",
    "russia": "RU",
    "russian federation": "RU",
    "iran": "IR",
    "iran, islamic republic of": "IR",
    "north korea": "KP",
    "korea, north": "KP",
    "venezuela": "VE",
    "syria": "SY",
    "cuba": "CU",
    "china": "CN",
    "hong kong": "HK",
    "singapore": "SG",
    "malta": "MT",
    "cyprus": "CY",
    "greece": "GR",
    "turkey": "TR",
    "united arab emirates": "AE",
    "india": "IN",
    "vietnam": "VN",
    "guyana": "GY",
    "san marino": "SM",
    "eswatini": "SZ",
    "guinea-bissau": "GW",
    "sao tome and principe": "ST",
    "djibouti": "DJ",
    "equatorial guinea": "GQ",
    "honduras": "HN",
    "mongolia": "MN",
    "niue": "NU",
    "saint kitts and nevis": "KN",
    "vanuatu": "VU",
    "south korea": "KR",
    "korea, south": "KR",
    "st kitts and nevis": "KN",
    "cambodia": "KH",
    "dominica": "DM",
    "antigua and barbuda": "AG",
    "thailand": "TH",
    "kiribati": "KI",
    "japan": "JP",
    "italy": "IT",
    "the gambia": "GM",
    "gambia": "GM",
    "philippines": "PH",
    "malaysia": "MY",
    "guinea": "GN",
    "oman": "OM",
    "norway": "NO",
    "mozambique": "MZ",
    "st vincent": "VC",
    "saint vincent and the grenadines": "VC",
    "sri lanka": "LK",
}


def flag_code(name: str | None) -> str | None:
    """Return the ISO code for a flag state, or None when the value is not one we are sure of.

    Takes either a country name or a code the publisher already wrote as one: some UK extracts
    carry "PA" where others carry "Panama", and a cell that is already an alpha-2 code needs no
    lookup. Anything else stays null rather than being guessed at.
    """
    text = clean_text(name)
    if text is None:
        return None
    if len(text) == 2 and text.isalpha():
        return text.upper()
    return FLAG_CODES.get(text.casefold())


def hull_imo(value: Any) -> int | None:
    """Return *value* as a ship's IMO number, or None when it is not one.

    IMO issues two kinds of seven-digit number: one for hulls and one for **companies and
    registered owners**. Publishers write both under a label that says "IMO", and the EU goes
    further and calls the company number ``identificationTypeCode="imo"``,
    ``"IMO (vessel identification)"``, on a record whose subject is plainly a shipping company.
    Twenty-six of the thirty such numbers in the EU's December 2026 publication were companies;
    fifteen of the seventeen in the UN's were (D-112, D-117).

    The hull check digit separates them: company numbers do not satisfy it and hulls do. So a
    number read from a subject that the publisher has *not* typed as a vessel is accepted as a
    hull only when it checks out. On a record the publisher typed as a vessel, use
    :func:`parse_imo` instead and keep what was published, bad check digit and all: there the
    publisher has stated what the number is, and dropping it would lose the entry's only join
    key over a typo.
    """
    number = parse_imo(value)
    return number if is_valid_imo(number) else None


def unique(values: Sequence[str | None]) -> tuple[str, ...]:
    """Return the non-empty values, de-duplicated, in first-seen order."""
    seen: dict[str, None] = {}
    for value in values:
        text = clean_text(value)
        if text is not None:
            seen.setdefault(text, None)
    return tuple(seen)
