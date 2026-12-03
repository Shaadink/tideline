"""Property tests for the bitemporal ledger (feature M4).

The unit tests pin histories someone wrote down. The claims here are about *every* sequence of
publications: whatever order a publisher amends, delists and re-lists in, the ledger must stay
answerable.

The invariants under test, one per class:

* whatever the publications, the ledger is continuous on both axes and holds exactly one current
  belief per identity;
* an answer once given never changes: asking "what did we know at S" again after more
  publications returns what it returned before;
* re-publishing an unchanged list writes nothing, however many times it is replayed;
* the plan and the ingest always agree, and every assertion offered reaches exactly one outcome.
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.ledger.bitemporal import BitemporalLedger
from tideline.ledger.continuity import check_continuity
from tideline.ledger.queries import LedgerQueries
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
    assertion_id,
)

pytestmark = pytest.mark.property

DAY_MS = 86_400_000
#: 2026-03-02T00:00:00Z.
DAY_ONE = 1_772_409_600_000
LIST = ListId.OFAC_SDN

PATIENT = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

subjects = st.sampled_from(["ofac:90001", "ofac:90002", "ofac:90003"])
names = st.sampled_from(["NORDIC EMBER", "EMBER STAR", "SOUTHERN GLOW"])
programmes = st.sampled_from(["SYN-A", "SYN-B"])


def an_assertion(
    *,
    subject: str,
    name: str,
    programme: str,
    valid_from_ms: int,
    snapshot_hash: str,
) -> SanctionsAssertion:
    """One assertion, built the way an adapter would build it."""
    return SanctionsAssertion(
        assertion_id=assertion_id(
            list_id=str(LIST),
            subject_key=subject,
            programme=programme,
            valid_from_ms=valid_from_ms,
            snapshot_hash=snapshot_hash,
        ),
        list_id=LIST,
        snapshot_hash=snapshot_hash,
        subject_key=subject,
        subject_type=SubjectType.VESSEL,
        subject_name=name,
        imo=9_164_000 + (hash(subject) % 900),
        programme=programme,
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=valid_from_ms,
        valid_to_ms=SENTINEL_END_MS,
        system_from_ms=valid_from_ms,
        source=str(LIST),
        source_fidelity=SourceFidelity.SYNTHETIC,
        licence="us-public-domain",
    )


@st.composite
def publications(draw: st.DrawFn) -> list[list[SanctionsAssertion]]:
    """A run of daily publications: subjects coming, going and being renamed."""
    days = draw(st.integers(min_value=1, max_value=5))
    out: list[list[SanctionsAssertion]] = []
    for day in range(days):
        digest = f"{day:064d}"
        chosen = draw(
            st.lists(
                st.tuples(subjects, names, programmes),
                min_size=0,
                max_size=4,
                unique_by=lambda item: (item[0], item[2]),
            )
        )
        out.append(
            [
                an_assertion(
                    subject=subject,
                    name=name,
                    programme=programme,
                    valid_from_ms=DAY_ONE,
                    snapshot_hash=digest,
                )
                for subject, name, programme in chosen
            ]
        )
    return out


def apply(publications_: list[list[SanctionsAssertion]]) -> BitemporalLedger:
    """Ingest a run of publications, one per day."""
    ledger = BitemporalLedger()
    for day, assertions in enumerate(publications_):
        ledger.ingest(
            assertions,
            system_ts_ms=DAY_ONE + day * DAY_MS,
            list_id=LIST,
            snapshot_hash=f"{day:064d}",
        )
    return ledger


def _said(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """What an answer asserted, without the bookkeeping that records how long we held it."""
    return [{key: value for key, value in row.items() if key != "system_to_ms"} for row in rows]


class TestStructure:
    """Whatever the publications, the ledger stays well formed."""

    @given(runs=publications())
    @PATIENT
    def test_the_ledger_is_always_continuous(self, runs: list[list[SanctionsAssertion]]) -> None:
        check_continuity(apply(runs).rows()).assert_continuous()

    @given(runs=publications())
    @PATIENT
    def test_exactly_one_current_belief_per_identity(
        self, runs: list[list[SanctionsAssertion]]
    ) -> None:
        ledger = apply(runs)
        identities = [row.identity for row in ledger.current()]
        assert len(identities) == len(set(identities))

    @given(runs=publications())
    @PATIENT
    def test_nothing_is_ever_removed(self, runs: list[list[SanctionsAssertion]]) -> None:
        # Append-only is the property every bitemporal answer rests on: rows may be closed, never
        # deleted or edited.
        ledger = BitemporalLedger()
        history: list[int] = []
        for day, assertions in enumerate(runs):
            ledger.ingest(assertions, system_ts_ms=DAY_ONE + day * DAY_MS, list_id=LIST)
            history.append(len(ledger))
        assert history == sorted(history)

    @given(runs=publications())
    @PATIENT
    def test_every_closed_belief_was_replaced_at_the_moment_it_closed(
        self, runs: list[list[SanctionsAssertion]]
    ) -> None:
        ledger = apply(runs)
        for row in ledger.rows():
            if row.is_current_belief:
                continue
            successors = [
                other
                for other in ledger.rows()
                if other.identity == row.identity and other.system_from_ms == row.system_to_ms
            ]
            assert successors, f"{row.identity} was closed with nothing to replace it"


class TestAnswersDoNotMove:
    """An answer once given is still the answer."""

    @given(runs=publications())
    @PATIENT
    def test_an_as_of_answer_never_changes(self, runs: list[list[SanctionsAssertion]]) -> None:
        assume(len(runs) >= 2)
        ledger = BitemporalLedger()
        ledger.ingest(runs[0], system_ts_ms=DAY_ONE, list_id=LIST)
        with LedgerQueries() as view:
            view.load(ledger)
            first = view.as_of(system_ts_ms=DAY_ONE, valid_ts_ms=DAY_ONE)
            for day, assertions in enumerate(runs[1:], start=1):
                ledger.ingest(assertions, system_ts_ms=DAY_ONE + day * DAY_MS, list_id=LIST)
            view.load(ledger)
            # Everything that followed is later knowledge. The question is about day one, and
            # what day one's answer *said* was fixed on day one.
            #
            # Compared on substance, not on the whole row: `system_to_ms` records when a belief
            # stopped being current, so it moves from the sentinel to a real time the moment a
            # later publication replaces it. That field is the ledger saying "this is how long we
            # thought that", which is bookkeeping about the answer rather than part of it.
            assert _said(view.as_of(system_ts_ms=DAY_ONE, valid_ts_ms=DAY_ONE)) == _said(first)

    @given(runs=publications())
    @PATIENT
    def test_the_current_answer_is_what_the_last_publication_said(
        self, runs: list[list[SanctionsAssertion]]
    ) -> None:
        ledger = apply(runs)
        last_day_ms = DAY_ONE + (len(runs) - 1) * DAY_MS
        in_force = {row.identity for row in ledger.in_force(at_ms=SENTINEL_END_MS - 1)}
        published = {row.identity for row in runs[-1]}
        assert in_force == published, "the ledger disagrees with the publication it last read"
        assert all(row.system_from_ms <= last_day_ms for row in ledger.current())


class TestIdempotence:
    """Re-reading the same publication writes nothing."""

    @given(
        assertions=st.lists(
            st.tuples(subjects, names, programmes),
            min_size=1,
            max_size=4,
            unique_by=lambda item: (item[0], item[2]),
        ),
        repeats=st.integers(min_value=2, max_value=5),
    )
    @PATIENT
    def test_replaying_one_publication_changes_nothing_after_the_first(
        self, assertions: list[tuple[str, str, str]], repeats: int
    ) -> None:
        rows = [
            an_assertion(
                subject=subject,
                name=name,
                programme=programme,
                valid_from_ms=DAY_ONE,
                snapshot_hash="0" * 64,
            )
            for subject, name, programme in assertions
        ]
        ledger = BitemporalLedger()
        first = ledger.ingest(rows, system_ts_ms=DAY_ONE, list_id=LIST)
        assert len(first.inserted) == len(rows)
        size = len(ledger)
        for repeat in range(1, repeats):
            receipt = ledger.ingest(rows, system_ts_ms=DAY_ONE + repeat * DAY_MS, list_id=LIST)
            assert receipt.changed == 0
            assert len(receipt.unchanged) == len(rows)
        assert len(ledger) == size


class TestConservation:
    """Every assertion offered reaches exactly one outcome, and the plan predicts it."""

    @given(runs=publications())
    @PATIENT
    def test_the_plan_and_the_ingest_agree(self, runs: list[list[SanctionsAssertion]]) -> None:
        ledger = BitemporalLedger()
        for day, assertions in enumerate(runs):
            plan = ledger.plan(assertions, list_id=LIST)
            receipt = ledger.ingest(assertions, system_ts_ms=DAY_ONE + day * DAY_MS, list_id=LIST)
            counts = plan.counts()
            assert counts["NEW"] == len(receipt.inserted)
            assert counts["UNCHANGED"] == len(receipt.unchanged)
            assert counts["AMENDED"] == len(receipt.restated)
            assert counts["DELISTED"] == len(receipt.delisted)
            assert receipt.unaccounted == 0

    @given(runs=publications())
    @PATIENT
    def test_every_row_is_reachable_through_the_queries(
        self, runs: list[list[SanctionsAssertion]]
    ) -> None:
        ledger = apply(runs)
        with LedgerQueries() as view:
            view.load(ledger)
            seen: set[tuple[str, int]] = set()
            for day in range(len(runs) + 1):
                window_start = DAY_ONE + day * DAY_MS
                for row in view.changes_between(
                    system_from_ms=window_start, system_to_ms=window_start + DAY_MS
                ):
                    seen.add((str(row["assertion_id"]), int(row["system_from_ms"])))
            expected = {(row.assertion_id, row.system_from_ms) for row in ledger.rows()}
            assert seen == expected
