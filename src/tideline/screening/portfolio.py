"""Portfolios: the hulls a customer wants watched, and reading their file (feature M8).

A portfolio is the monitoring unit. A bank uploads the vessels behind its shipping exposure once
and is told when something changes, which is the difference between screening as a one-off check
and screening as a service.

Most of this module is about reading a customer's CSV, and the design rule is that **a row is
either accepted or rejected with a reason, and never guessed at**. A file of 4,000 hulls from a
bank's own system will contain a blank line, a header repeated half way down, an IMO with a
stray apostrophe from Excel, and a name in Cyrillic. Guessing produces a portfolio that looks
complete and is not, and the first symptom is a vessel nobody screened. So every row that cannot
be read becomes a :class:`~tideline.screening.models.RejectedSubject` with the line number and
the reason, the receipt accounts for every line offered, and the API returns the rejections
beside the accepted entries rather than hiding them behind a count.

Deduplication is by the strongest identifier a row carries, not by the whole row: the same hull
submitted twice with two different names is one hull, and screening it twice would bill the
customer twice for one answer and send two webhooks for one change.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import iso
from tideline.screening.models import (
    RejectedSubject,
    ScreeningError,
    Subject,
)
from tideline.screening.screen import subject_from_row

#: The columns a portfolio file may carry. Anything else is ignored, and a file with none of
#: these is rejected whole rather than read as empty.
COLUMNS: Final[tuple[str, ...]] = ("client_ref", "imo", "mmsi", "name", "flag")

#: Column spellings seen in real customer files, mapped to ours.
ALIASES: Final[Mapping[str, str]] = {
    "imo_number": "imo",
    "imonumber": "imo",
    "imo no": "imo",
    "imo_no": "imo",
    "vessel_imo": "imo",
    "mmsi_number": "mmsi",
    "vessel": "name",
    "vessel_name": "name",
    "ship_name": "name",
    "shipname": "name",
    "reference": "client_ref",
    "ref": "client_ref",
    "customer_ref": "client_ref",
    "our_ref": "client_ref",
    "flag_state": "flag",
}

#: The largest file the API will read, in bytes. A limit that is stated is better than a request
#: that dies half way through a 400 MB upload.
MAX_UPLOAD_BYTES: Final[int] = 8 * 1024 * 1024

#: The most entries one portfolio may hold.
MAX_ENTRIES: Final[int] = 50_000


def _header_key(name: str) -> str:
    """Normalise a column name from a customer's file."""
    cleaned = name.strip().casefold().replace("﻿", "").replace("-", "_").replace(" ", "_")
    return ALIASES.get(cleaned, cleaned)


@dataclass(frozen=True, slots=True)
class PortfolioEntry:
    """One hull in a portfolio."""

    subject: Subject
    added_at_ms: int
    line: int = 0

    @property
    def key(self) -> str:
        """The identity this entry deduplicates on."""
        return self.subject.vessel_key

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            **self.subject.to_row(),
            "added_at_ms": self.added_at_ms,
            "added_at": iso(self.added_at_ms),
            "line": self.line,
        }


@dataclass(frozen=True, slots=True)
class UploadReceipt:
    """An accounting of one upload: every line read reached exactly one outcome."""

    lines: int
    accepted: int
    duplicates: int
    rejected: int

    @property
    def unaccounted(self) -> int:
        """Lines that reached no outcome. Must be zero."""
        return self.lines - self.accepted - self.duplicates - self.rejected

    def assert_conserved(self) -> None:
        """Check nothing was lost.

        Raises:
            ScreeningError: if a line reached no outcome, which would mean a hull in the
                customer's file that nobody will ever screen.
        """
        if self.unaccounted != 0:
            raise ScreeningError(
                "a portfolio upload lost lines",
                lines=self.lines,
                accepted=self.accepted,
                duplicates=self.duplicates,
                rejected=self.rejected,
                unaccounted=self.unaccounted,
            )

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "lines": self.lines,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "unaccounted": self.unaccounted,
        }


@dataclass(frozen=True, slots=True)
class Portfolio:
    """A customer's watched fleet."""

    portfolio_id: str
    tenant_id: str
    name: str
    created_at_ms: int
    created_by: str
    entries: tuple[PortfolioEntry, ...] = ()
    #: Where answers are delivered when something changes. Empty means "poll the API".
    webhook_url: str = ""
    labels: tuple[str, ...] = field(default_factory=tuple)

    def __len__(self) -> int:
        """How many hulls are watched."""
        return len(self.entries)

    @property
    def subjects(self) -> tuple[Subject, ...]:
        """The subjects to screen, in a deterministic order."""
        return tuple(entry.subject for entry in self.entries)

    @property
    def vessel_keys(self) -> tuple[str, ...]:
        """Every watched hull's key, sorted."""
        return tuple(sorted({entry.key for entry in self.entries}))

    def digest(self) -> str:
        """A digest of the fleet, so a customer can tell two uploads apart."""
        return sha256_hex("|".join(self.vessel_keys).encode())

    def to_row(self, *, include_entries: bool = False) -> dict[str, Any]:
        """Return the row form. Entries are opt-in: a 50,000-hull portfolio is not a response."""
        row: dict[str, Any] = {
            "portfolio_id": self.portfolio_id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "created_at_ms": self.created_at_ms,
            "created_at": iso(self.created_at_ms),
            "created_by": self.created_by,
            "entries": len(self.entries),
            "digest": self.digest(),
            "webhook_configured": self.webhook_url != "",
            "labels": list(self.labels),
        }
        if include_entries:
            row["vessels"] = [entry.to_row() for entry in self.entries]
        return row


