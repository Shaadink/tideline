"""Module 9: the ownership and identity graph (feature M5).

The product claim being tested: when TIDELINE says a hull is exposed to sanctions, it can show
the path, name every hop, say who asserted each one, and give the same answer tomorrow. Each of
those is a separate way to be wrong, so each has its own test here.

The one that matters most is the last class: a resemblance between two names is a lead for an
investigator, and this graph must never let one become a link in an exposure path on its own.
"""

from __future__ import annotations

import pytest

from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.entity.graph import (
    DEFAULT_WALKABLE,
    Edge,
    EdgeKind,
    EntityGraph,
    Node,
    NodeKind,
    add_assertions,
    add_identity_history,
    add_name_similarity,
    build_graph,
)
from tideline.entity.identity_scd import IdentityObservation, build_history
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
    assertion_id,
)

pytestmark = pytest.mark.unit

DAY_MS = 86_400_000
#: 2026-03-02T00:00:00Z.
MARCH_2 = 1_772_409_600_000
SNAPSHOT = "a" * 64

HULL = 9164263
OTHER_HULL = 9074729

VESSEL = f"imo:{HULL}"
OPERATOR = "name:EMBER MARITIME"
PARENT = "name:PARENT HOLDINGS"


def designation(
    *,
    subject: str = "ofac:90001",
    name: str = "NORDIC EMBER",
    subject_type: SubjectType = SubjectType.VESSEL,
    imo: int | None = HULL,
    mmsi: int | None = None,
    programme: str = "SYNTHETIC-EO00001",
    valid_to_ms: int = SENTINEL_END_MS,
    linked: tuple[str, ...] = (),
    aliases: tuple[str, ...] = (),
) -> SanctionsAssertion:
    """One designation, with only what a test is about spelled out."""
    return SanctionsAssertion(
        assertion_id=assertion_id(
            list_id=str(ListId.OFAC_SDN),
            subject_key=subject,
            programme=programme,
            valid_from_ms=MARCH_2,
            snapshot_hash=SNAPSHOT,
        ),
        list_id=ListId.OFAC_SDN,
        snapshot_hash=SNAPSHOT,
        subject_key=subject,
        subject_type=subject_type,
        subject_name=name,
        subject_aliases=aliases,
        imo=imo,
        mmsi=mmsi,
        linked_entities=linked,
        programme=programme,
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=MARCH_2,
        valid_to_ms=valid_to_ms,
        system_from_ms=MARCH_2,
        source=str(ListId.OFAC_SDN),
        source_fidelity=SourceFidelity.SYNTHETIC,
        licence="us-public-domain",
    )


def chain() -> EntityGraph:
    """A hull owned by an operator owned by a designated parent, plus an unrelated hull."""
    graph = EntityGraph()
    graph.add_node(Node(key=VESSEL, kind=NodeKind.VESSEL, name="NORDIC EMBER", imo=HULL))
    graph.add_node(Node(key=OPERATOR, kind=NodeKind.COMPANY, name="EMBER MARITIME"))
    graph.add_node(Node(key=PARENT, kind=NodeKind.COMPANY, name="PARENT HOLDINGS", designated=True))
    graph.add_node(
        Node(key=f"imo:{OTHER_HULL}", kind=NodeKind.VESSEL, name="CLEAN HULL", imo=OTHER_HULL)
    )
    graph.add_edge(
        Edge(source_key=OPERATOR, target_key=VESSEL, kind=EdgeKind.OPERATES, source="ofac_sdn")
    )
    graph.add_edge(
        Edge(
            source_key=PARENT,
            target_key=OPERATOR,
            kind=EdgeKind.OWNS,
            confidence=0.8,
            source="wikidata",
        )
    )
    return graph


