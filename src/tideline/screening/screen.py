"""Answering a screening question (feature M8).

The screener is a pure function of four things: the subject, the two time axes, and the ledger
as it stood. Nothing it returns depends on when it ran, which is the property that lets a
customer who acted on an answer in March reproduce that answer in December - including after a
list has been restated, because the ledger is bitemporal and the question names both axes.

Three rules are enforced here rather than left to the caller.

**Identifier hits and name hits are collected separately and never merged.** An IMO hit is a
statement about a hull; a name resemblance is a statement about two strings. Both travel in
``hits``, each labelled with its basis, and :func:`~tideline.screening.models.decide` reads only
the strongest.

**A delisted designation is not a hit, and a designation that had not yet come into force is not
a hit either.** Both are filtered through the ledger's own valid-time predicate, so "was this
vessel designated on 3 March" is answered by what was in force on 3 March and not by what is in
force today.

**Every answer says what it screened against.** The lists, the policy version and the caveats
travel with the result, because an answer whose scope nobody recorded cannot be defended.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from tideline.common.timeutil import Clock, SystemClock
from tideline.entity.fuzzy import Candidate, MatchKind, screen_name
from tideline.entity.graph import EntityGraph
from tideline.reference.sanctions.models import SanctionsAssertion
from tideline.screening.models import (
    MAX_BATCH,
    NAME_STRONG,
    NAME_THRESHOLD,
    SCREENING_POLICY,
    BatchReceipt,
    BatchResult,
    Decision,
    Hit,
    MatchBasis,
    RejectedSubject,
    ScreeningError,
    ScreeningResult,
    Subject,
    decide,
    result_id,
)

#: The caveat that goes on every answer: TIDELINE screens against the five free government lists
#: it holds, and a vessel absent from those may still be designated elsewhere.
SCOPE_CAVEAT: Final[str] = (
    "TIDELINE screens against the sanctions lists it holds: OFAC, UK (FCDO), EU, UN and the "
    "EU shipping annexes. A vessel absent from these may still be subject to measures in a "
    "jurisdiction TIDELINE does not ingest."
)

#: The caveat for an IMO that fails its own check digit. A publisher's typo, or a company number
#: printed where a hull number belongs - either way the number is used as given and the customer
#: is told.
BAD_CHECK_DIGIT_CAVEAT: Final[str] = (
    "The IMO number given does not pass the IMO check digit. It was screened as given, but it "
    "may be a transcription error or a company number rather than a hull number."
)

#: The caveat for a name-only subject.
NAME_ONLY_CAVEAT: Final[str] = (
    "This subject was screened by name only. Vessel names are short, reused and transliterated "
    "from several scripts, so a name result is a lead for a person to resolve and never a "
    "finding about a hull."
)


def _hit_from(
    assertion: SanctionsAssertion,
    *,
    basis: MatchBasis,
    confidence: float,
    matched_value: str,
    note: str = "",
) -> Hit:
    """Build a hit from a ledger row."""
    return Hit(
        basis=basis,
        list_id=assertion.list_id,
        subject_key=assertion.subject_key,
        subject_name=assertion.subject_name,
        programme=assertion.programme,
        measure=assertion.measure,
        valid_from_ms=assertion.valid_from_ms,
        assertion_id=assertion.assertion_id,
        confidence=confidence,
        matched_value=matched_value,
        source=assertion.source,
        licence=assertion.licence,
        note=note,
    )


class Screener:
    """Answers screening questions against a set of designations.

    Built over rows rather than over a live ledger connection so the same screener serves the
    API, the batch path, the chaos runner and the oracle; the caller decides which rows - "in
    force at valid time V, as believed at system time S" - and that decision is the bitemporal
    question itself.
    """

    __slots__ = ("_graph", "_policy", "_rows")

    def __init__(
        self,
        rows: Iterable[SanctionsAssertion],
        *,
        graph: EntityGraph | None = None,
        policy: str = SCREENING_POLICY,
    ) -> None:
        """Build a screener over the designations it will answer from."""
        self._rows = tuple(rows)
        self._graph = graph
        self._policy = policy

    @property
    def rows(self) -> tuple[SanctionsAssertion, ...]:
        """The designations this screener holds."""
        return self._rows

    @property
    def lists(self) -> tuple[str, ...]:
        """Which lists are represented, sorted."""
        return tuple(sorted({str(row.list_id) for row in self._rows}))

    def in_force(self, *, at_ms: int, known_at_ms: int) -> tuple[SanctionsAssertion, ...]:
        """Return the designations in force at a valid time, as believed at a system time.

        Both predicates are half-open, as everywhere else in the ledger, so a designation that
        ended at exactly the moment asked about is not in force, and a belief recorded at exactly
        the system time asked about is held.
        """
        return tuple(
            row
            for row in self._rows
            if row.valid_from_ms <= at_ms < row.valid_to_ms
            and row.system_from_ms <= known_at_ms < row.system_to_ms
        )

    def _identifier_hits(self, subject: Subject, rows: Sequence[SanctionsAssertion]) -> list[Hit]:
        """Return hits from the identifiers that identify ships."""
        found: list[Hit] = []
        for row in rows:
            if subject.imo is not None and row.imo == subject.imo:
                found.append(
                    _hit_from(
                        row,
                        basis=MatchBasis.IMO,
                        confidence=1.0,
                        matched_value=str(subject.imo),
                        note=(
                            ""
                            if subject.imo_is_valid
                            else "the IMO matched as given but fails its own check digit"
                        ),
                    )
                )
            elif subject.mmsi is not None and row.mmsi == subject.mmsi:
                found.append(
                    _hit_from(
                        row,
                        basis=MatchBasis.MMSI,
                        confidence=1.0,
                        matched_value=str(subject.mmsi),
                        note=(
                            "MMSI numbers are reassigned when a vessel re-flags and are "
                            "trivially spoofed; this corroborates, it does not identify"
                        ),
                    )
                )
        return found

    def _name_hits(
        self, subject: Subject, rows: Sequence[SanctionsAssertion], *, already: set[str]
    ) -> list[Hit]:
        """Return hits from a name resemblance, excluding subjects already matched by number."""
        if subject.name is None or len(subject.name.strip()) < 4:
            return []
        candidates: list[Candidate] = []
        by_key: dict[str, SanctionsAssertion] = {}
        for row in rows:
            if row.subject_key in already:
                continue
            candidates.append(
                Candidate(
                    name=row.subject_name,
                    subject_key=row.subject_key,
                    aliases=tuple(row.subject_aliases),
                )
            )
            by_key.setdefault(row.subject_key, row)
        found: list[Hit] = []
        for match in screen_name(subject.name, candidates, threshold=NAME_THRESHOLD):
            matched = by_key.get(match.subject_key or "")
            if matched is None:  # pragma: no cover - every candidate came from by_key
                continue
            basis = (
                MatchBasis.NAME_EXACT if match.kind is MatchKind.EXACT else MatchBasis.NAME_FUZZY
            )
            found.append(
                _hit_from(
                    matched,
                    basis=basis,
                    confidence=match.score,
                    matched_value=match.candidate,
                    note=(
                        "a strong name resemblance, which is still a name"
                        if match.score >= NAME_STRONG
                        else "a name resemblance to be resolved by a person"
                    ),
                )
            )
        return found

    def _ownership_hits(self, subject: Subject, *, already: set[str]) -> list[Hit]:
        """Return hits from an ownership path, when a graph was supplied."""
        if self._graph is None or not subject.imo_is_valid:
            return []
        exposure = self._graph.exposure(subject.vessel_key)
        found: list[Hit] = []
        for path in exposure.paths:
            if path.length <= 1:
                continue  # the hull itself; already covered by an identifier hit
            target = path.end.key
            if target in already:
                continue
            designation = next((row for row in self._rows if row.subject_key == target), None)
            found.append(
                Hit(
                    basis=MatchBasis.OWNERSHIP,
                    subject_key=target,
                    subject_name=path.end.name or target,
                    list_id=None if designation is None else designation.list_id,
                    programme="" if designation is None else designation.programme,
                    measure=None if designation is None else designation.measure,
                    valid_from_ms=0 if designation is None else designation.valid_from_ms,
                    assertion_id="" if designation is None else designation.assertion_id,
                    confidence=path.confidence,
                    matched_value=path.describe(),
                    note=(
                        "an ownership or management path reaches a designated party; a lead "
                        "about a company, not a finding about this hull"
                    ),
                )
            )
        return found

    def screen(
        self,
        subject: Subject,
        *,
        as_of_ms: int,
        known_at_ms: int | None = None,
        include_ownership: bool = True,
    ) -> ScreeningResult:
        """Answer one screening question.

        Returns:
            A result carrying the decision, every hit behind it, both time axes, the policy
            version and the caveats that apply.
        """
        known = as_of_ms if known_at_ms is None else known_at_ms
        rows = self.in_force(at_ms=as_of_ms, known_at_ms=known)
        caveats = [SCOPE_CAVEAT]
        if subject.imo is not None and not subject.imo_is_valid:
            caveats.append(BAD_CHECK_DIGIT_CAVEAT)
        if subject.imo is None and subject.mmsi is None:
            caveats.append(NAME_ONLY_CAVEAT)

        hits = self._identifier_hits(subject, rows)
        matched_keys = {hit.subject_key for hit in hits}
        hits.extend(self._name_hits(subject, rows, already=matched_keys))
        matched_keys |= {hit.subject_key for hit in hits}
        if include_ownership:
            hits.extend(self._ownership_hits(subject, already=matched_keys))

        ordered = tuple(
            sorted(hits, key=lambda hit: (hit.basis.rank, -hit.confidence, hit.subject_key))
        )
        return ScreeningResult(
            result_id=result_id(
                subject=subject, as_of_ms=as_of_ms, known_at_ms=known, policy=self._policy
            ),
            subject=subject,
            decision=decide(ordered, screenable=subject.screenable),
            as_of_ms=as_of_ms,
            known_at_ms=known,
            hits=ordered,
            policy=self._policy,
            lists_screened=self.lists,
            caveats=tuple(caveats),
        )

    def screen_many(
        self,
        subjects: Sequence[Subject],
        *,
        as_of_ms: int,
        known_at_ms: int | None = None,
        include_ownership: bool = True,
    ) -> BatchResult:
        """Answer a batch, accounting for every subject offered.

        Raises:
            ScreeningError: if the batch is larger than ``MAX_BATCH``. A limit is kinder than a
                timeout: a customer with fifty thousand hulls pages, and knows they are paging.
        """
        if len(subjects) > MAX_BATCH:
            raise ScreeningError(
                "this batch is larger than one request may carry",
                offered=len(subjects),
                limit=MAX_BATCH,
            )
        known = as_of_ms if known_at_ms is None else known_at_ms
        results: list[ScreeningResult] = []
        rejected: list[RejectedSubject] = []
        counts: dict[str, int] = {}
        for index, subject in enumerate(subjects):
            try:
                answer = self.screen(
                    subject,
                    as_of_ms=as_of_ms,
                    known_at_ms=known,
                    include_ownership=include_ownership,
                )
            except ScreeningError as exc:  # pragma: no cover - Subject validates on construction
                rejected.append(
                    RejectedSubject(index=index, reason=str(exc), client_ref=subject.client_ref)
                )
                continue
            results.append(answer)
            counts[answer.decision.value] = counts.get(answer.decision.value, 0) + 1
        receipt = BatchReceipt(
            offered=len(subjects),
            decided=len(results),
            rejected=len(rejected),
            by_decision=counts,
        )
        receipt.assert_conserved()
        return BatchResult(
            results=tuple(results),
            rejected=tuple(rejected),
            receipt=receipt,
            as_of_ms=as_of_ms,
            known_at_ms=known,
        )


def subject_from_row(row: Mapping[str, Any], *, index: int = 0) -> Subject:
    """Build a subject from a submitted row.

    Raises:
        ScreeningError: if nothing identifying was supplied at all. An empty row is a data error
            to report, not a hull to report as clear.
    """
    imo = row.get("imo")
    mmsi = row.get("mmsi")
    name = row.get("name")
    if imo in (None, "") and mmsi in (None, "") and not str(name or "").strip():
        raise ScreeningError(
            "a screening subject needs an IMO, an MMSI or a name", index=index, raw=dict(row)
        )
    return Subject(
        client_ref=str(row.get("client_ref") or "").strip(),
        imo=None if imo in (None, "") else int(str(imo).strip()),
        mmsi=None if mmsi in (None, "") else int(str(mmsi).strip()),
        name=None if not str(name or "").strip() else str(name).strip(),
        flag=None if not str(row.get("flag") or "").strip() else str(row["flag"]).strip(),
    )


def screener_for(
    rows: Iterable[SanctionsAssertion],
    *,
    graph: EntityGraph | None = None,
    clock: Clock | None = None,
) -> Screener:
    """Build a screener. The clock is accepted for symmetry and is not read when screening."""
    _ = SystemClock() if clock is None else clock
    return Screener(rows, graph=graph)


def decisions_of(results: Sequence[ScreeningResult]) -> dict[str, int]:
    """Return how many answers fell into each decision."""
    counts: dict[str, int] = {item.value: 0 for item in Decision}
    for result in results:
        counts[result.decision.value] += 1
    return counts
