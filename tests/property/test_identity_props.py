"""Property tests for identity, name matching and the entity graph (feature M5).

The unit tests pin down histories and graphs someone wrote by hand. The claims here are about
*every* input, and each class states one:

* a reported IMO number always reaches exactly one grade, and only a number whose checksum holds
  is ever allowed to join two records;
* name scoring is symmetric, bounded and stable under re-normalisation, so a screening score does
  not depend on which side of the comparison a name was on;
* an identity history conserves its observations and tiles event time without gaps or overlaps,
  whatever order the observations arrive in;
* every path the graph returns is simple, within the degree limit, ends at a designated node and
  is worth exactly its weakest hop.

The conservation property is the same discipline as the detection receipt: every observation is
either in a span or counted as rejected, and nothing is quietly dropped.
"""

from __future__ import annotations

import random

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from tideline.common.timeutil import SENTINEL_END_MS
from tideline.entity.fuzzy import (
    Candidate,
    normalise_name,
    score_names,
    screen_name,
    transliterate,
)
from tideline.entity.graph import (
    DEFAULT_WALKABLE,
    Edge,
    EdgeKind,
    EntityGraph,
    Node,
    NodeKind,
)
from tideline.entity.identity_scd import (
    IdentityObservation,
    build_histories,
    build_history,
)
from tideline.entity.imo_checksum import (
    ImoGrade,
    grade_imo,
    imo_check_digit,
    is_valid_imo,
    normalise_imo,
)

pytestmark = pytest.mark.property

DAY_MS = 86_400_000
#: 2026-01-01T00:00:00Z.
BASE_MS = 1_767_225_600_000

PATIENT = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

NAMES = st.sampled_from(
    ["NORDIC EMBER", "SOUTHERN GLOW", "PACIFIC DAWN", "НОРДИК", "M/V Nordic Ember", None]
)
FLAGS = st.sampled_from(["RU", "PA", "LR", None])
MMSIS = st.sampled_from([273_123_456, 351_000_111, 636_000_444, None])

#: One generated static report: day offset, name, flag, MMSI.
Report = tuple[int, str | None, str | None, int | None]

#: Enough to show a history, few enough to stay fast.
REPORTS = st.lists(
    st.tuples(st.integers(min_value=0, max_value=60), NAMES, FLAGS, MMSIS),
    min_size=1,
    max_size=12,
)


def observations(reports: list[Report], imo: int = 9164263) -> list[IdentityObservation]:
    """Turn generated tuples into observations of one hull, with distinct event ids."""
    return [
        IdentityObservation(
            event_ts_ms=BASE_MS + day * DAY_MS,
            imo=imo,
            mmsi=mmsi,
            vessel_name=name,
            flag=flag,
            event_id=f"e{index:03d}",
        )
        for index, (day, name, flag, mmsi) in enumerate(reports)
    ]


class TestImoGrading:
    """Every number reported reaches exactly one grade."""

    @given(prefix=st.integers(min_value=100_000, max_value=999_999))
    @PATIENT
    def test_the_computed_check_digit_always_validates(self, prefix: int) -> None:
        digit = imo_check_digit(str(prefix))
        assert digit is not None
        assert is_valid_imo(prefix * 10 + digit)

    @given(prefix=st.integers(min_value=100_000, max_value=999_999), wrong=st.integers(0, 9))
    @PATIENT
    def test_only_the_right_digit_validates(self, prefix: int, wrong: int) -> None:
        digit = imo_check_digit(str(prefix))
        assert digit is not None
        assume(wrong != digit)
        assert not is_valid_imo(prefix * 10 + wrong)

    @given(
        reported=st.one_of(
            st.none(),
            st.integers(min_value=-10, max_value=99_999_999),
            st.text(max_size=12),
        )
    )
    @PATIENT
    def test_every_report_is_graded_and_only_valid_joins(self, reported: object) -> None:
        grade = grade_imo(reported)  # type: ignore[arg-type]
        assert isinstance(grade, ImoGrade)
        assert grade.is_joinable is (grade is ImoGrade.VALID)
        if grade.is_joinable:
            assert normalise_imo(reported) is not None  # type: ignore[arg-type]

    @given(number=st.integers(min_value=1_000_000, max_value=9_999_999))
    @PATIENT
    def test_normalising_never_changes_the_number_reported(self, number: int) -> None:
        # A grade is a judgement about a number; it must not silently correct one.
        assert normalise_imo(f"IMO {number}") == number
        assert normalise_imo(number) == number


