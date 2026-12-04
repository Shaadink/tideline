"""UK: the UK Sanctions List, published by the FCDO (feature M1 / D3).

The CSV has a human-readable preamble line - "Report Date: 02-Dec-2026" - before the real header
row, so the parser finds the header rather than assuming it is line one.

**One designation is many rows.** The file carries one row per *name*: a designation with eleven
aliases appears eleven times, and only the ``Name type`` column says which row is the primary
name. The 59,000-row publication of December 2026 holds about 7,200 designations. An adapter that
treated a row as a designation would publish each alias as a separate subject, lose the alias list
entirely, and - because the alias rows leave the vessel columns blank - drop the IMO number of
nine designated hulls in ten. So rows are grouped by the publisher's ``Unique ID`` and each group
becomes one entry: the primary name is the subject name, every other name becomes an alias, and
each remaining field takes the first value any row in the group states (D-109).

The key is ``Unique ID``, not ``OFSI Group ID``: the latter is blank for 3,846 rows of the current
publication, because it only exists for subjects that were also on the retired OFSI consolidated
list.

Column names have changed more than once across UK publications, so columns are matched **by
meaning**: a header containing "imo" is the IMO number, one containing "designation type" is the
subject type. Matching exact names would make the parser fail silently - producing rows with no
IMO - the next time a column is renamed, and a sanctioned hull that lost its only join key is the
worst failure this module has.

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
    flag_code,
    parse_date_ms,
    parse_imo,
    parse_mmsi,
    unique,
)
from tideline.reference.sanctions.models import ListId, Measure, SubjectType

#: Substrings that identify each column, tried in order. The first header that contains one wins.
COLUMN_HINTS: Final[Mapping[str, tuple[str, ...]]] = {
    "group_id": ("unique id", "ofsi group id", "group id"),
    "reference": ("uk sanctions list ref", "un reference", "unique ref", "reference"),
    "group_type": ("designation type", "group type"),
    "name_type": ("name type",),
    "regime": ("regime", "sanctions regime"),
    "listed_on": ("date designated", "listed on", "date of designation"),
    "last_updated": ("last updated",),
    "imo": ("imo",),
    "mmsi": ("mmsi",),
    "call_sign": ("call sign",),
    "flag": ("believed flag", "flag of ship", "flag"),
    "country": ("nationality", "country of birth"),
    "dob": ("d.o.b", "dob", "date of birth"),
    "statement": ("statement of reasons", "other information", "reason"),
    "legal_basis": ("legislation", "legal basis", "statutory"),
    "vessel_type": ("type of ship", "vessel type", "ship type"),
    "measures": ("sanctions imposed",),
    "owner": ("current owner/operator", "owner"),
}

#: Header substrings whose columns together make up a subject's name, in order.
NAME_HINTS: Final[tuple[str, ...]] = ("name 6", "name 1", "name 2", "name 3", "name 4", "name 5")

#: ``Designation Type`` values, mapped to subject types.
GROUP_TYPES: Final[Mapping[str, SubjectType]] = {
    "individual": SubjectType.PERSON,
    "entity": SubjectType.ENTITY,
    "ship": SubjectType.VESSEL,
    "vessel": SubjectType.VESSEL,
    "aircraft": SubjectType.AIRCRAFT,
}

#: A row needs at least one of these before it can be a header row.
HEADER_MARKERS: Final[tuple[str, ...]] = (
    "name 6",
    "designation type",
    "group type",
    "regime",
    "name 1",
)

#: ``Name type`` values that mark the row carrying the subject's primary name, best first. The
#: publication spells them inconsistently ("Primary name", "Primary Name"), hence the casefold,
#: and a "Primary Name Variation" is an alias of the primary name rather than the name itself.
PRIMARY_NAME_TYPES: Final[tuple[str, ...]] = ("primary name", "primary")

#: Header substrings whose columns carry an alias rather than the subject's own name.
ALIAS_COLUMN_HINTS: Final[tuple[str, ...]] = ("non-latin", "alias name")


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


class _Group:
    """The rows of one designation, as they are read."""

    __slots__ = ("first_index", "key", "rows")

    def __init__(self, key: str, first_index: int) -> None:
        """Start a group for designation *key*, first seen at row *first_index*."""
        self.key = key
        self.first_index = first_index
        self.rows: list[Sequence[str]] = []


class UkSanctionsAdapter(SanctionsAdapter):
    """Reads the FCDO UK Sanctions List CSV."""

    list_id = ListId.UK_SANCTIONS

    def entries(self, snapshot: SanctionsSnapshot) -> Iterator[SubjectEntry | RejectedEntry]:
        """Yield one item per designation in the file.

        An entry here is a designation, not a CSV row, because the publisher writes one row per
        name (see the module docstring). Rows that carry no designation key cannot be grouped and
        are rejected individually, so every row still reaches exactly one outcome.
        """
        reader = csv.reader(io.StringIO(snapshot.text))
        rows = [row for row in reader if any(clean_text(cell) for cell in row)]
        header_at = next((index for index, row in enumerate(rows) if _is_header(row)), None)
        if header_at is None:
            yield RejectedEntry(
                index=0,
                reason="no_header",
                detail="no row in the file names the UK Sanctions List columns",
            )
            return

        header = rows[header_at]
        columns = {key: _index_of(header, hints) for key, hints in COLUMN_HINTS.items()}
        name_columns = [
            position
            for position in (_index_of(header, (hint,)) for hint in NAME_HINTS)
            if position is not None
        ]
        alias_columns = [
            position
            for position in (_index_of(header, (hint,)) for hint in ALIAS_COLUMN_HINTS)
            if position is not None
        ]

        groups: dict[str, _Group] = {}
        for index, row in enumerate(rows[header_at + 1 :]):
            key = self._key(row, columns)
            if key is None:
                # Without the publisher's own key there is nothing stable to join successive
                # publications on, and a key invented here would change whenever a name was
                # tidied.
                yield RejectedEntry(
                    index=index,
                    reason="missing_group_id",
                    detail="row carries no UK Sanctions List unique id",
                    raw=self._raw(header, row),
                )
                continue
            groups.setdefault(key, _Group(key, index)).rows.append(row)

        for group in groups.values():
            yield self._entry(
                group,
                header=header,
                columns=columns,
                names=name_columns,
                aliases=alias_columns,
            )

    def _key(self, row: Sequence[str], columns: Mapping[str, int | None]) -> str | None:
        """Return the designation key this row belongs to."""
        for field in ("group_id", "reference"):
            position = columns.get(field)
            if position is not None and position < len(row):
                value = clean_text(row[position])
                if value is not None:
                    return value
        return None

    def _raw(self, header: Sequence[str], row: Sequence[str]) -> dict[str, Any]:
        """Return one row as the publisher wrote it, blanks dropped."""
        return {
            " ".join(str(name).split()): clean_text(value)
            for name, value in zip(header, row, strict=False)
            if clean_text(value) is not None
        }

    def _entry(
        self,
        group: _Group,
        *,
        header: Sequence[str],
        columns: Mapping[str, int | None],
        names: Sequence[int],
        aliases: Sequence[int],
    ) -> SubjectEntry | RejectedEntry:
        """Turn one designation's rows into a parsed entry, or reject it with a reason."""
        primary_row = self._primary_row(group.rows, columns, names)

        def cell(key: str) -> str | None:
            """First value any row in the group states for *key*, primary row first."""
            position = columns.get(key)
            if position is None:
                return None
            ordered = [primary_row, *group.rows] if primary_row is not None else list(group.rows)
            for row in ordered:
                if position < len(row):
                    value = clean_text(row[position])
                    if value is not None:
                        return value
            return None

        raw = self._raw(header, primary_row if primary_row is not None else group.rows[0])
        raw["Rows"] = len(group.rows)
        name = self._name(primary_row, names) if primary_row is not None else None
        if name is None:
            return RejectedEntry(
                index=group.first_index,
                reason="missing_name",
                detail=f"designation {group.key!r} carries no name in any of its rows",
                raw=raw,
            )

        subject_type = GROUP_TYPES.get((cell("group_type") or "").casefold(), SubjectType.UNKNOWN)
        return SubjectEntry(
            subject_key=f"uk:{group.key}",
            subject_name=name,
            subject_type=subject_type,
            programme=cell("regime") or "UNSPECIFIED",
            measure=(
                Measure.VESSEL_BLOCKING
                if subject_type is SubjectType.VESSEL
                else Measure.ASSET_FREEZE
            ),
            aliases=self._aliases(group.rows, primary_row, names, aliases),
            imo=parse_imo(cell("imo")),
            mmsi=parse_mmsi(cell("mmsi")),
            call_sign=cell("call_sign"),
            flag=flag_code(cell("flag")),
            country=flag_code(cell("country")),
            date_of_birth=cell("dob") if subject_type is SubjectType.PERSON else None,
            legal_basis=cell("legal_basis"),
            remarks=cell("statement"),
            valid_from_ms=parse_date_ms(cell("listed_on")),
            raw=raw,
        )

    def _primary_row(
        self,
        rows: Sequence[Sequence[str]],
        columns: Mapping[str, int | None],
        names: Sequence[int],
    ) -> Sequence[str] | None:
        """Return the row carrying the subject's own name.

        Prefers the row the publisher marks as the primary name. When no row says so - and the
        column is absent from some extracts - the first row with any name wins, which keeps a
        designation rather than losing it to a missing label.
        """
        position = columns.get("name_type")
        if position is not None:
            for wanted in PRIMARY_NAME_TYPES:
                for row in rows:
                    if position >= len(row):
                        continue
                    label = (clean_text(row[position]) or "").casefold()
                    if label == wanted and self._name(row, names) is not None:
                        return row
        for row in rows:
            if self._name(row, names) is not None:
                return row
        return None

    def _name(self, row: Sequence[str], names: Sequence[int]) -> str | None:
        """Return a row's name, assembled from however many name columns are populated."""
        parts = [clean_text(row[position]) for position in names if position < len(row)]
        joined = " ".join(part for part in parts if part)
        return clean_text(joined)

    def _aliases(
        self,
        rows: Sequence[Sequence[str]],
        primary_row: Sequence[str] | None,
        names: Sequence[int],
        alias_columns: Sequence[int],
    ) -> tuple[str, ...]:
        """Return every other name the designation is published under.

        Both kinds count: a whole row that states an alias, and an alias column - a non-Latin
        script rendering - on any row. Screening a name against a list that kept only the primary
        name is screening against a tenth of what the publisher said.
        """
        primary = self._name(primary_row, names) if primary_row is not None else None
        values: list[str | None] = []
        for row in rows:
            if row is primary_row:
                continue
            values.append(self._name(row, names))
        for row in rows:
            for position in alias_columns:
                if position < len(row):
                    values.append(clean_text(row[position]))
        return tuple(value for value in unique(values) if value != primary)
