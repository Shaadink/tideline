"""UK: the OFSI consolidated list (feature M1).

OFSI publishes the UK Sanctions List as a CSV whose first lines are a human-readable preamble -
"Date Generated", a blank line - before the real header row. The parser therefore finds the
header rather than assuming it is line one.

The column names have changed more than once across OFSI's publications (and differ between the
consolidated list and the shipping-specific extracts), so columns are matched **by meaning**: a
header containing "imo" is the IMO number, one containing "group type" is the subject type, one
containing "regime" or "statement of reasons" is the programme. Matching on exact names would
make the parser fail silently - producing rows with no IMO - the next time a column is renamed,
and a sanctioned hull that lost its only join key is the worst failure this module has.

Licensed under the Open Government Licence v3.0; see ``common/licences.py``.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final

from tideline.reference.sanctions.base import (
    RejectedEntry,
    SanctionsAdapter,
    SanctionsSnapshot,
    SubjectEntry,
    clean_text,
    parse_date_ms,
    parse_imo,
    parse_mmsi,
    unique,
)
from tideline.reference.sanctions.models import ListId, Measure, SubjectType

#: Substrings that identify each column, tried in order. The first header that contains one wins.
COLUMN_HINTS: Final[Mapping[str, tuple[str, ...]]] = {
    "group_id": ("group id", "unique id", "ofsi group id"),
    "reference": ("uk sanctions list ref", "unique ref", "reference"),
    "group_type": ("group type", "designation type"),
    "regime": ("regime", "sanctions regime"),
    "listed_on": ("listed on", "date designated", "date of designation"),
    "last_updated": ("last updated",),
    "imo": ("imo",),
    "mmsi": ("mmsi",),
    "call_sign": ("call sign",),
    "flag": ("flag",),
    "country": ("country", "nationality"),
    "dob": ("dob", "date of birth"),
    "alias_type": ("alias type",),
    "statement": ("statement of reasons", "other information", "reason"),
    "legal_basis": ("legislation", "legal basis", "statutory"),
    "vessel_type": ("vessel type", "ship type"),
}

#: Header substrings whose columns together make up a subject's name, in order.
NAME_HINTS: Final[tuple[str, ...]] = ("name 6", "name 1", "name 2", "name 3", "name 4", "name 5")

#: ``Group Type`` values, mapped to subject types.
GROUP_TYPES: Final[Mapping[str, SubjectType]] = {
    "individual": SubjectType.PERSON,
    "entity": SubjectType.ENTITY,
    "ship": SubjectType.VESSEL,
    "vessel": SubjectType.VESSEL,
    "aircraft": SubjectType.AIRCRAFT,
}

#: A row needs at least one of these before it can be a header row.
HEADER_MARKERS: Final[tuple[str, ...]] = ("name 6", "group type", "regime", "name 1")


def _index_of(header: Sequence[str], hints: Sequence[str]) -> int | None:
    """Return the first column whose name contains one of *hints*."""
    normalised = [" ".join(str(cell).split()).casefold() for cell in header]
    for hint in hints:
        for position, name in enumerate(normalised):
            if hint in name:
                return position
    return None


def _is_header(row: Sequence[str]) -> bool:
    """True when this row names columns rather than carrying data."""
    normalised = " | ".join(" ".join(str(cell).split()).casefold() for cell in row)
    return any(marker in normalised for marker in HEADER_MARKERS)


class UkSanctionsAdapter(SanctionsAdapter):
    """Reads the OFSI consolidated list CSV."""

    list_id = ListId.UK_SANCTIONS

    def entries(self, snapshot: SanctionsSnapshot) -> Iterator[SubjectEntry | RejectedEntry]:
        """Yield one item per designation row in the file."""
        reader = csv.reader(io.StringIO(snapshot.text))
        rows = [row for row in reader if any(clean_text(cell) for cell in row)]
        header_at = next((index for index, row in enumerate(rows) if _is_header(row)), None)
        if header_at is None:
            yield RejectedEntry(
                index=0,
                reason="no_header",
                detail="no row in the file names the OFSI columns",
            )
            return

        header = rows[header_at]
        columns = {key: _index_of(header, hints) for key, hints in COLUMN_HINTS.items()}
        name_columns = [
            position
            for position in (_index_of(header, (hint,)) for hint in NAME_HINTS)
            if position is not None
        ]
        for index, row in enumerate(rows[header_at + 1 :]):
            yield self._entry(row, index=index, header=header, columns=columns, names=name_columns)

    def _entry(
        self,
        row: Sequence[str],
        *,
        index: int,
        header: Sequence[str],
        columns: Mapping[str, int | None],
        names: Sequence[int],
    ) -> SubjectEntry | RejectedEntry:
        """Turn one CSV row into a parsed entry, or reject it with a reason."""

        def cell(key: str) -> str | None:
            position = columns.get(key)
            if position is None or position >= len(row):
                return None
            return clean_text(row[position])

        raw = {
            " ".join(str(name).split()): clean_text(value)
            for name, value in zip(header, row, strict=False)
            if clean_text(value) is not None
        }
        name = self._name(row, names)
        if name is None:
            return RejectedEntry(
                index=index, reason="missing_name", detail="row carries no name", raw=raw
            )

        group_id = cell("group_id") or cell("reference")
        if group_id is None:
            # Without the publisher's own key there is nothing stable to join successive
            # publications on, and a key invented here would change whenever a name was tidied.
            return RejectedEntry(
                index=index,
                reason="missing_group_id",
                detail=f"row for {name!r} carries no OFSI group id or reference",
                raw=raw,
            )

        subject_type = GROUP_TYPES.get((cell("group_type") or "").casefold(), SubjectType.UNKNOWN)
        return SubjectEntry(
            subject_key=f"uk:{group_id}",
            subject_name=name,
            subject_type=subject_type,
            programme=cell("regime") or "UNSPECIFIED",
            measure=(
                Measure.VESSEL_BLOCKING
                if subject_type is SubjectType.VESSEL
                else Measure.ASSET_FREEZE
            ),
            aliases=self._aliases(raw),
            imo=parse_imo(cell("imo")),
            mmsi=parse_mmsi(cell("mmsi")),
            call_sign=cell("call_sign"),
            flag=self._flag(cell("flag")),
            country=self._flag(cell("country")),
            date_of_birth=cell("dob") if subject_type is SubjectType.PERSON else None,
            legal_basis=cell("legal_basis"),
            remarks=cell("statement"),
            valid_from_ms=parse_date_ms(cell("listed_on")),
            raw=raw,
        )

    def _name(self, row: Sequence[str], names: Sequence[int]) -> str | None:
        """Return the subject's name, assembled from however many name columns are populated."""
        parts = [clean_text(row[position]) for position in names if position < len(row)]
        joined = " ".join(part for part in parts if part)
        return clean_text(joined)

    def _aliases(self, raw: Mapping[str, Any]) -> tuple[str, ...]:
        """Return alias names the row carries in its non-Latin or alias columns."""
        values: list[str | None] = []
        for name, value in raw.items():
            lowered = name.casefold()
            if "non-latin" in lowered or "alias name" in lowered:
                values.append(clean_text(value))
        return unique(values)

    def _flag(self, value: str | None) -> str | None:
        """Return a two or three letter code, or None when the cell is a prose country name."""
        text = clean_text(value)
        if text is None:
            return None
        if len(text) <= 3 and text.isalpha():
            return text.upper()
        return None