class TestNameScoring:
    """Scores are bounded, symmetric and stable."""

    @given(first=NAMES, second=NAMES)
    @PATIENT
    def test_a_score_is_a_probability_and_does_not_depend_on_the_order(
        self, first: str | None, second: str | None
    ) -> None:
        assume(first is not None and second is not None)
        forwards = score_names(first, second).score
        backwards = score_names(second, first).score
        assert 0.0 <= forwards <= 1.0
        assert forwards == pytest.approx(backwards)

    @given(name=NAMES)
    @PATIENT
    def test_a_name_always_matches_itself_exactly(self, name: str | None) -> None:
        assume(name is not None)
        match = score_names(name, name)
        assert match.score == 1.0
        assert match.is_exact

    @given(name=NAMES)
    @PATIENT
    def test_transliteration_and_normalisation_settle_in_one_pass(self, name: str | None) -> None:
        # The comparison form has to be a fixed point, or the same name scored twice through two
        # code paths would give two answers.
        assume(name is not None)
        once = transliterate(name)
        assert transliterate(once) == once
        normalised = normalise_name(name)
        assert normalise_name(normalised) == normalised

    @given(name=NAMES, threshold=st.floats(min_value=0.0, max_value=1.0), limit=st.integers(1, 4))
    @PATIENT
    def test_screening_results_are_ranked_capped_and_above_the_threshold(
        self, name: str | None, threshold: float, limit: int
    ) -> None:
        assume(name is not None)
        candidates = tuple(
            Candidate(name=other, subject_key=f"ofac:{index:05d}")
            for index, other in enumerate(
                ["NORDIC EMBER", "NORDIC AMBER", "SOUTHERN GLOW", "EMBER TRADING LTD"]
            )
        )
        matches = screen_name(name, candidates, threshold=threshold, limit=limit)
        assert len(matches) <= limit
        assert all(match.score >= threshold for match in matches)
        ranking = [(-match.score, match.subject_key) for match in matches]
        assert ranking == sorted(ranking)

    @given(name=NAMES, threshold=st.floats(min_value=0.5, max_value=1.0))
    @PATIENT
    def test_screening_does_not_depend_on_the_order_of_the_list(
        self, name: str | None, threshold: float
    ) -> None:
        assume(name is not None)
        candidates = [
            Candidate(name="NORDIC EMBER", subject_key="ofac:00001"),
            Candidate(name="NORDIC AMBER", subject_key="ofac:00002"),
            Candidate(name="SOUTHERN GLOW", subject_key="ofac:00003"),
        ]
        forwards = screen_name(name, candidates, threshold=threshold)
        backwards = screen_name(name, list(reversed(candidates)), threshold=threshold)
        assert [match.to_row() for match in forwards] == [match.to_row() for match in backwards]


class TestIdentityConservation:
    """Every observation is accounted for, and the spans tile event time."""

    @given(reports=REPORTS)
    @PATIENT
    def test_no_observation_is_lost(self, reports: list[Report]) -> None:
        seen = observations(reports)
        history = build_history(seen)
        counted = sum(span.observations for span in history.spans) + history.rejected
        assert counted == len(seen)

    @given(reports=REPORTS)
    @PATIENT
    def test_the_spans_tile_event_time_without_gap_or_overlap(self, reports: list[Report]) -> None:
        history = build_history(observations(reports))
        assert history.spans
        for earlier, later in zip(history.spans, history.spans[1:], strict=False):
            assert earlier.valid_to_ms == later.valid_from_ms
            assert earlier.valid_from_ms <= earlier.valid_to_ms
        assert history.spans[-1].valid_to_ms == SENTINEL_END_MS
        assert history.spans[-1].is_open
        assert sum(1 for span in history.spans if span.is_open) == 1

    @given(reports=REPORTS, probe=st.integers(min_value=0, max_value=60))
    @PATIENT
    def test_exactly_one_span_is_in_force_at_any_moment_after_the_first(
        self, reports: list[Report], probe: int
    ) -> None:
        history = build_history(observations(reports))
        first = history.spans[0].valid_from_ms
        moment = BASE_MS + probe * DAY_MS
        assume(moment >= first)
        covering = [span for span in history.spans if span.covers(moment)]
        assert len(covering) == 1
        assert history.at(moment) is covering[0]

    @given(reports=REPORTS, seed=st.integers(min_value=0, max_value=10_000))
    @PATIENT
    def test_the_history_does_not_depend_on_arrival_order(
        self, reports: list[Report], seed: int
    ) -> None:
        seen = observations(reports)
        shuffled = list(seen)
        random.Random(seed).shuffle(shuffled)
        assert build_history(shuffled).to_rows() == build_history(seen).to_rows()

    @given(reports=REPORTS)
    @PATIENT
    def test_a_change_is_only_ever_a_value_replacing_another_value(
        self, reports: list[Report]
    ) -> None:
        # The rule the whole dimension turns on: a field that went missing is not a rename.
        history = build_history(observations(reports))
        for change in history.changes():
            assert change.changed
            before = change.before.as_mapping()
            after = change.after.as_mapping()
            for key in change.changed:
                assert before[key] is not None
                assert after[key] is not None
                assert before[key] != after[key]

    @given(reports=REPORTS)
    @PATIENT
    def test_a_mixed_batch_splits_into_histories_that_lose_nothing(
        self, reports: list[Report]
    ) -> None:
        seen = observations(reports, imo=9164263) + observations(reports, imo=9074729)
        histories = build_histories(seen)
        counted = sum(
            sum(span.observations for span in history.spans) + history.rejected
            for history in histories.values()
        )
        assert counted == len(seen)
        assert all(history.rejected == 0 for history in histories.values())