class TestNodes:
    """Adding the same entity twice."""

    def test_a_second_record_fills_in_what_the_first_did_not_know(self) -> None:
        graph = EntityGraph()
        graph.add_node(Node(key=VESSEL, kind=NodeKind.VESSEL, name="NORDIC EMBER"))
        merged = graph.add_node(Node(key=VESSEL, kind=NodeKind.VESSEL, imo=HULL, flag="RU"))
        assert merged.name == "NORDIC EMBER"
        assert merged.imo == HULL
        assert merged.flag == "RU"
        assert len(graph) == 1

    def test_a_designation_is_never_undone_by_a_later_record(self) -> None:
        # An ownership record that happens not to mention the designation must not clear it.
        graph = EntityGraph()
        graph.add_node(Node(key=PARENT, kind=NodeKind.COMPANY, designated=True))
        merged = graph.add_node(Node(key=PARENT, kind=NodeKind.COMPANY, name="PARENT HOLDINGS"))
        assert merged.designated

    def test_a_known_kind_is_not_overwritten_by_the_default_one(self) -> None:
        graph = EntityGraph()
        graph.add_node(Node(key=VESSEL, kind=NodeKind.VESSEL))
        assert graph.add_node(Node(key=VESSEL, kind=NodeKind.COMPANY)).kind is NodeKind.VESSEL

    def test_nodes_come_out_in_key_order(self) -> None:
        graph = chain()
        assert [node.key for node in graph.nodes()] == sorted(node.key for node in graph.nodes())

    def test_a_node_row_carries_what_the_workbench_draws(self) -> None:
        row = chain().nodes()[0].to_row()
        assert set(row) == {"key", "kind", "name", "imo", "mmsi", "flag", "designated"}


class TestEdges:
    """Adding relationships."""

    def test_an_edge_to_an_unknown_node_is_refused(self) -> None:
        # An edge to nothing would produce a path with an unexplainable hop.
        graph = chain()
        assert (
            graph.add_edge(Edge(source_key=VESSEL, target_key="name:GHOST", kind=EdgeKind.OWNS))
            is None
        )

    def test_an_edge_from_a_node_to_itself_is_refused(self) -> None:
        graph = chain()
        self_edge = Edge(source_key=VESSEL, target_key=VESSEL, kind=EdgeKind.OWNS)
        assert graph.add_edge(self_edge) is None

    def test_the_same_relationship_twice_keeps_the_more_confident_claim(self) -> None:
        graph = chain()
        before = graph.edge_count
        graph.add_edge(
            Edge(
                source_key=PARENT,
                target_key=OPERATOR,
                kind=EdgeKind.OWNS,
                confidence=0.95,
                source="ofac_sdn",
            )
        )
        assert graph.edge_count == before
        kept = next(edge for edge in graph.edges() if edge.kind is EdgeKind.OWNS)
        assert kept.confidence == 0.95
        assert kept.source == "ofac_sdn"

    def test_a_weaker_duplicate_does_not_dilute_the_one_held(self) -> None:
        graph = chain()
        graph.add_edge(
            Edge(
                source_key=PARENT,
                target_key=OPERATOR,
                kind=EdgeKind.OWNS,
                confidence=0.2,
                source="guess",
            )
        )
        kept = next(edge for edge in graph.edges() if edge.kind is EdgeKind.OWNS)
        assert kept.confidence == 0.8

    def test_a_relationship_is_walked_from_both_ends(self) -> None:
        graph = chain()
        downwards = {node.key for _, node in graph.neighbours(OPERATOR)}
        upwards = {node.key for _, node in graph.neighbours(VESSEL)}
        assert VESSEL in downwards
        assert OPERATOR in upwards

    def test_neighbours_come_out_in_a_stable_order(self) -> None:
        graph = chain()
        assert [node.key for _, node in graph.neighbours(OPERATOR)] == [VESSEL, PARENT]

    def test_a_name_resemblance_is_not_a_neighbour_by_default(self) -> None:
        graph = chain()
        graph.add_edge(
            Edge(
                source_key=VESSEL,
                target_key=f"imo:{OTHER_HULL}",
                kind=EdgeKind.SIMILAR_NAME,
                confidence=0.93,
                source="fuzzy",
            )
        )
        assert EdgeKind.SIMILAR_NAME not in DEFAULT_WALKABLE
        assert [node.key for _, node in graph.neighbours(VESSEL)] == [OPERATOR]
        asked_for = graph.neighbours(VESSEL, kinds=frozenset({EdgeKind.SIMILAR_NAME}))
        assert [node.key for _, node in asked_for] == [f"imo:{OTHER_HULL}"]

    def test_only_an_inferred_edge_is_unasserted(self) -> None:
        inferred = [kind for kind in EdgeKind if not kind.is_asserted]
        assert inferred == [EdgeKind.SIMILAR_NAME]


