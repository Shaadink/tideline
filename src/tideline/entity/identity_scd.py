"""IMO-anchored identity history (feature M5).

A hull keeps its IMO number for life and changes everything else: MMSI, name, call sign, flag,
sometimes several at once, sometimes four times in a year. That history *is* the dark-fleet
signal, and it is only legible if it is stored as a history rather than as a current value.

So identity is a slowly-changing dimension, type 2, anchored on the IMO number: one row per span
during which the hull called itself one thing, ``[valid_from_ms, valid_to_ms)``, the open span
ending at the sentinel. Asking what a hull was called on a date is then a range lookup, and
"renamed three times in six months" is a count rather than an impression.

Three decisions worth stating, because each is a place the obvious implementation is wrong:

* **A missing attribute closes nothing.** AIS static messages routinely omit fields; a hull that
  stops reporting its call sign has not lost it. Only a value that changed from one non-null
  value to a different one opens a new span (the same rule the identity detector applies, D-059).
* **Observations may arrive late, and the history still has to be right.** Spans are rebuilt from
  the whole observation set in event-time order rather than appended to, so a backfilled
  observation from last week lands where it belongs instead of at the end.
* **The anchor is the IMO only when the IMO is trustworthy.** An invalid checksum is not a hull
  identity (see :mod:`tideline.entity.imo_checksum`), so those observations are anchored on
  ``mmsi:`` instead and the grade is recorded. Joining two hulls because they both transmitted
  the same mis-keyed number is exactly the error this module exists to prevent.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from tideline.common.timeutil import SENTINEL_END_MS, iso
from tideline.entity.imo_checksum import ImoGrade, grade_imo

#: The attributes an identity span tracks. Order is the order a change is reported in.
TRACKED: Final[tuple[str, ...]] = ("mmsi", "vessel_name", "call_sign", "flag", "ship_type")


@dataclass(frozen=True, slots=True)
class IdentityFacts:
    """What a hull said about itself, normalised for comparison."""

    mmsi: int | None = None
    vessel_name: str | None = None
    call_sign: str | None = None
    flag: str | None = None
    ship_type: int | None = None

    def as_mapping(self) -> dict[str, Any]:
        """The tracked attributes, keyed by name."""
        return {
            "mmsi": self.mmsi,
            "vessel_name": self.vessel_name,
            "call_sign": self.call_sign,
            "flag": self.flag,
            "ship_type": self.ship_type,
        }

    def merge(self, other: IdentityFacts) -> IdentityFacts:
        """Return these facts updated by *other*, where *other* actually reported something.

        A None in *other* means "not reported", never "no longer has one", so it leaves the
        existing value alone. This is the rule the whole module turns on.
        """
        mine = self.as_mapping()
        theirs = other.as_mapping()
        merged = {key: theirs[key] if theirs[key] is not None else mine[key] for key in mine}
        return IdentityFacts(**merged)

    def differences(self, other: IdentityFacts) -> tuple[str, ...]:
        """Return the attributes that changed from these facts to *other*.

        Only non-null to different non-null counts. A field that went missing is not a change.
        """
        mine = self.as_mapping()
        theirs = other.as_mapping()
        return tuple(
            key
            for key in TRACKED
            if theirs[key] is not None and mine[key] is not None and theirs[key] != mine[key]
        )


def normalise_text(value: str | None) -> str | None:
    """Return a name or call sign in the form two observations are compared in."""
    if value is None:
        return None
    collapsed = " ".join(str(value).split()).upper()
    return collapsed or None


@dataclass(frozen=True, slots=True)
class IdentityObservation:
    """One report of what a hull called itself, at one moment."""

    event_ts_ms: int
    imo: int | None = None
    mmsi: int | None = None
    vessel_name: str | None = None
    call_sign: str | None = None
    flag: str | None = None
    ship_type: int | None = None
    event_id: str = ""
    source: str = ""

    @property
    def imo_grade(self) -> ImoGrade:
        """How far the reported IMO number can be trusted."""
        return grade_imo(self.imo)

    @property
    def vessel_key(self) -> str:
        """The key this observation is anchored on.

        The IMO number when it is valid - it outlives every other attribute - and the MMSI
        otherwise. An IMO that fails its own checksum is not an identity (D-071).
        """
        if self.imo_grade.is_joinable and self.imo is not None:
            return f"imo:{self.imo}"
        return f"mmsi:{self.mmsi}" if self.mmsi is not None else "unknown"

    def facts(self) -> IdentityFacts:
        """The tracked attributes, normalised."""
        return IdentityFacts(
            mmsi=self.mmsi,
            vessel_name=normalise_text(self.vessel_name),
            call_sign=normalise_text(self.call_sign),
            flag=normalise_text(self.flag),
            ship_type=self.ship_type,
        )


@dataclass(frozen=True, slots=True)
class IdentitySpan:
    """One period during which a hull's identity did not change."""

    vessel_key: str
    facts: IdentityFacts
    valid_from_ms: int
    valid_to_ms: int = SENTINEL_END_MS
    #: Which attributes changed to open this span. Empty for the first one.
    changed: tuple[str, ...] = ()
    observations: int = 1
    event_ids: tuple[str, ...] = ()

    @property
    def is_open(self) -> bool:
        """True while this is what the hull currently calls itself."""
        return self.valid_to_ms == SENTINEL_END_MS

    @property
    def duration_ms(self) -> int | None:
        """How long the identity held, or None while it still does."""
        if self.is_open:
            return None
        return self.valid_to_ms - self.valid_from_ms

    def covers(self, ts_ms: int) -> bool:
        """True when this span was in force at *ts_ms*."""
        return self.valid_from_ms <= ts_ms < self.valid_to_ms

    def to_row(self) -> dict[str, Any]:
        """Return the Delta/Postgres row form."""
        return {
            "vessel_key": self.vessel_key,
            **self.facts.as_mapping(),
            "valid_from_ms": self.valid_from_ms,
            "valid_to_ms": self.valid_to_ms,
            "valid_from": iso(self.valid_from_ms),
            "valid_to": None if self.is_open else iso(self.valid_to_ms),
            "changed": list(self.changed),
            "observations": self.observations,
            "is_current": self.is_open,
        }


