"""UN: the Security Council consolidated list (feature M1).

The UN publishes one XML document with ``INDIVIDUALS`` and ``ENTITIES`` sections. Each entry has
a ``DATAID`` - the publisher's own stable key - a ``UN_LIST_TYPE`` naming the committee
(``DPRK``, ``Iran``, ``Libya`` and so on), a ``REFERENCE_NUMBER`` and a ``LISTED_ON`` date.

The maritime part is the awkward part. The UN does not publish a vessel section or an IMO field:
designated ships appear as entities whose ``COMMENTS1`` text names them, with the IMO number
written in prose - "a.k.a. ... IMO 9123453", "IMO Number: 9123453". The IMO is therefore
extracted with a pattern over the free text, and an entry whose comments mention a ship without a
readable IMO stays an entity with no join key rather than being guessed at. Over-reading here
would attach a UN designation to the wrong hull, which is the single most damaging mistake this
system can make.

Reproducible with attribution under the UN's terms of use; see ``common/licences.py``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any, Final
from xml.etree import ElementTree

from defusedxml.ElementTree import fromstring as parse_xml

from tideline.entity.imo_checksum import is_valid_imo
from tideline.reference.sanctions.base import (
    RejectedEntry,
    SanctionsAdapter,
    SanctionsParseError,
    SanctionsSnapshot,
    SubjectEntry,
    clean_text,
    guard_xml,
    parse_date_ms,
    parse_imo,
    unique,
)
from tideline.reference.sanctions.models import ListId, Measure, SubjectType
from tideline.reference.sanctions.ofac import child_text, descendants, local_name

#: IMO numbers as the UN writes them in free text.
IMO_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\bIMO(?:\s*(?:number|no\.?|#))?\s*[:\-]?\s*(\d{7})\b", re.IGNORECASE
)
#: Words that mark an entity entry as being about a ship.
VESSEL_WORDS: Final[tuple[str, ...]] = ("vessel", "tanker", "cargo ship", "motor vessel", " m/v")

#: Measures by committee, where the committee's regime is specifically maritime.
VESSEL_MEASURES: Final[Mapping[str, Measure]] = {
    "dprk": Measure.PORT_BAN,
    "libya": Measure.PORT_BAN,
}


def mentions_vessel(text: str | None) -> bool:
    """True when a comment describes a ship rather than a company."""
    if not text:
        return False
    lowered = f" {text.casefold()} "
    return any(word in lowered for word in VESSEL_WORDS)


def imo_in_text(text: str | None) -> int | None:
    """Return the hull IMO number written in free text, or None when there is not exactly one.

    Two different numbers in one comment means the entry describes a fleet, and picking either
    would assert a designation about a hull the UN did not name.

    The check digit decides whether the number is a hull at all. IMO also issues **company and
    registered-owner numbers** in the same seven-digit shape, and the UN writes them in the same
    sentence - "IMO Number: 5342883" on an entry for a shipping company. They do not satisfy the
    hull check digit, and in the December 2026 publication every one of the fifteen numbers that
    failed it belonged to a company rather than a ship. Reading one as a hull would file a
    designation against whatever vessel happens to carry that number and make a screening hit
    resolve to the wrong kind of subject, so prose is believed here only when it checks out
    (D-112). A field explicitly labelled IMO on a vessel record is a different case and is still
    taken as published; see ``base.parse_imo``.
    """
    if not text:
        return None
    found = {match.group(1) for match in IMO_PATTERN.finditer(text)}
    if len(found) != 1:
        return None
    number = parse_imo(found.pop())
    return number if is_valid_imo(number) else None


class UnSanctionsAdapter(SanctionsAdapter):
    """Reads the UN Security Council consolidated list XML."""

    list_id = ListId.UN_SANCTIONS

    def entries(self, snapshot: SanctionsSnapshot) -> Iterator[SubjectEntry | RejectedEntry]:
        """Yield one item per individual and one per entity."""
        guard_xml(snapshot.body)
        try:
            root = parse_xml(snapshot.text)
        except ElementTree.ParseError as exc:
            raise SanctionsParseError("UN XML is not well formed", detail=str(exc)) from exc

        index = 0
        for element in descendants(root, "INDIVIDUAL"):
            yield self._entry(element, index=index, subject_type=SubjectType.PERSON)
            index += 1
        for element in descendants(root, "ENTITY"):
            yield self._entry(element, index=index, subject_type=SubjectType.ENTITY)
            index += 1

    def _entry(
        self, element: ElementTree.Element, *, index: int, subject_type: SubjectType
    ) -> SubjectEntry | RejectedEntry:
        """Turn one entry into a parsed entry, or reject it with a reason."""
        raw = self._raw(element)
        data_id = child_text(element, "DATAID")
        if data_id is None:
            return RejectedEntry(
                index=index, reason="missing_dataid", detail="entry has no DATAID", raw=raw
            )
        name = self._name(element, subject_type)
        if name is None:
            return RejectedEntry(
                index=index,
                reason="missing_name",
                detail=f"entry {data_id} carries no name",
                raw=raw,
            )

        committee = child_text(element, "UN_LIST_TYPE") or "UNSPECIFIED"
        comments = child_text(element, "COMMENTS1")
        imo = imo_in_text(comments)
        is_vessel = imo is not None and mentions_vessel(comments)
        resolved_type = SubjectType.VESSEL if is_vessel else subject_type
        measure = (
            VESSEL_MEASURES.get(committee.casefold(), Measure.VESSEL_BLOCKING)
            if is_vessel
            else Measure.ASSET_FREEZE
        )
        return SubjectEntry(
            subject_key=f"un:{data_id}",
            subject_name=name,
            subject_type=resolved_type,
            programme=committee,
            measure=measure,
            aliases=self._aliases(element),
            imo=imo,
            mmsi=None,
            call_sign=None,
            flag=None,
            country=self._country(element),
            date_of_birth=(
                self._birth_date(element) if resolved_type is SubjectType.PERSON else None
            ),
            legal_basis=child_text(element, "REFERENCE_NUMBER"),
            remarks=comments,
            valid_from_ms=parse_date_ms(child_text(element, "LISTED_ON")),
            raw=raw,
        )

    def _name(self, element: ElementTree.Element, subject_type: SubjectType) -> str | None:
        """Return the subject's name, assembled from however many name parts are published."""
        if subject_type is SubjectType.PERSON:
            parts = [
                child_text(element, field)
                for field in ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")
            ]
            joined = " ".join(part for part in parts if part)
            return clean_text(joined)
        return child_text(element, "FIRST_NAME") or child_text(element, "NAME")

    def _aliases(self, element: ElementTree.Element) -> tuple[str, ...]:
        """Return every published alias, individual or entity."""
        values: list[str | None] = []
        for alias in descendants(element, "INDIVIDUAL_ALIAS"):
            values.append(child_text(alias, "ALIAS_NAME"))
        for alias in descendants(element, "ENTITY_ALIAS"):
            values.append(child_text(alias, "ALIAS_NAME"))
        return unique(values)

    def _country(self, element: ElementTree.Element) -> str | None:
        """Return a country code where the entry publishes one as a code."""
        for field in ("NATIONALITY", "COUNTRY"):
            for item in descendants(element, field):
                value = child_text(item, "VALUE") or clean_text(item.text)
                if value is not None and len(value) <= 3 and value.isalpha():
                    return value.upper()
        return None

    def _birth_date(self, element: ElementTree.Element) -> str | None:
        """Return the published date of birth, for an individual."""
        for item in descendants(element, "INDIVIDUAL_DATE_OF_BIRTH"):
            value = child_text(item, "DATE") or child_text(item, "YEAR")
            if value:
                return value
        return None

    def _raw(self, element: ElementTree.Element) -> dict[str, Any]:
        """Return a flat record of the entry, kept for dispute resolution."""
        raw: dict[str, Any] = {}
        for child in element:
            text = clean_text(child.text)
            if text is not None:
                raw[local_name(child.tag)] = text
        return raw
