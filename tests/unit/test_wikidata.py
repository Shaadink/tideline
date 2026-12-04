"""Module 9: ownership edges from Wikidata (feature M5).

This is the free substitute for a commercial ownership database, so the tests are written around
the two things that make a free community source safe to use:

* an edge from here is **weaker than one a publisher asserted**, visibly and numerically, and the
  path a customer is shown says so;
* a malformed or edited-by-anyone statement degrades into **nothing**, never into an edge that
  cannot be explained.

There is also a privacy claim under test: the request identifies the client generically and sends
nothing about whoever is running TIDELINE.
"""

from __future__ import annotations

import httpx
import pytest

from tideline.common.errors import AdapterError
from tideline.common.licences import SourceFidelity
from tideline.entity.graph import EdgeKind, EntityGraph, Node, NodeKind
from tideline.entity.imo_checksum import imo_check_digit
from tideline.reference.wikidata import (
    MAX_BATCH,
    USER_AGENT,
    WIKIDATA_CONFIDENCE,
    OwnershipEdge,
    Role,
    add_ownership,
    fetch_ownership,
    ownership_query,
    parse_sparql_json,
)

pytestmark = pytest.mark.unit

HULL = 9164263
OTHER_HULL = 9074729


def binding(
    *,
    imo: int = HULL,
    prop: str = "http://www.wikidata.org/prop/direct/P127",
    company: str = "http://www.wikidata.org/entity/Q4567",
    company_label: str = "EMBER MARITIME SERVICES",
    vessel: str = "http://www.wikidata.org/entity/Q1234",
    vessel_label: str = "NORDIC EMBER",
) -> dict[str, dict[str, str]]:
    """One SPARQL result row in the shape the endpoint returns."""
    return {
        "vessel": {"type": "uri", "value": vessel},
        "vesselLabel": {"type": "literal", "value": vessel_label},
        "imo": {"type": "literal", "value": str(imo)},
        "property": {"type": "uri", "value": prop},
        "company": {"type": "uri", "value": company},
        "companyLabel": {"type": "literal", "value": company_label},
    }


def payload(*rows: dict[str, dict[str, str]]) -> dict[str, object]:
    """A SPARQL JSON response holding *rows*."""
    return {"head": {"vars": []}, "results": {"bindings": list(rows)}}


class TestQuery:
    """Building the query."""

    def test_the_hulls_asked_about_are_in_the_query(self) -> None:
        query = ownership_query([HULL, OTHER_HULL])
        assert f'"{HULL}"' in query
        assert f'"{OTHER_HULL}"' in query
        assert "wdt:P458" in query

    def test_every_property_read_is_asked_for(self) -> None:
        query = ownership_query([HULL])
        for code in ("P127", "P137", "P749"):
            assert f"wdt:{code}" in query

    def test_a_number_that_fails_its_checksum_is_never_asked_about(self) -> None:
        # Nothing a user typed reaches the query string: it is built from validated integers.
        query = ownership_query([HULL, 9164264])
        assert '"9164264"' not in query

    def test_asking_about_nothing_usable_is_refused(self) -> None:
        with pytest.raises(AdapterError):
            ownership_query([])
        with pytest.raises(AdapterError):
            ownership_query([9164264])

    def test_a_batch_too_large_is_refused_rather_than_timing_out(self) -> None:
        # The public endpoint has a one-minute execution limit; a refusal beats a timeout.
        many = [
            prefix * 10 + (imo_check_digit(str(prefix)) or 0)
            for prefix in range(900_000, 900_000 + MAX_BATCH + 1)
        ]
        with pytest.raises(AdapterError):
            ownership_query(many)

    def test_the_same_hull_twice_is_asked_about_once(self) -> None:
        assert ownership_query([HULL, HULL]).count(f'"{HULL}"') == 1


class TestParsing:
    """Reading the response."""

    def test_an_ownership_statement_becomes_an_edge(self) -> None:
        edge = parse_sparql_json(payload(binding()))[0]
        assert edge.imo == HULL
        assert edge.role is Role.OWNER
        assert edge.company_qid == "Q4567"
        assert edge.company_key == "wd:Q4567"
        assert edge.vessel_key == f"imo:{HULL}"

    def test_each_property_read_becomes_its_own_relationship(self) -> None:
        rows = payload(
            binding(prop="http://www.wikidata.org/prop/direct/P127"),
            binding(prop="http://www.wikidata.org/prop/direct/P137", company_label="OPERATOR CO"),
            binding(prop="http://www.wikidata.org/prop/direct/P749", company_label="PARENT CO"),
        )
        assert [edge.role for edge in parse_sparql_json(rows)] == [
            Role.OWNER,
            Role.OPERATOR,
            Role.MANAGER,
        ]

    def test_a_community_edge_is_worth_less_than_one(self) -> None:
        # The whole point: a Wikidata path must be visibly weaker than an OFAC-asserted one.
        edge = parse_sparql_json(payload(binding()))[0]
        assert edge.confidence == WIKIDATA_CONFIDENCE
        assert 0.0 < edge.confidence < 1.0
        assert edge.source_fidelity is SourceFidelity.COMMUNITY_REGISTER
        assert edge.licence == "cc0-1.0"

    def test_a_property_this_module_does_not_read_is_skipped(self) -> None:
        rows = payload(binding(prop="http://www.wikidata.org/prop/direct/P1037"))
        assert parse_sparql_json(rows) == ()

    def test_an_imo_that_fails_its_checksum_is_skipped(self) -> None:
        assert parse_sparql_json(payload(binding(imo=9164264))) == ()

    def test_a_row_with_no_imo_number_is_skipped(self) -> None:
        row = binding()
        del row["imo"]
        assert parse_sparql_json(payload(row)) == ()

    def test_a_row_with_no_company_is_skipped(self) -> None:
        row = binding()
        row["company"] = {"type": "literal", "value": ""}
        assert parse_sparql_json(payload(row)) == ()

    def test_a_company_with_no_label_keeps_its_id_as_a_name(self) -> None:
        row = binding(company_label="")
        assert parse_sparql_json(payload(row))[0].company_label == "Q4567"

    def test_a_response_that_is_not_sparql_json_is_refused(self) -> None:
        with pytest.raises(AdapterError):
            parse_sparql_json({"error": "nope"})
        with pytest.raises(AdapterError):
            parse_sparql_json({"results": {}})

    def test_an_edge_row_carries_its_provenance(self) -> None:
        row = parse_sparql_json(payload(binding()))[0].to_row()
        assert row["source"] == "wikidata"
        assert row["source_fidelity"] == "COMMUNITY_REGISTER"
        assert row["role"] == "OWNER"


