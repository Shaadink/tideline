"""OFAC: the SDN list and the Consolidated (non-SDN) list (feature M1).

Both are published by the US Treasury as XML in the same ``sdnList`` schema, so one parser reads
them and the list id decides which. Public domain; see ``common/licences.py``.

What the format does and does not give:

* **No per-entry listing date.** The classic XML carries one publication date for the whole file,
  in ``publshInformation/Publish_Date`` - the misspelling is the publisher's and is load-bearing.
  Every entry's valid time therefore starts at the publication that carried it, which is the
  honest claim: we know the designation was in force when this file was published, and we do not
  know it was in force before.
* **Identifiers live in a list, not in fields.** IMO and MMSI numbers appear as ``id`` elements
  whose ``idType`` names them in prose ("IMO Vessel Number", "Vessel Registration Identification",
  "MMSI"), so the type is matched on substrings rather than equality.
* **A vessel's flag is a country name, not a code.** ``vesselFlag`` says "Panama"; the ledger
  wants "PA". Where the name is not in the small map of flags these lists actually use, the field
  is left null rather than guessed - a wrong flag on a sanctioned hull is worse than a missing
  one.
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
    parse_date_ms,
    parse_imo,
    parse_mmsi,
    unique,
)
from tideline.reference.sanctions.models import ListId, Measure, SubjectType

#: ``sdnType`` values, mapped to the subject types the ledger knows.
SDN_TYPES: Final[Mapping[str, SubjectType]] = {
    "individual": SubjectType.PERSON,
    "entity": SubjectType.ENTITY,
    "vessel": SubjectType.VESSEL,
    "aircraft": SubjectType.AIRCRAFT,
}

#: Country names OFAC uses for vessel flags, with their ISO 3166-1 alpha-2 codes. Deliberately
#: small: it covers the flags that appear on designated hulls, and anything else stays null.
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
}

#: Substrings that mark an ``idType`` as an IMO number.
IMO_ID_TYPES: Final[tuple[str, ...]] = ("imo",)
#: Substrings that mark an ``idType`` as an MMSI.
MMSI_ID_TYPES: Final[tuple[str, ...]] = ("mmsi", "maritime mobile service")
#: Substrings that mark an ``idType`` as a call sign.
CALL_SIGN_ID_TYPES: Final[tuple[str, ...]] = ("call sign",)


def local_name(tag: str) -> str:
    """Return an element's name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def child_text(element: ElementTree.Element, name: str) -> str | None:
    """Return the text of the first child with this local name."""
    for child in element:
        if local_name(child.tag) == name:
            return clean_text(child.text)
    return None


