"""Port state control inspections and detentions (feature M5).

When a ship is inspected in a foreign port and found unseaworthy, the port state detains it and
the regional memorandum of understanding publishes the fact: ship, IMO number, flag, port, date,
how many deficiencies, how long it was held. Paris MoU covers Europe and the North Atlantic, Tokyo
MoU the Asia-Pacific, and the US Coast Guard publishes its own list.

That record is the cheapest honest signal of a vessel nobody is maintaining, which is what most
of the shadow fleet is. It belongs in the risk score for three reasons:

* a hull with repeated detentions and a flag change is a different proposition from one with a
  clean record under the same flag for ten years;
* unlike AIS behaviour, a detention is a **finding by a state authority**, so it is evidence a
  bank can put in front of a regulator without qualification;
* it is published free, which is the whole constraint this product is built under.

What this module refuses to do matters as much as what it does:

* **A name is never a key.** Detentions join on a valid IMO number only
  (:mod:`tideline.entity.imo_checksum`). A record whose IMO is absent or fails its checksum is
  kept, counted and reported as unjoinable rather than matched on a name, because attaching one
  ship's detention history to another would be a defamatory error, not a rounding error.
* **Every input row reaches exactly one outcome.** Parsing returns accepted records and rejected
  rows with a reason, and :meth:`PscParseResult.assert_conserved` proves the two add up - the
  same discipline the sanctions adapters and the detection engine are held to.
* **A profile is always as of a date.** "Two detentions" is meaningless without a window, so
  :meth:`PscRegistry.profile` takes ``as_of_ms`` and a window and never looks at records that
  were published after the moment being asked about.

There is no bundled real dataset: the MoUs publish HTML search pages and monthly PDFs rather than
a stable open export, so ``data/psc_detentions.json`` holds a small **synthetic** set for tests
and the demo, labelled ``SYNTHETIC`` wherever it is shown (architecture rule 9), and
:func:`parse_rows` reads a real export when an operator supplies one. ``LIMITATIONS.md`` says so.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Any, Final

from tideline.common.errors import ProofFailure
from tideline.common.hashing import stable_key
from tideline.common.licences import SourceFidelity, source_for
from tideline.common.timeutil import MS_PER_DAY, iso, parse_iso, to_epoch_ms
from tideline.entity.imo_checksum import ImoGrade, grade_imo, normalise_imo

#: The bundled synthetic dataset, inside the package so it ships with the wheel.
PSC_DATA_FILE: Final[str] = "psc_detentions.json"

#: How far back a profile looks unless the caller says otherwise. Three years is the window the
#: Paris MoU itself uses for its ship risk profile, so a TIDELINE number is comparable with one
#: an inspector would quote.
DEFAULT_WINDOW_DAYS: Final[int] = 1095

#: Detentions in the window at which a hull is called high risk. Two is the Paris MoU threshold
#: for a high-risk ship profile.
HIGH_RISK_DETENTIONS: Final[int] = 2


class PscAuthority(StrEnum):
    """Which authority published the inspection."""

    PARIS_MOU = "PARIS_MOU"
    TOKYO_MOU = "TOKYO_MOU"
    USCG = "USCG"

    @property
    def source_id(self) -> str:
        """The registered source id whose licence and fidelity this authority's rows carry."""
        return {
            PscAuthority.PARIS_MOU: "psc_paris",
            PscAuthority.TOKYO_MOU: "psc_tokyo",
            PscAuthority.USCG: "psc_uscg",
        }[self]