class TestGraph:
    """Putting the edges in the graph."""

    def test_the_hull_and_the_company_are_both_added(self) -> None:
        graph = EntityGraph()
        assert add_ownership(graph, parse_sparql_json(payload(binding()))) == 1
        hull = graph.node(f"imo:{HULL}")
        company = graph.node("wd:Q4567")
        assert hull is not None
        assert hull.kind is NodeKind.VESSEL
        assert company is not None
        assert company.attributes["wikidata_qid"] == "Q4567"

    def test_the_edge_is_the_relationship_wikidata_stated(self) -> None:
        graph = EntityGraph()
        add_ownership(
            graph,
            parse_sparql_json(payload(binding(prop="http://www.wikidata.org/prop/direct/P137"))),
        )
        edge = graph.edges()[0]
        assert edge.kind is EdgeKind.OPERATES
        assert edge.source == "wikidata"
        assert edge.confidence == WIKIDATA_CONFIDENCE
        assert "community register" in edge.detail

    def test_a_designated_owner_found_on_wikidata_exposes_the_hull_weakly(self) -> None:
        graph = EntityGraph()
        add_ownership(graph, parse_sparql_json(payload(binding())))
        graph.add_node(Node(key="wd:Q4567", kind=NodeKind.COMPANY, designated=True))
        exposure = graph.exposure(f"imo:{HULL}")
        assert exposure.is_exposed
        assert exposure.shortest is not None
        # Asserted, because an ownership edge is a statement; weak, because of who stated it.
        assert exposure.shortest.confidence == WIKIDATA_CONFIDENCE
        assert exposure.to_row()["confidence"] == WIKIDATA_CONFIDENCE

    def test_an_edge_a_sanctions_list_asserted_outranks_the_community_one(self) -> None:
        graph = EntityGraph()
        add_ownership(graph, parse_sparql_json(payload(binding())))
        from tideline.entity.graph import Edge

        graph.add_edge(
            Edge(
                source_key="wd:Q4567",
                target_key=f"imo:{HULL}",
                kind=EdgeKind.OWNS,
                confidence=1.0,
                source="ofac_sdn",
            )
        )
        assert graph.edge_count == 1
        assert graph.edges()[0].source == "ofac_sdn"

    def test_loading_the_same_claims_twice_changes_nothing(self) -> None:
        graph = EntityGraph()
        edges = parse_sparql_json(payload(binding()))
        add_ownership(graph, edges)
        before = graph.to_rows()
        add_ownership(graph, edges)
        assert graph.to_rows() == before


class TestFetching:
    """The one function that opens a connection, exercised without one."""

    def test_the_query_is_sent_and_the_answer_parsed(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(dict(request.url.params))
            seen["user-agent"] = request.headers["user-agent"]
            seen["accept"] = request.headers["accept"]
            return httpx.Response(200, json=payload(binding()))

        client = httpx.Client(transport=httpx.MockTransport(handler))
        edges = fetch_ownership([HULL], client=client)
        assert [edge.company_qid for edge in edges] == ["Q4567"]
        assert seen["format"] == "json"
        assert "sparql-results+json" in seen["accept"]
        assert f'"{HULL}"' in seen["query"]

    def test_the_request_says_nothing_about_who_is_running_it(self) -> None:
        # Identifying the operator of an instance to a third party would be a privacy leak.
        captured: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update({key.lower(): value for key, value in request.headers.items()})
            return httpx.Response(200, json=payload())

        client = httpx.Client(transport=httpx.MockTransport(handler))
        fetch_ownership([HULL], client=client)
        assert captured["user-agent"] == USER_AGENT
        assert "@" not in captured["user-agent"]
        assert "cookie" not in captured
        assert "authorization" not in captured

    def test_an_endpoint_that_fails_raises_rather_than_returning_no_owners(self) -> None:
        # Silently returning nothing would read as "this hull has no owner", which is never true.
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="too many requests")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(AdapterError):
            fetch_ownership([HULL], client=client)

    def test_a_response_that_is_not_json_raises(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>maintenance</html>")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(AdapterError):
            fetch_ownership([HULL], client=client)

    def test_an_empty_result_is_an_empty_tuple_not_an_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload())

        client = httpx.Client(transport=httpx.MockTransport(handler))
        assert fetch_ownership([HULL], client=client) == ()

    def test_an_edge_can_be_built_by_hand_for_a_replay(self) -> None:
        edge = OwnershipEdge(imo=HULL, role=Role.OWNER, company_qid="Q1", company_label="OWNER CO")
        assert edge.confidence == WIKIDATA_CONFIDENCE
        assert edge.role.edge_kind is EdgeKind.OWNS
