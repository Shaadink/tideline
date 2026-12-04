"""EU: the consolidated financial sanctions list (feature M1).

The European Commission publishes the FSD export as XML: one ``sanctionEntity`` per designation,
carrying ``regulation`` (the legal act and its publication date), ``subjectType``,
``nameAlias`` elements for every spelling of the name, and ``identification`` elements that hold
IMO numbers, MMSIs and call signs for designated vessels.

Two things the format makes easy to get wrong:

* **The first name alias is not always the primary name.** The export marks the main spelling with
  ``regulationLanguage`` or simply lists it first, and transliterations follow. The parser takes
  the first alias with a ``wholeName`` as the name and keeps every other spelling as an alias,
  because a transliteration is exactly what a screening engine needs to match against.
* **Subject-type codes are terse and have changed.** ``P``/``person``, ``E``/``enterprise``,
  ``V``/``vessel`` all appear across publications, so both the long and the short forms are
  accepted and anything unrecognised becomes ``UNKNOWN`` rather than being dropped.

Reusable under Commission Decision 2011/833/EU with attribution; see ``common/licences.py``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, Final
from xml.etree import ElementTree

from defusedxml.ElementTree import fromstring as parse_xml

from tideline.reference.sanctions.base import (
    RejectedEntry,
    SanctionsAdapter,
    SanctionsParseError,
    SanctionsSnapshot,
    SubjectEntry,
    clean_text,
    guard_xml,
    hull_imo,
    parse_date_ms,
    parse_imo,
    parse_mmsi,
    unique,
)
from tideline.reference.sanctions.models import ListId, Measure, SubjectType
from tideline.reference.sanctions.ofac import descendants, local_name

#: ``subjectType/@code`` values, long and short, mapped to subject types.
SUBJECT_TYPES: Final[Mapping[str, SubjectType]] = {
    "person": SubjectType.PERSON,
    "p": SubjectType.PERSON,
    "enterprise": SubjectType.ENTITY,
    "entity": SubjectType.ENTITY,
    "e": SubjectType.ENTITY,
    "vessel": SubjectType.VESSEL,
    "ship": SubjectType.VESSEL,
    "v": SubjectType.VESSEL,
    "aircraft": SubjectType.AIRCRAFT,
    "a": SubjectType.AIRCRAFT,
}

#: ``identification/@identificationTypeCode`` values that carry maritime identifiers.
IMO_CODES: Final[tuple[str, ...]] = ("imo", "imo_number", "imonumber")
MMSI_CODES: Final[tuple[str, ...]] = ("mmsi",)
CALL_SIGN_CODES: Final[tuple[str, ...]] = ("call_sign", "callsign", "radio_call_sign")

#: Phrases that mark a record as describing a ship rather than a company.
#:
#: The EU publishes only persons and entities - its schema has no vessel subject type - and
#: it labels an IMO *company* number ``identificationTypeCode="imo"``,
#: "IMO (vessel identification)", on records that are plainly shipping companies. Of the 41
#: such numbers in the December 2026 publication, 39 belonged to companies. The check digit
#: weeds out most of them but not all - two company numbers passed it by coincidence, which
#: is exactly the one-in-ten you would expect - so the number alone cannot decide. A record
#: that describes a ship says so, in the words the vessel annexes use (D-117).
SHIP_DESCRIPTORS: Final[tuple[str, ...]] = (
    "type of ship",
    "vessel flag",
    "flag of vessel",
    "gross tonnage",
    "deadweight",
    "call sign",
)


def attribute(element: ElementTree.Element, *names: str) -> str | None:
    """Return the first attribute present out of *names*, trimmed."""
    for name in names:
        value = clean_text(element.get(name))
        if value is not None:
            return value
    return None


class EuSanctionsAdapter(SanctionsAdapter):
    """Reads the EU consolidated list XML export."""

    list_id = ListId.EU_SANCTIONS

    def entries(self, snapshot: SanctionsSnapshot) -> Iterator[SubjectEntry | RejectedEntry]:
        """Yield one item per ``sanctionEntity`` in the export."""
        guard_xml(snapshot.body)
        try:
            root = parse_xml(snapshot.text)
        except ElementTree.ParseError as exc:
            raise SanctionsParseError("EU XML is not well formed", detail=str(exc)) from exc

        for index, element in enumerate(descendants(root, "sanctionEntity")):
            yield self._entry(element, index=index)

    def _entry(self, element: ElementTree.Element, *, index: int) -> SubjectEntry | RejectedEntry:
        """Turn one ``sanctionEntity`` into a parsed entry, or reject it with a reason."""
        raw = self._raw(element)
        key = attribute(element, "logicalId", "euReferenceNumber", "designationDetails")
        if key is None:
            return RejectedEntry(
                index=index,
                reason="missing_logical_id",
                detail="sanctionEntity has no logicalId or EU reference",
                raw=raw,
            )

        names = self._names(element)
        if not names:
            return RejectedEntry(
                index=index,
                reason="missing_name",
                detail=f"sanctionEntity {key} carries no nameAlias",
                raw=raw,
            )

        regulation = next(iter(descendants(element, "regulation")), None)
        subject_type = self._subject_type(element)
        # A record the publisher has typed as a vessel is a statement, and its IMO is taken as
        # published. Where the EU gives no type - which is every real entry, since the schema
        # has only persons and enterprises - the record's own description has to decide.
        typed_vessel = subject_type is SubjectType.VESSEL
        ship_like = typed_vessel or self._describes_a_ship(element)
        identifiers = self._identifiers(element, ship_like=ship_like, typed_vessel=typed_vessel)
        company_number = identifiers.pop("imo_company_number", None)
        if company_number is not None:
            # Kept, because the publisher said it and an investigator may want it; kept out of
            # ``imo``, because that field is the hull join key and this is not a hull.
            raw = {**raw, "imo_company_number": company_number}
        if identifiers.get("imo") is not None and subject_type is not SubjectType.VESSEL:
            # The EU has no vessel subject type, so a designated ship arrives typed as an
            # enterprise. Where the record both describes a ship and carries a hull IMO, saying
            # so is what lets the designation join an AIS track (D-117).
            subject_type = SubjectType.VESSEL
        return SubjectEntry(
            subject_key=f"eu:{key}",
            subject_name=names[0],
            subject_type=subject_type,
            programme=self._programme(element, regulation),
            measure=(
                Measure.VESSEL_BLOCKING
                if subject_type is SubjectType.VESSEL
                else Measure.ASSET_FREEZE
            ),
            aliases=names[1:],
            imo=identifiers.get("imo"),
            mmsi=identifiers.get("mmsi"),
            call_sign=identifiers.get("call_sign"),
            flag=self._country(element, "vesselFlag", "flag"),
            country=self._country(element, "citizenship", "country", "address"),
            date_of_birth=(
                self._birth_date(element) if subject_type is SubjectType.PERSON else None
            ),
            legal_basis=(
                None
                if regulation is None
                else attribute(regulation, "numberTitle", "regulationType")
            ),
            remarks=attribute(element, "remark", "designationDetails"),
            valid_from_ms=self._valid_from(element, regulation),
            raw=raw,
        )

    def _names(self, element: ElementTree.Element) -> tuple[str, ...]:
        """Return every published spelling of the subject's name, primary first."""
        values: list[str | None] = []
        for alias in descendants(element, "nameAlias"):
            whole = attribute(alias, "wholeName")
            if whole is None:
                first = attribute(alias, "firstName")
                last = attribute(alias, "lastName")
                whole = " ".join(part for part in (first, last) if part) or None
            values.append(whole)
        return unique(values)

    def _subject_type(self, element: ElementTree.Element) -> SubjectType:
        """Return the subject type, accepting both the long and the short code forms."""
        for subject in descendants(element, "subjectType"):
            code = (attribute(subject, "code", "classificationCode") or "").casefold()
            if code in SUBJECT_TYPES:
                return SUBJECT_TYPES[code]
        return SubjectType.UNKNOWN

    def _programme(
        self, element: ElementTree.Element, regulation: ElementTree.Element | None
    ) -> str:
        """Return the sanctions programme, from the regulation that imposed it."""
        if regulation is not None:
            programme = attribute(regulation, "programme", "numberTitle")
            if programme is not None:
                return programme
        return attribute(element, "euReferenceNumber") or "UNSPECIFIED"

    def _identifiers(
        self,
        element: ElementTree.Element,
        *,
        ship_like: bool = False,
        typed_vessel: bool = False,
    ) -> dict[str, Any]:
        """Return maritime identifiers from the entry's identification elements.

        Args:
            element: the ``sanctionEntity``.
            ship_like: whether the record describes a ship. An IMO number is read as a hull
                only then; see :data:`SHIP_DESCRIPTORS`.
            typed_vessel: whether the publisher itself typed the subject as a vessel, in which
                case its IMO is kept as published, check digit or not.
        """
        found: dict[str, Any] = {}
        for item in descendants(element, "identification"):
            code = attribute(item, "identificationTypeCode", "identificationTypeDescription") or ""
            lowered = code.casefold().replace(" ", "_")
            number = attribute(item, "number", "latinNumber", "identificationNumber")
            if any(token in lowered for token in IMO_CODES):
                # Believed as a hull only when the check digit passes *and* the record describes
                # a ship: the EU's own label does not distinguish a hull from a company, and a
                # wrong hull join files somebody else's sanction against an innocent vessel
                # (D-117). The company number is kept in the raw entry rather than thrown away.
                hull = (
                    parse_imo(number) if typed_vessel else (hull_imo(number) if ship_like else None)
                )
                if hull is not None:
                    found.setdefault("imo", hull)
                elif number:
                    found.setdefault("imo_company_number", clean_text(number))
            elif any(token in lowered for token in MMSI_CODES):
                found.setdefault("mmsi", parse_mmsi(number))
            elif any(token in lowered for token in CALL_SIGN_CODES):
                found.setdefault("call_sign", number)
        return {key: value for key, value in found.items() if value is not None}

    def _describes_a_ship(self, element: ElementTree.Element) -> bool:
        """True when the record's own words describe a vessel rather than a company.

        Reads the remarks and the alias ``function`` text, which is where the vessel annexes put
        "Type of ship: oil tanker" and where a shipping company says it is a registered owner.
        """
        haystack: list[str] = []
        for item in descendants(element, "remark"):
            if item.text:
                haystack.append(item.text)
        for item in descendants(element, "nameAlias"):
            for name in ("function", "title"):
                value = item.get(name)
                if value:
                    haystack.append(value)
        text = " ".join(haystack).casefold()
        return any(phrase in text for phrase in SHIP_DESCRIPTORS)

    def _country(self, element: ElementTree.Element, *names: str) -> str | None:
        """Return a two-letter country code from whichever element carries one."""
        for name in names:
            for item in descendants(element, name):
                code = attribute(item, "countryIso2Code", "code", "countryDescription")
                if code is not None and len(code) <= 3 and code.isalpha():
                    return code.upper()
        return None

    def _birth_date(self, element: ElementTree.Element) -> str | None:
        """Return the published date of birth, for a person."""
        for item in descendants(element, "birthdate"):
            value = attribute(item, "birthdate", "year", "circa")
            if value is not None:
                return value
        return None

    def _valid_from(
        self, element: ElementTree.Element, regulation: ElementTree.Element | None
    ) -> int | None:
        """Return when the designation took effect, preferring entry into force."""
        candidates: list[str | None] = []
        if regulation is not None:
            candidates.extend(
                [
                    attribute(regulation, "entryIntoForceDate"),
                    attribute(regulation, "publicationDate"),
                ]
            )
        candidates.append(attribute(element, "designationDate"))
        for value in candidates:
            parsed = parse_date_ms(value)
            if parsed is not None:
                return parsed
        return None

    def _raw(self, element: ElementTree.Element) -> dict[str, Any]:
        """Return a flat record of the entry, kept for dispute resolution."""
        raw: dict[str, Any] = dict(element.attrib)
        for child in element:
            name = local_name(child.tag)
            if child.attrib:
                raw.setdefault(name, dict(child.attrib))
            elif clean_text(child.text) is not None:
                raw.setdefault(name, clean_text(child.text))
        return raw