class TestPaths:
    """Finding the route from a hull to a designation."""

    def test_a_hull_two_levels_below_a_designated_parent_is_found(self) -> None:
        path = chain().paths_to_designated(VESSEL)[0]
        assert path.keys() == (VESSEL, OPERATOR, PARENT)
        assert path.length == 2
        assert path.end.key == PARENT

    def test_a_path_is_worth_its_weakest_hop(self) -> None:
        # One hop asserted by OFAC and one inferred from Wikidata is a 0.8 claim, not a 1.0 one.
        path = chain().paths_to_designated(VESSEL)[0]
        assert path.confidence == 0.8
        assert path.is_asserted

    def test_a_path_can_be_read_by_a_human(self) -> None:
        path = chain().paths_to_designated(VESSEL)[0]
        line = path.describe()
        assert "NORDIC EMBER" in line
        assert "PARENT HOLDINGS" in line
        assert "OWNS" in line
        row = path.to_row()
        assert row["length"] == 2
        assert len(row["hops"]) == 2
        assert row["keys"] == [VESSEL, OPERATOR, PARENT]

    def test_a_degree_limit_is_honoured(self) -> None:
        # Beyond three degrees almost everything connects to almost everything.
        assert chain().paths_to_designated(VESSEL, max_degrees=1) == ()
        assert chain().paths_to_designated(VESSEL, max_degrees=2) != ()

    def test_a_hull_that_is_itself_designated_needs_no_hops(self) -> None:
        graph = chain()
        graph.add_node(Node(key=VESSEL, kind=NodeKind.VESSEL, designated=True))
        path = graph.paths_to_designated(VESSEL)[0]
        assert path.length == 0
        assert path.end.key == VESSEL
        assert path.confidence == 1.0

    def test_an_unconnected_hull_has_no_path(self) -> None:
        assert chain().paths_to_designated(f"imo:{OTHER_HULL}") == ()

    def test_a_hull_the_graph_has_never_heard_of_has_no_path(self) -> None:
        assert chain().paths_to_designated("imo:1000019") == ()

    def test_a_name_resemblance_is_never_walked_unless_it_is_asked_for(self) -> None:
        graph = chain()
        graph.add_node(Node(key="name:LOOKALIKE", kind=NodeKind.COMPANY, designated=True))
        graph.add_edge(
            Edge(
                source_key=VESSEL,
                target_key="name:LOOKALIKE",
                kind=EdgeKind.SIMILAR_NAME,
                confidence=0.93,
                source="fuzzy",
            )
        )
        by_default = graph.paths_to_designated(VESSEL)
        assert [path.end.key for path in by_default] == [PARENT]
        widened = graph.paths_to_designated(
            VESSEL, kinds=DEFAULT_WALKABLE | {EdgeKind.SIMILAR_NAME}
        )
        ends = [path.end.key for path in widened]
        assert "name:LOOKALIKE" in ends
        lead = next(path for path in widened if path.end.key == "name:LOOKALIKE")
        assert not lead.is_asserted

    def test_the_answer_does_not_depend_on_the_order_the_graph_was_built_in(self) -> None:
        forwards = chain()
        backwards = EntityGraph()
        for node in reversed(forwards.nodes()):
            backwards.add_node(node)
        for edge in reversed(forwards.edges()):
            backwards.add_edge(edge)
        assert backwards.to_rows() == forwards.to_rows()
        assert [path.to_row() for path in backwards.paths_to_designated(VESSEL)] == [
            path.to_row() for path in forwards.paths_to_designated(VESSEL)
        ]

    def test_the_number_of_paths_returned_is_capped(self) -> None:
        graph = chain()
        for index in range(6):
            key = f"name:DESIGNATED {index}"
            graph.add_node(Node(key=key, kind=NodeKind.COMPANY, designated=True))
            graph.add_edge(Edge(source_key=key, target_key=VESSEL, kind=EdgeKind.OWNS))
        assert len(graph.paths_to_designated(VESSEL)) == 5
        assert len(graph.paths_to_designated(VESSEL, limit=2)) == 2

    def test_shorter_paths_come_first(self) -> None:
        graph = chain()
        graph.add_node(Node(key="name:DIRECT OWNER", kind=NodeKind.COMPANY, designated=True))
        graph.add_edge(Edge(source_key="name:DIRECT OWNER", target_key=VESSEL, kind=EdgeKind.OWNS))
        lengths = [path.length for path in graph.paths_to_designated(VESSEL)]
        assert lengths == sorted(lengths)