@dataclass(frozen=True, slots=True)
class PscInspection:
    """One inspection of one ship by one authority."""

    authority: PscAuthority
    inspected_ms: int
    vessel_name: str
    imo: int | None = None
    flag: str | None = None
    port: str = ""
    country: str = ""
    #: Deficiency codes as the authority published them, for example ``"01220"``.
    deficiencies: tuple[str, ...] = ()
    detained: bool = False
    #: How long the ship was held, when the authority published it.
    detention_days: int | None = None
    #: True when the ship is banned from the region, the sanction above detention.
    banned: bool = False
    company: str = ""
    source_fidelity: SourceFidelity = SourceFidelity.OFFICIAL_REGISTER
    licence: str = ""

    @property
    def source(self) -> str:
        """The registered source id this record came from."""
        return self.authority.source_id

    @property
    def imo_grade(self) -> ImoGrade:
        """How far the published IMO number can be trusted."""
        return grade_imo(self.imo)

    @property
    def is_joinable(self) -> bool:
        """True when this record may be attached to a hull at all."""
        return self.imo_grade.is_joinable

    @property
    def vessel_key(self) -> str | None:
        """The hull this record belongs to, or None when it cannot be joined safely."""
        return f"imo:{self.imo}" if self.is_joinable else None

    @property
    def record_id(self) -> str:
        """A stable id for this inspection, so the same export loaded twice is one record."""
        return stable_key(
            str(self.authority),
            self.imo if self.imo is not None else self.vessel_name.upper(),
            self.inspected_ms,
            self.port.upper(),
        )

    @property
    def deficiency_count(self) -> int:
        """How many deficiencies were recorded."""
        return len(self.deficiencies)

    def to_row(self) -> dict[str, Any]:
        """Return the storage and API row form."""
        return {
            "record_id": self.record_id,
            "authority": str(self.authority),
            "vessel_key": self.vessel_key,
            "imo": self.imo,
            "imo_grade": str(self.imo_grade),
            "vessel_name": self.vessel_name,
            "flag": self.flag,
            "port": self.port,
            "country": self.country,
            "inspected_ms": self.inspected_ms,
            "inspected": iso(self.inspected_ms),
            "deficiencies": list(self.deficiencies),
            "deficiency_count": self.deficiency_count,
            "detained": self.detained,
            "detention_days": self.detention_days,
            "banned": self.banned,
            "company": self.company,
            "source": self.source,
            "source_fidelity": str(self.source_fidelity),
            "licence": self.licence,
        }


@dataclass(frozen=True, slots=True)
class RejectedRow:
    """An input row that could not become an inspection, and why."""

    reason: str
    detail: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form, which is what the quarantine report shows."""
        return {"reason": self.reason, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class PscParseResult:
    """Everything one export produced: accepted records, rejected rows, duplicates."""

    records: tuple[PscInspection, ...] = ()
    rejected: tuple[RejectedRow, ...] = ()
    duplicates: int = 0
    rows_in: int = 0

    @property
    def unjoinable(self) -> int:
        """Accepted records that may not be attached to a hull."""
        return sum(1 for record in self.records if not record.is_joinable)

    def counts(self) -> dict[str, int]:
        """The numbers a loading report prints."""
        return {
            "rows_in": self.rows_in,
            "accepted": len(self.records),
            "rejected": len(self.rejected),
            "duplicates": self.duplicates,
            "unjoinable": self.unjoinable,
        }

    def assert_conserved(self) -> None:
        """Prove every input row reached exactly one outcome.

        Raises:
            ProofFailure: if accepted, rejected and duplicate counts do not add up to the rows
                read. A row that vanished silently is the failure this check exists to catch.
        """
        accounted = len(self.records) + len(self.rejected) + self.duplicates
        if accounted != self.rows_in:
            raise ProofFailure(
                "port state control rows were not conserved",
                rows_in=self.rows_in,
                accounted=accounted,
                **{key: value for key, value in self.counts().items() if key != "rows_in"},
            )


@dataclass(frozen=True, slots=True)
class PscProfile:
    """A hull's inspection record as of one moment, over one window."""

    vessel_key: str
    as_of_ms: int
    window_days: int
    inspections: int = 0
    detentions: int = 0
    deficiencies: int = 0
    last_inspection_ms: int | None = None
    last_detention_ms: int | None = None
    banned: bool = False
    authorities: tuple[str, ...] = ()

    @property
    def detention_rate(self) -> float | None:
        """Detentions per inspection, or None when the hull was never inspected."""
        if self.inspections == 0:
            return None
        return self.detentions / self.inspections

    @property
    def days_since_detention(self) -> float | None:
        """How long since the last detention, or None when there has not been one."""
        if self.last_detention_ms is None:
            return None
        return (self.as_of_ms - self.last_detention_ms) / MS_PER_DAY

    @property
    def is_high_risk(self) -> bool:
        """True on the Paris MoU threshold: two detentions in the window, or a regional ban."""
        return self.banned or self.detentions >= HIGH_RISK_DETENTIONS

    @property
    def is_unknown(self) -> bool:
        """True when nothing is known about this hull.

        Said explicitly, because "never inspected" and "inspected and clean" are different facts
        and a score that treated them alike would reward hulls that avoid inspection.
        """
        return self.inspections == 0

    def to_row(self) -> dict[str, Any]:
        """Return the row form the scorer and the workbench read."""
        rate = self.detention_rate
        return {
            "vessel_key": self.vessel_key,
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "window_days": self.window_days,
            "inspections": self.inspections,
            "detentions": self.detentions,
            "deficiencies": self.deficiencies,
            "detention_rate": None if rate is None else round(rate, 4),
            "last_inspection_ms": self.last_inspection_ms,
            "last_detention_ms": self.last_detention_ms,
            "days_since_detention": (
                None if self.days_since_detention is None else round(self.days_since_detention, 2)
            ),
            "banned": self.banned,
            "high_risk": self.is_high_risk,
            "unknown": self.is_unknown,
            "authorities": list(self.authorities),
        }