class TestGraphPaths:
    """Whatever the graph, a path is simple, short, asserted and worth its weakest hop."""

    @staticmethod
    def _graph(
        edges: list[tuple[int, int, int]],
        designated: list[int],
        size: int,
    ) -> EntityGraph:
        graph = EntityGraph()
        kinds = sorted(DEFAULT_WALKABLE, key=str)
        for index in range(size):
            graph.add_node(
                Node(
                    key=f"n{index:02d}",
                    kind=NodeKind.COMPANY,
                    name=f"NODE {index}",
                    designated=index in designated,
                )
            )
        for source, target, kind in edges:
            graph.add_edge(
                Edge(
                    source_key=f"n{source % size:02d}",
                    target_key=f"n{target % size:02d}",
                    kind=kinds[kind % len(kinds)],
                    confidence=round(0.5 + 0.1 * ((source + target) % 5), 4),
                    source="synthetic",
                )
            )
        return graph

    @given(
        edges=st.lists(
            st.tuples(st.integers(0, 7), st.integers(0, 7), st.integers(0, 5)), max_size=14
        ),
        designated=st.lists(st.integers(0, 7), max_size=3),
        degrees=st.integers(min_value=1, max_value=4),
    )
    @PATIENT
    def test_every_path_is_simple_short_and_ends_where_it_should(
        self, edges: list[tuple[int, int, int]], designated: list[int], degrees: int
    ) -> None:
        graph = self._graph(edges, designated, size=8)
        for path in graph.paths_to_designated("n00", max_degrees=degrees, limit=10):
            keys = path.keys()
            assert len(set(keys)) == len(keys)
            assert path.length <= degrees
            assert path.end.designated
            assert path.start.key == "n00"
            if path.hops:
                assert path.confidence == min(hop.edge.confidence for hop in path.hops)
                assert path.is_asserted

    @given(
        edges=st.lists(
            st.tuples(st.integers(0, 7), st.integers(0, 7), st.integers(0, 5)), max_size=14
        ),
        designated=st.lists(st.integers(0, 7), max_size=3),
    )
    @PATIENT
    def test_exposure_agrees_with_the_paths_it_reports(
        self, edges: list[tuple[int, int, int]], designated: list[int]
    ) -> None:
        graph = self._graph(edges, designated, size=8)
        exposure = graph.exposure("n00")
        assert exposure.is_exposed is bool(exposure.paths)
        row = exposure.to_row()
        if exposure.shortest is None:
            assert row["degrees"] is None
        else:
            assert row["degrees"] == min(path.length for path in exposure.paths)

    @given(
        edges=st.lists(
            st.tuples(st.integers(0, 7), st.integers(0, 7), st.integers(0, 5)), max_size=14
        ),
        designated=st.lists(st.integers(0, 7), max_size=3),
    )
    @PATIENT
    def test_a_name_resemblance_never_appears_in_a_default_path(
        self, edges: list[tuple[int, int, int]], designated: list[int]
    ) -> None:
        graph = self._graph(edges, designated, size=8)
        for index in range(7):
            graph.add_edge(
                Edge(
                    source_key=f"n{index:02d}",
                    target_key=f"n{index + 1:02d}",
                    kind=EdgeKind.SIMILAR_NAME,
                    confidence=0.95,
                    source="fuzzy",
                )
            )
        for path in graph.paths_to_designated("n00", limit=10):
            assert all(hop.edge.kind is not EdgeKind.SIMILAR_NAME for hop in path.hops)