class TestExposure:
    """The answer a screening customer is given."""

    def test_an_exposed_hull_says_how_far_away_the_designation_is(self) -> None:
        exposure = chain().exposure(VESSEL)
        assert exposure.is_exposed
        assert not exposure.is_directly_designated
        row = exposure.to_row()
        assert row["degrees"] == 2
        assert row["confidence"] == 0.8
        assert row["exposed"] is True

    def test_a_clean_hull_says_so_without_paths(self) -> None:
        exposure = chain().exposure(f"imo:{OTHER_HULL}")
        assert not exposure.is_exposed
        assert exposure.shortest is None
        row = exposure.to_row()
        assert row["degrees"] is None
        assert row["paths"] == []

    def test_a_designated_hull_is_reported_as_designated_not_merely_connected(self) -> None:
        graph = chain()
        graph.add_node(Node(key=VESSEL, kind=NodeKind.VESSEL, designated=True))
        assert graph.exposure(VESSEL).is_directly_designated


class TestFromSanctions:
    """Building the graph out of the ledger's own assertions."""

    def test_a_designated_vessel_becomes_a_subject_a_designation_and_a_hull(self) -> None:
        graph = build_graph(assertions=[designation()])
        assert graph.node("ofac:90001") is not None
        assert graph.node(VESSEL) is not None
        designations = [node for node in graph.nodes() if node.kind is NodeKind.DESIGNATION]
        assert len(designations) == 1
        assert designations[0].name.startswith(str(ListId.OFAC_SDN))

    def test_a_portfolio_keyed_on_the_imo_meets_the_designation_without_matching_names(
        self,
    ) -> None:
        graph = build_graph(assertions=[designation()])
        exposure = graph.exposure(VESSEL)
        assert exposure.is_exposed
        assert exposure.shortest is not None
        assert exposure.shortest.hops[0].edge.kind is EdgeKind.SAME_HULL

    def test_an_owner_named_by_the_list_entry_is_an_asserted_edge(self) -> None:
        graph = build_graph(assertions=[designation(linked=("Ember Maritime Services Ltd",))])
        owner = graph.node("name:EMBER MARITIME SERVICES LTD")
        assert owner is not None
        edge = next(edge for edge in graph.edges() if edge.kind is EdgeKind.OWNS)
        assert edge.source_key == owner.key
        assert edge.confidence == 1.0
        assert edge.source == str(ListId.OFAC_SDN)

    def test_a_delisted_designation_leaves_a_node_that_is_not_designated(self) -> None:
        # The history stays in the graph; what goes away is the exposure.
        lapsed = designation(valid_to_ms=MARCH_2 + 30 * DAY_MS)
        graph = build_graph(assertions=[lapsed])
        subject = graph.node("ofac:90001")
        assert subject is not None
        assert not subject.designated
        assert graph.exposure(VESSEL).is_exposed is False

    def test_a_subject_with_no_joinable_identifier_adds_no_hull(self) -> None:
        graph = build_graph(
            assertions=[
                designation(
                    subject="ofac:90009",
                    subject_type=SubjectType.ENTITY,
                    name="EMBER MARITIME SERVICES LTD",
                    imo=None,
                )
            ]
        )
        assert [node.kind for node in graph.nodes()].count(NodeKind.VESSEL) == 0

    def test_the_edge_count_reported_is_the_edges_actually_added(self) -> None:
        graph = EntityGraph()
        added = add_assertions(graph, [designation(linked=("Ember Maritime Services Ltd",))])
        assert added == graph.edge_count