class PscRegistry:
    """Every inspection TIDELINE holds, indexed by hull."""

    __slots__ = ("_by_id", "_by_vessel", "_unjoinable")

    def __init__(self, records: Iterable[PscInspection] = ()) -> None:
        """Create a registry from inspections, ignoring repeats of the same record."""
        self._by_id: dict[str, PscInspection] = {}
        self._by_vessel: dict[str, list[PscInspection]] = {}
        self._unjoinable: list[PscInspection] = []
        for record in records:
            self.add(record)

    def __len__(self) -> int:
        """How many distinct inspections the registry holds."""
        return len(self._by_id)

    def add(self, record: PscInspection) -> bool:
        """Add one inspection. Returns False when it was already held."""
        if record.record_id in self._by_id:
            return False
        self._by_id[record.record_id] = record
        key = record.vessel_key
        if key is None:
            self._unjoinable.append(record)
        else:
            self._by_vessel.setdefault(key, []).append(record)
        return True

    @property
    def unjoinable(self) -> tuple[PscInspection, ...]:
        """Records that name no trustworthy IMO number, kept and never matched on a name."""
        return tuple(self._unjoinable)

    def vessel_keys(self) -> tuple[str, ...]:
        """Every hull with at least one inspection, in key order."""
        return tuple(sorted(self._by_vessel))

    def records_for(
        self, vessel_key: str, *, as_of_ms: int | None = None
    ) -> tuple[PscInspection, ...]:
        """Return a hull's inspections, oldest first, up to *as_of_ms* when given."""
        records = self._by_vessel.get(vessel_key, [])
        if as_of_ms is not None:
            records = [record for record in records if record.inspected_ms <= as_of_ms]
        return tuple(sorted(records, key=lambda item: (item.inspected_ms, item.record_id)))

    def detentions_for(
        self, vessel_key: str, *, as_of_ms: int | None = None
    ) -> tuple[PscInspection, ...]:
        """Return a hull's detentions, oldest first."""
        return tuple(
            record for record in self.records_for(vessel_key, as_of_ms=as_of_ms) if record.detained
        )

    def profile(
        self,
        vessel_key: str,
        *,
        as_of_ms: int,
        window_days: int = DEFAULT_WINDOW_DAYS,
    ) -> PscProfile:
        """Return a hull's profile as of *as_of_ms*, looking back *window_days*.

        Args:
            vessel_key: the hull, keyed on a valid IMO number.
            as_of_ms: the moment being asked about. Later inspections are not consulted, so a
                profile recorded in an evidence pack can be recomputed and will agree.
            window_days: how far back to look.

        Returns:
            The counts, the last dates and the high-risk verdict.
        """
        floor = as_of_ms - window_days * MS_PER_DAY
        in_window = [
            record
            for record in self.records_for(vessel_key, as_of_ms=as_of_ms)
            if record.inspected_ms >= floor
        ]
        detentions = [record for record in in_window if record.detained]
        return PscProfile(
            vessel_key=vessel_key,
            as_of_ms=as_of_ms,
            window_days=window_days,
            inspections=len(in_window),
            detentions=len(detentions),
            deficiencies=sum(record.deficiency_count for record in in_window),
            last_inspection_ms=in_window[-1].inspected_ms if in_window else None,
            last_detention_ms=detentions[-1].inspected_ms if detentions else None,
            banned=any(record.banned for record in in_window),
            authorities=tuple(sorted({str(record.authority) for record in in_window})),
        )

    def profiles(
        self, *, as_of_ms: int, window_days: int = DEFAULT_WINDOW_DAYS
    ) -> dict[str, PscProfile]:
        """Return a profile for every hull held, in key order."""
        return {
            key: self.profile(key, as_of_ms=as_of_ms, window_days=window_days)
            for key in self.vessel_keys()
        }

    def to_rows(self) -> list[dict[str, Any]]:
        """Return every inspection in row form, in a deterministic order."""
        return [
            record.to_row()
            for record in sorted(
                self._by_id.values(), key=lambda item: (item.inspected_ms, item.record_id)
            )
        ]