@dataclass(frozen=True, slots=True)
class IdentityChange:
    """A transition from one identity span to the next."""

    vessel_key: str
    at_ms: int
    changed: tuple[str, ...]
    before: IdentityFacts
    after: IdentityFacts

    @property
    def count(self) -> int:
        """How many attributes changed at once."""
        return len(self.changed)

    def describe(self) -> str:
        """One line a human can read."""
        before = self.before.as_mapping()
        after = self.after.as_mapping()
        parts = [f"{key}: {before[key]!r} -> {after[key]!r}" for key in self.changed]
        return f"{self.vessel_key} at {iso(self.at_ms)}: " + "; ".join(parts)

    def to_row(self) -> dict[str, Any]:
        """Return the row form shown in the workbench and carried in evidence packs."""
        before = self.before.as_mapping()
        after = self.after.as_mapping()
        return {
            "vessel_key": self.vessel_key,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "changed": list(self.changed),
            "count": self.count,
            "before": {key: before[key] for key in self.changed},
            "after": {key: after[key] for key in self.changed},
        }


@dataclass(frozen=True, slots=True)
class IdentityHistory:
    """Every identity one hull has had, as a type-2 dimension."""

    vessel_key: str
    spans: tuple[IdentitySpan, ...] = ()
    #: Observations that could not be anchored on this hull at all.
    rejected: int = 0
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def current(self) -> IdentitySpan | None:
        """The open span, if the hull has been seen at all."""
        return self.spans[-1] if self.spans else None

    @property
    def change_count(self) -> int:
        """How many times this hull's identity changed."""
        return max(len(self.spans) - 1, 0)

    def at(self, ts_ms: int) -> IdentitySpan | None:
        """The span in force at *ts_ms*, or None when the hull was not yet known."""
        for span in self.spans:
            if span.covers(ts_ms):
                return span
        return None

    def name_at(self, ts_ms: int) -> str | None:
        """What the hull was called at *ts_ms*."""
        span = self.at(ts_ms)
        return None if span is None else span.facts.vessel_name

    def changes(self) -> tuple[IdentityChange, ...]:
        """Every transition, oldest first."""
        out: list[IdentityChange] = []
        for previous, following in zip(self.spans, self.spans[1:], strict=False):
            out.append(
                IdentityChange(
                    vessel_key=self.vessel_key,
                    at_ms=following.valid_from_ms,
                    changed=following.changed,
                    before=previous.facts,
                    after=following.facts,
                )
            )
        return tuple(out)

    def changes_in(self, *, from_ms: int, to_ms: int) -> tuple[IdentityChange, ...]:
        """Transitions in the half-open window ``[from_ms, to_ms)``."""
        return tuple(change for change in self.changes() if from_ms <= change.at_ms < to_ms)

    def names(self) -> tuple[str, ...]:
        """Every name this hull has used, oldest first, without repeats."""
        seen: dict[str, None] = {}
        for span in self.spans:
            if span.facts.vessel_name is not None:
                seen.setdefault(span.facts.vessel_name, None)
        return tuple(seen)

    def flags(self) -> tuple[str, ...]:
        """Every flag this hull has flown, oldest first, without repeats."""
        seen: dict[str, None] = {}
        for span in self.spans:
            if span.facts.flag is not None:
                seen.setdefault(span.facts.flag, None)
        return tuple(seen)

    def to_rows(self) -> list[dict[str, Any]]:
        """Return the whole dimension in row form."""
        return [span.to_row() for span in self.spans]