class TestFromIdentityHistory:
    """A hull's former names, so an old name still leads to the hull."""

    def _history(self) -> object:
        reports = [
            IdentityObservation(
                event_ts_ms=MARCH_2,
                imo=HULL,
                mmsi=273_123_456,
                vessel_name="NORDIC EMBER",
                flag="RU",
                event_id="e001",
            ),
            IdentityObservation(
                event_ts_ms=MARCH_2 + DAY_MS,
                imo=HULL,
                mmsi=351_000_111,
                vessel_name="SOUTHERN GLOW",
                flag="PA",
                event_id="e002",
            ),
        ]
        return build_history(reports)

    def test_the_hull_carries_its_current_identity_and_its_change_count(self) -> None:
        graph = build_graph(histories=[self._history()])  # type: ignore[list-item]
        hull = graph.node(VESSEL)
        assert hull is not None
        assert hull.name == "SOUTHERN GLOW"
        assert hull.flag == "PA"
        assert hull.attributes["identity_changes"] == 1

    def test_a_former_name_leads_to_the_hull(self) -> None:
        graph = build_graph(histories=[self._history()])  # type: ignore[list-item]
        edge = next(edge for edge in graph.edges() if edge.kind is EdgeKind.ALIAS_OF)
        assert edge.source_key == "name:NORDIC EMBER"
        assert edge.target_key == VESSEL
        assert edge.source == "identity_history"

    def test_searching_a_former_name_reaches_the_designation(self) -> None:
        # The point of the whole module: the hull was renamed after it was designated.
        graph = build_graph(
            assertions=[designation(name="SOUTHERN GLOW")],
            histories=[self._history()],  # type: ignore[list-item]
        )
        exposure = graph.exposure("name:NORDIC EMBER")
        assert exposure.is_exposed
        assert exposure.shortest is not None
        assert exposure.shortest.keys()[:2] == ("name:NORDIC EMBER", VESSEL)

    def test_a_hull_never_seen_adds_nothing(self) -> None:
        graph = EntityGraph()
        assert add_identity_history(graph, build_history([])) == 0
        assert len(graph) == 0


class TestNameSimilarity:
    """Leads, kept separate from evidence."""

    def _two_companies(self) -> EntityGraph:
        graph = EntityGraph()
        graph.add_node(
            Node(key="name:NORDIC EMBER", kind=NodeKind.COMPANY, name="NORDIC EMBER TRADING")
        )
        graph.add_node(
            Node(
                key="name:NORDIC AMBER",
                kind=NodeKind.COMPANY,
                name="NORDIC AMBER TRADING",
                designated=True,
            )
        )
        graph.add_node(
            Node(key="name:SOUTHERN GLOW", kind=NodeKind.COMPANY, name="SOUTHERN GLOW LLC")
        )
        return graph

    def test_resembling_names_are_linked_with_their_score(self) -> None:
        graph = self._two_companies()
        assert add_name_similarity(graph) == 1
        edge = next(edge for edge in graph.edges() if edge.kind is EdgeKind.SIMILAR_NAME)
        assert 0.92 <= edge.confidence < 1.0
        assert edge.source == "fuzzy"
        assert "NORDIC EMBER" in edge.detail

    def test_unrelated_names_are_not_linked(self) -> None:
        graph = self._two_companies()
        add_name_similarity(graph)
        linked = {
            frozenset({edge.source_key, edge.target_key})
            for edge in graph.edges()
            if edge.kind is EdgeKind.SIMILAR_NAME
        }
        assert frozenset({"name:NORDIC EMBER", "name:SOUTHERN GLOW"}) not in linked

    def test_the_threshold_decides_how_thin_a_lead_may_be(self) -> None:
        graph = self._two_companies()
        assert add_name_similarity(graph, threshold=1.0) == 0

    def test_a_resemblance_alone_never_makes_a_hull_exposed(self) -> None:
        # The designated lookalike is one SIMILAR_NAME edge away, and that is not exposure.
        graph = self._two_companies()
        add_name_similarity(graph)
        assert not graph.exposure("name:NORDIC EMBER").is_exposed
        widened = graph.exposure(
            "name:NORDIC EMBER", kinds=DEFAULT_WALKABLE | {EdgeKind.SIMILAR_NAME}
        )
        assert widened.is_exposed
        assert widened.shortest is not None
        assert not widened.shortest.is_asserted

    def test_similarity_is_off_unless_the_caller_asks_for_it(self) -> None:
        graph = build_graph(
            assertions=[
                designation(),
                designation(subject="ofac:90002", name="NORDIC AMBER", imo=OTHER_HULL),
            ]
        )
        assert all(edge.kind is not EdgeKind.SIMILAR_NAME for edge in graph.edges())
        with_leads = build_graph(
            assertions=[
                designation(),
                designation(subject="ofac:90002", name="NORDIC AMBER", imo=OTHER_HULL),
            ],
            link_similar_names=True,
        )
        assert any(edge.kind is EdgeKind.SIMILAR_NAME for edge in with_leads.edges())