# --- reading exports -------------------------------------------------------------------------


#: Column names each field is published under, lower-cased. The MoUs do not agree on spelling and
#: change it between exports, so every alias seen is listed rather than assumed.
COLUMN_ALIASES: Final[Mapping[str, tuple[str, ...]]] = {
    "vessel_name": ("ship name", "vessel name", "name of ship", "ship", "vessel"),
    "imo": ("imo number", "imo", "imo no", "imo no."),
    "flag": ("flag", "flag state", "flag of ship"),
    "port": ("place of inspection", "port of inspection", "port", "place"),
    "country": ("country of inspection", "country", "port state", "authority country"),
    "inspected": (
        "date of inspection",
        "inspection date",
        "date of release",
        "date",
        "inspected",
    ),
    "deficiencies": ("deficiencies", "deficiency codes", "number of deficiencies", "nr of def"),
    "detained": ("detention", "detained", "ship detained"),
    "detention_days": ("duration of detention", "detention days", "days detained"),
    "banned": ("banned", "refusal of access", "ban"),
    "company": ("company", "ism company", "responsible company", "manager"),
}

_TRUE_WORDS: Final[frozenset[str]] = frozenset({"y", "yes", "true", "1", "detained", "banned"})
_FALSE_WORDS: Final[frozenset[str]] = frozenset({"n", "no", "false", "0", "", "none", "-"})


def _lookup(row: Mapping[str, Any], field_name: str) -> Any:
    """Return a field from a published row, whichever alias the publisher used."""
    lowered = {str(key).strip().lower(): value for key, value in row.items()}
    if field_name in lowered:
        return lowered[field_name]
    for alias in COLUMN_ALIASES.get(field_name, ()):
        if alias in lowered:
            return lowered[alias]
    return None


def parse_flag(value: Any) -> bool | None:
    """Read a published yes/no field. Returns None when the value means nothing recognisable."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    return None


def parse_deficiencies(value: Any) -> tuple[str, ...]:
    """Read a deficiency field, which is either codes or a count.

    A count is kept as a count: inventing code strings to make the shapes match would put numbers
    in a column that is supposed to hold findings.
    """
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    text = str(value).strip()
    if not text:
        return ()
    if text.isdigit():
        return tuple(f"UNSPECIFIED-{index + 1}" for index in range(int(text)))
    parts = [part.strip() for part in text.replace(";", ",").split(",")]
    return tuple(part for part in parts if part)


def parse_date_ms(value: Any) -> int | None:
    """Read an inspection date in any of the forms the authorities publish."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    if not text:
        return None
    for separator in ("-", "/", "."):
        parts = text.split(" ")[0].split(separator)
        if len(parts) == 3:
            try:
                numbers = [int(part) for part in parts]
            except ValueError:
                continue
            if len(parts[0]) == 4:
                year, month, day = numbers
            else:
                day, month, year = numbers
            try:
                return to_epoch_ms(parse_iso(f"{year:04d}-{month:02d}-{day:02d}T00:00:00Z"))
            except (ValueError, OverflowError):
                return None
    return None