def build_history(
    observations: Iterable[IdentityObservation],
    *,
    vessel_key: str | None = None,
) -> IdentityHistory:
    """Build one hull's identity history from its observations.

    Rebuilt from the whole set in event-time order rather than appended to, so a late
    observation lands where it belongs. Observations that anchor on a different hull are counted
    as rejected rather than quietly folded in: a history that silently absorbed another vessel's
    identity would be worse than no history.

    Args:
        observations: the reports, in any order.
        vessel_key: the hull these are about. Taken from the first observation when omitted.

    Returns:
        The hull's spans, oldest first, with the last one open.
    """
    ordered = sorted(observations, key=lambda item: (item.event_ts_ms, item.event_id))
    if not ordered:
        return IdentityHistory(vessel_key=vessel_key or "unknown")

    key = vessel_key or ordered[0].vessel_key
    spans: list[IdentitySpan] = []
    rejected = 0
    facts = IdentityFacts()
    event_ids: list[str] = []
    observations_in_span = 0
    opened_at = ordered[0].event_ts_ms
    changed: tuple[str, ...] = ()

    for observation in ordered:
        if observation.vessel_key != key:
            rejected += 1
            continue
        incoming = observation.facts()
        merged = facts.merge(incoming)
        differences = facts.differences(incoming)

        if not spans and observations_in_span == 0:
            facts = merged
            opened_at = observation.event_ts_ms
            observations_in_span = 1
            event_ids = [observation.event_id] if observation.event_id else []
            continue

        if not differences:
            # Same identity, possibly filling in a field nobody had reported yet.
            facts = merged
            observations_in_span += 1
            if observation.event_id:
                event_ids.append(observation.event_id)
            continue

        spans.append(
            IdentitySpan(
                vessel_key=key,
                facts=facts,
                valid_from_ms=opened_at,
                valid_to_ms=observation.event_ts_ms,
                changed=changed,
                observations=observations_in_span,
                event_ids=tuple(event_ids),
            )
        )
        facts = merged
        opened_at = observation.event_ts_ms
        changed = differences
        observations_in_span = 1
        event_ids = [observation.event_id] if observation.event_id else []

    if observations_in_span:
        spans.append(
            IdentitySpan(
                vessel_key=key,
                facts=facts,
                valid_from_ms=opened_at,
                valid_to_ms=SENTINEL_END_MS,
                changed=changed,
                observations=observations_in_span,
                event_ids=tuple(event_ids),
            )
        )

    return IdentityHistory(vessel_key=key, spans=tuple(spans), rejected=rejected)


def build_histories(
    observations: Sequence[IdentityObservation],
) -> dict[str, IdentityHistory]:
    """Build a history per hull from a mixed batch of observations."""
    grouped: dict[str, list[IdentityObservation]] = {}
    for observation in observations:
        grouped.setdefault(observation.vessel_key, []).append(observation)
    return {key: build_history(group, vessel_key=key) for key, group in sorted(grouped.items())}


def identity_rows(histories: Mapping[str, IdentityHistory]) -> list[dict[str, Any]]:
    """Return every span of every hull in storage form, in a deterministic order."""
    rows: list[dict[str, Any]] = []
    for key in sorted(histories):
        rows.extend(histories[key].to_rows())
    return rows