def portfolio_id_for(*, tenant_id: str, name: str, created_at_ms: int) -> str:
    """Return a deterministic portfolio id."""
    material = "|".join([tenant_id, name.strip().casefold(), str(created_at_ms)]).encode()
    return f"pf_{sha256_hex(material)[:24]}"


@dataclass(frozen=True, slots=True)
class ParsedUpload:
    """What one uploaded file produced."""

    entries: tuple[PortfolioEntry, ...]
    rejected: tuple[RejectedSubject, ...]
    duplicates: tuple[RejectedSubject, ...]
    receipt: UploadReceipt
    columns: tuple[str, ...] = ()

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns after an upload."""
        return {
            "receipt": self.receipt.to_row(),
            "columns": list(self.columns),
            "accepted": [entry.to_row() for entry in self.entries],
            "rejected": [item.to_row() for item in self.rejected],
            "duplicates": [item.to_row() for item in self.duplicates],
        }


def parse_csv(content: bytes | str, *, at_ms: int, max_entries: int = MAX_ENTRIES) -> ParsedUpload:
    """Read a portfolio file.

    Every line reaches exactly one outcome: accepted, duplicate of an earlier line, or rejected
    with a reason. A blank line is not an outcome and is not counted as one - it is skipped
    before the accounting, because an empty line in a CSV is a formatting artefact and not a
    customer's intention.

    Raises:
        ScreeningError: if the file is not decodable as UTF-8, carries no recognised column, or
            holds more entries than one portfolio may.
    """
    if isinstance(content, bytes):
        if len(content) > MAX_UPLOAD_BYTES:
            raise ScreeningError(
                "the uploaded file is larger than the API reads",
                bytes=len(content),
                limit=MAX_UPLOAD_BYTES,
            )
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ScreeningError(
                "the uploaded file is not UTF-8 text",
                detail=str(exc),
                hint="export the file as UTF-8 CSV",
            ) from exc
    else:
        text = content

    reader = csv.DictReader(io.StringIO(text))
    raw_columns = reader.fieldnames or []
    mapping = {name: _header_key(name) for name in raw_columns}
    recognised = tuple(sorted({value for value in mapping.values() if value in COLUMNS}))
    if not recognised:
        raise ScreeningError(
            "the uploaded file has no column this API recognises",
            columns=list(raw_columns),
            expected=list(COLUMNS),
        )

    entries: list[PortfolioEntry] = []
    rejected: list[RejectedSubject] = []
    duplicates: list[RejectedSubject] = []
    seen: dict[str, int] = {}
    lines = 0
    for index, raw in enumerate(reader, start=2):  # line 1 is the header
        if all(not str(value or "").strip() for value in raw.values()):
            continue  # a blank line is a formatting artefact, not a row
        lines += 1
        row = {
            mapping[name]: value
            for name, value in raw.items()
            if name in mapping and mapping[name] in COLUMNS
        }
        client_ref = str(row.get("client_ref") or "").strip()
        if any(
            str(value or "").strip().casefold() == key
            for key, value in row.items()
            if key in ("imo", "name", "mmsi")
        ):
            rejected.append(
                RejectedSubject(
                    index=index,
                    reason="this line repeats the header",
                    client_ref=client_ref,
                    raw=dict(row),
                )
            )
            continue
        try:
            subject = subject_from_row(row, index=index)
        except (ScreeningError, ValueError) as exc:
            rejected.append(
                RejectedSubject(
                    index=index,
                    reason=str(exc).split(" (")[0],
                    client_ref=client_ref,
                    raw=dict(row),
                )
            )
            continue
        if subject.vessel_key in seen:
            duplicates.append(
                RejectedSubject(
                    index=index,
                    reason=f"the same hull is already on line {seen[subject.vessel_key]}",
                    client_ref=client_ref,
                    raw=dict(row),
                )
            )
            continue
        seen[subject.vessel_key] = index
        entries.append(PortfolioEntry(subject=subject, added_at_ms=at_ms, line=index))
        if len(entries) > max_entries:
            raise ScreeningError(
                "the uploaded file holds more hulls than one portfolio may",
                entries=len(entries),
                limit=max_entries,
            )

    receipt = UploadReceipt(
        lines=lines,
        accepted=len(entries),
        duplicates=len(duplicates),
        rejected=len(rejected),
    )
    receipt.assert_conserved()
    return ParsedUpload(
        entries=tuple(entries),
        rejected=tuple(rejected),
        duplicates=tuple(duplicates),
        receipt=receipt,
        columns=recognised,
    )


def build_portfolio(
    *,
    tenant_id: str,
    name: str,
    created_by: str,
    at_ms: int,
    entries: Iterable[PortfolioEntry],
    webhook_url: str = "",
    labels: Sequence[str] = (),
) -> Portfolio:
    """Build a portfolio from parsed entries.

    Raises:
        ScreeningError: if it has no name or no hulls. An empty portfolio is a monitoring
            subscription that will never fire and will look healthy doing it.
    """
    found = tuple(entries)
    if not name.strip():
        raise ScreeningError("a portfolio needs a name", tenant_id=tenant_id)
    if not found:
        raise ScreeningError(
            "a portfolio with no vessels would monitor nothing", tenant_id=tenant_id, name=name
        )
    return Portfolio(
        portfolio_id=portfolio_id_for(tenant_id=tenant_id, name=name, created_at_ms=at_ms),
        tenant_id=tenant_id,
        name=name.strip(),
        created_at_ms=at_ms,
        created_by=created_by,
        entries=found,
        webhook_url=webhook_url,
        labels=tuple(labels),
    )