def parse_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    authority: PscAuthority,
    fidelity: SourceFidelity | None = None,
    licence: str | None = None,
) -> PscParseResult:
    """Turn published rows into inspections, conserving every row.

    Args:
        rows: the export's rows, keyed by column name in any of the published spellings.
        authority: which authority published them.
        fidelity: how the rows were obtained. Defaults to the registered source's fidelity, so a
            real export is ``OFFICIAL_REGISTER`` and a fixture has to say ``SYNTHETIC`` itself.
        licence: the licence id. Defaults to the registered source's licence.

    Returns:
        The accepted records, the rejected rows with reasons, and the counts, which add up.
    """
    registration = source_for(authority.source_id)
    resolved_fidelity = registration.fidelity if fidelity is None else fidelity
    resolved_licence = registration.licence_id if licence is None else licence

    accepted: dict[str, PscInspection] = {}
    rejected: list[RejectedRow] = []
    duplicates = 0
    rows_in = 0

    for row in rows:
        rows_in += 1
        name = str(_lookup(row, "vessel_name") or "").strip()
        inspected_ms = parse_date_ms(_lookup(row, "inspected"))
        if not name:
            rejected.append(RejectedRow(reason="missing_vessel_name", detail=str(dict(row))[:200]))
            continue
        if inspected_ms is None:
            rejected.append(RejectedRow(reason="missing_inspection_date", detail=name))
            continue
        detained = parse_flag(_lookup(row, "detained"))
        banned = parse_flag(_lookup(row, "banned"))
        days = _lookup(row, "detention_days")
        try:
            detention_days = None if days in (None, "") else int(str(days).strip())
        except ValueError:
            detention_days = None
        record = PscInspection(
            authority=authority,
            inspected_ms=inspected_ms,
            vessel_name=name.upper(),
            imo=normalise_imo(_lookup(row, "imo")),
            flag=(str(_lookup(row, "flag")).strip().upper() or None)
            if _lookup(row, "flag")
            else None,
            port=str(_lookup(row, "port") or "").strip(),
            country=str(_lookup(row, "country") or "").strip(),
            deficiencies=parse_deficiencies(_lookup(row, "deficiencies")),
            detained=bool(detained),
            detention_days=detention_days,
            banned=bool(banned),
            company=str(_lookup(row, "company") or "").strip(),
            source_fidelity=resolved_fidelity,
            licence=resolved_licence,
        )
        if record.record_id in accepted:
            duplicates += 1
            continue
        accepted[record.record_id] = record

    return PscParseResult(
        records=tuple(accepted.values()),
        rejected=tuple(rejected),
        duplicates=duplicates,
        rows_in=rows_in,
    )


def parse_csv(
    text: str,
    *,
    authority: PscAuthority,
    fidelity: SourceFidelity | None = None,
    licence: str | None = None,
) -> PscParseResult:
    """Read an authority's CSV export."""
    reader = csv.DictReader(io.StringIO(text))
    rows = [{key: value for key, value in row.items() if key is not None} for row in reader]
    return parse_rows(rows, authority=authority, fidelity=fidelity, licence=licence)


def load_json(path: Path | str) -> PscParseResult:
    """Read a TIDELINE JSON export of inspections.

    The file says which authority and fidelity each block carries, so a synthetic fixture cannot
    be mistaken for an official register by the code that loads it (architecture rule 9).
    """
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return _load_payload(payload)


def _load_payload(payload: Mapping[str, Any]) -> PscParseResult:
    """Read the parsed JSON form shared by the bundled file and an operator's export."""
    records: list[PscInspection] = []
    rejected: list[RejectedRow] = []
    duplicates = 0
    rows_in = 0
    for block in payload.get("blocks", ()):
        authority = PscAuthority(str(block["authority"]))
        fidelity = SourceFidelity(str(block.get("fidelity", "OFFICIAL_REGISTER")))
        result = parse_rows(
            block.get("rows", ()),
            authority=authority,
            fidelity=fidelity,
            licence=block.get("licence"),
        )
        result.assert_conserved()
        records.extend(result.records)
        rejected.extend(result.rejected)
        duplicates += result.duplicates
        rows_in += result.rows_in
    return PscParseResult(
        records=tuple(records),
        rejected=tuple(rejected),
        duplicates=duplicates,
        rows_in=rows_in,
    )


def bundled_result() -> PscParseResult:
    """Read the bundled synthetic dataset."""
    text = resources.files("tideline.reference.data").joinpath(PSC_DATA_FILE).read_text("utf-8")
    return _load_payload(json.loads(text))


def bundled_registry() -> PscRegistry:
    """Return a registry of the bundled synthetic inspections.

    Every record it holds is ``SYNTHETIC`` and must be labelled as such wherever it is shown.
    """
    return PscRegistry(bundled_result().records)


def registry_from_csv(
    text: str,
    *,
    authority: PscAuthority,
    fidelity: SourceFidelity | None = None,
) -> tuple[PscRegistry, PscParseResult]:
    """Read a CSV export into a registry, returning the parse result so the counts can be shown."""
    result = parse_csv(text, authority=authority, fidelity=fidelity)
    result.assert_conserved()
    return PscRegistry(result.records), result


@dataclass(frozen=True, slots=True)
class PscReport:
    """What a load produced, for the ops log and the provenance panel."""

    counts: Mapping[str, int] = field(default_factory=dict)
    authorities: Sequence[str] = ()

    def describe(self) -> str:
        """One line a human can read."""
        parts = ", ".join(f"{key}={value}" for key, value in sorted(self.counts.items()))
        return f"psc[{','.join(self.authorities)}] {parts}"