def children(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    """Return every child with this local name."""
    return [child for child in element if local_name(child.tag) == name]


def descendants(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    """Return every descendant with this local name, at any depth."""
    return [item for item in element.iter() if local_name(item.tag) == name]


def flag_code(name: str | None) -> str | None:
    """Return the ISO code for a flag state name, or None when it is not one we are sure of."""
    text = clean_text(name)
    if text is None:
        return None
    return FLAG_CODES.get(text.casefold())


class OfacAdapter(SanctionsAdapter):
    """Reads an OFAC ``sdnList`` XML publication."""

    def __init__(self, *, list_id: ListId = ListId.OFAC_SDN) -> None:
        """Create the adapter for the SDN list or the Consolidated list."""
        if list_id not in (ListId.OFAC_SDN, ListId.OFAC_CONS):
            raise ValueError(f"not an OFAC list: {list_id}")
        self.list_id = list_id

    def entries(self, snapshot: SanctionsSnapshot) -> Iterator[SubjectEntry | RejectedEntry]:
        """Yield one item per ``sdnEntry`` in the file."""
        guard_xml(snapshot.body)
        try:
            root = parse_xml(snapshot.text)
        except ElementTree.ParseError as exc:
            raise SanctionsParseError("OFAC XML is not well formed", detail=str(exc)) from exc

        published_ms = self._published_ms(root)
        for index, element in enumerate(descendants(root, "sdnEntry")):
            yield self._entry(element, index=index, published_ms=published_ms)

    def _published_ms(self, root: ElementTree.Element) -> int | None:
        """Return the file's publication date, from the publisher's own header."""
        for block in descendants(root, "publshInformation"):
            published = parse_date_ms(child_text(block, "Publish_Date"))
            if published is not None:
                return published
        return None

    def _entry(
        self, element: ElementTree.Element, *, index: int, published_ms: int | None
    ) -> SubjectEntry | RejectedEntry:
        """Turn one ``sdnEntry`` into a parsed entry, or reject it with a reason."""
        raw = self._raw(element)
        uid = child_text(element, "uid")
        if uid is None:
            return RejectedEntry(
                index=index, reason="missing_uid", detail="sdnEntry has no uid", raw=raw
            )
        name = self._name(element)
        if name is None:
            return RejectedEntry(
                index=index, reason="missing_name", detail=f"sdnEntry {uid} has no name", raw=raw
            )

        programmes = [
            clean_text(item.text) for item in descendants(element, "program") if item.text
        ]
        programme = next((item for item in programmes if item), "UNSPECIFIED")
        subject_type = SDN_TYPES.get((child_text(element, "sdnType") or "").casefold())
        if subject_type is None:
            subject_type = SubjectType.UNKNOWN
        identifiers = self._identifiers(element)
        vessel = next(iter(descendants(element, "vesselInfo")), None)

        return SubjectEntry(
            subject_key=f"ofac:{uid}",
            subject_name=name,
            subject_type=subject_type,
            programme=programme,
            measure=(
                Measure.VESSEL_BLOCKING
                if subject_type is SubjectType.VESSEL
                else Measure.ASSET_FREEZE
            ),
            aliases=self._aliases(element),
            imo=identifiers.get("imo"),
            mmsi=identifiers.get("mmsi"),
            call_sign=(
                identifiers.get("call_sign")
                or (None if vessel is None else child_text(vessel, "callSign"))
            ),
            flag=None if vessel is None else flag_code(child_text(vessel, "vesselFlag")),
            country=None,
            date_of_birth=(
                self._date_of_birth(element) if subject_type is SubjectType.PERSON else None
            ),
            linked_entities=self._linked(element),
            legal_basis=None,
            remarks=child_text(element, "remarks"),
            # Every entry in one publication shares that publication's date: the list states no
            # per-entry listing date, and inventing one would be a fact nobody published.
            valid_from_ms=published_ms,
            raw=raw,
        )

    def _name(self, element: ElementTree.Element) -> str | None:
        """Return the subject's primary name, assembled the way the publisher splits it."""
        last = child_text(element, "lastName")
        first = child_text(element, "firstName")
        if last and first:
            return f"{first} {last}"
        return last or first

    def _aliases(self, element: ElementTree.Element) -> tuple[str, ...]:
        """Return every also-known-as name, including weak ones."""
        names: list[str | None] = []
        for alias in descendants(element, "aka"):
            last = child_text(alias, "lastName")
            first = child_text(alias, "firstName")
            names.append(f"{first} {last}" if last and first else (last or first))
        return unique(names)

    def _identifiers(self, element: ElementTree.Element) -> dict[str, Any]:
        """Return the maritime identifiers hidden in the entry's id list."""
        found: dict[str, Any] = {}
        for item in descendants(element, "id"):
            kind = (child_text(item, "idType") or "").casefold()
            number = child_text(item, "idNumber")
            if any(token in kind for token in IMO_ID_TYPES):
                found.setdefault("imo", parse_imo(number))
            elif any(token in kind for token in MMSI_ID_TYPES):
                found.setdefault("mmsi", parse_mmsi(number))
            elif any(token in kind for token in CALL_SIGN_ID_TYPES):
                found.setdefault("call_sign", number)
        return {key: value for key, value in found.items() if value is not None}

    def _date_of_birth(self, element: ElementTree.Element) -> str | None:
        """Return the published date of birth, for a person."""
        for item in descendants(element, "dateOfBirthItem"):
            value = child_text(item, "dateOfBirth")
            if value:
                return value
        return None

    def _linked(self, element: ElementTree.Element) -> tuple[str, ...]:
        """Return owners and operators the entry names, as free text keys."""
        owners: list[str | None] = []
        for vessel in descendants(element, "vesselInfo"):
            owners.append(child_text(vessel, "vesselOwner"))
        return unique(owners)

    def _raw(self, element: ElementTree.Element) -> dict[str, Any]:
        """Return a flat record of the entry, kept for dispute resolution."""
        raw: dict[str, Any] = {}
        for child in element:
            name = local_name(child.tag)
            text = clean_text(child.text)
            if text is not None:
                raw[name] = text
        return raw
