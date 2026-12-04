"""Ownership and operator edges from Wikidata (feature M5).

Commercial ownership databases cost tens of thousands a year, so TIDELINE's ownership layer is
built from what the sanctions lists themselves name plus Wikidata, which publishes ship items with
``owned by``, ``operator`` and ``parent organization`` statements under CC0. That is the free
substitute behind the adapter seam described in ``LIMITATIONS.md`` item 2: the graph takes edges
from whichever source is configured, and a commercial feed would arrive the same way.

Wikidata is a community register, and this module is written so nobody can mistake it for a
publisher's assertion:

* every edge it produces carries ``source="wikidata"`` and a **confidence below one**
  (:data:`WIKIDATA_CONFIDENCE`), so a path that walks one is visibly weaker than a path through an
  OFAC-named owner, and :attr:`~tideline.entity.graph.Path.confidence` - the weakest link - says
  so in the row a customer sees;
* the join is the **IMO number**, never a name. Wikidata holds the IMO number as property P458,
  and an item without one is skipped rather than matched on its label;
* the query is a ``VALUES`` block of validated integers, so nothing a user typed reaches the
  query string.

The request sends a generic client name and no personal details: Wikidata asks automated clients
to identify themselves, and identifying the operator of a TIDELINE instance to a third party would
be a privacy leak for the benefit of nobody.

Only :func:`fetch_ownership` touches the network. Parsing, query building and graph insertion are
pure, so the tests run offline and a chaos scenario is never at the mercy of a public endpoint.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from tideline.common.errors import AdapterError
from tideline.common.licences import SourceFidelity, source_for
from tideline.common.net import USER_AGENT as NETWORK_USER_AGENT
from tideline.entity.graph import Edge, EdgeKind, EntityGraph, Node, NodeKind
from tideline.entity.imo_checksum import is_valid_imo

if TYPE_CHECKING:  # pragma: no cover - imported for typing only
    import httpx

    from tideline.common.config import Settings

#: What an edge inferred from a community register is worth. Below one by design: a path through
#: Wikidata is a lead strong enough to walk and not strong enough to assert.
WIKIDATA_CONFIDENCE: Final[float] = 0.6

#: Sent as the ``User-Agent``, from ``common.net``. Generic on purpose: no operator name, no
#: address, no instance id. Wikidata's user-agent policy requires a client to identify itself.
USER_AGENT: Final[str] = NETWORK_USER_AGENT

#: The most IMO numbers one request asks about. Keeps the query inside the public endpoint's
#: one-minute execution limit.
MAX_BATCH: Final[int] = 50


class Role(StrEnum):
    """What Wikidata says the company is to the ship."""

    OWNER = "OWNER"
    OPERATOR = "OPERATOR"
    MANAGER = "MANAGER"

    @property
    def edge_kind(self) -> EdgeKind:
        """The graph edge kind this role becomes."""
        return {
            Role.OWNER: EdgeKind.OWNS,
            Role.OPERATOR: EdgeKind.OPERATES,
            Role.MANAGER: EdgeKind.MANAGES,
        }[self]


#: Wikidata properties read, and the role each one means. P127 owned by, P137 operator,
#: P1037 director/manager is deliberately absent: it is about people, not operating companies.
PROPERTIES: Final[Mapping[str, Role]] = {
    "P127": Role.OWNER,
    "P137": Role.OPERATOR,
    "P749": Role.MANAGER,
}


@dataclass(frozen=True, slots=True)
class OwnershipEdge:
    """One community-sourced claim that a company stands behind a hull."""

    imo: int
    role: Role
    company_qid: str
    company_label: str
    vessel_qid: str = ""
    vessel_label: str = ""
    confidence: float = WIKIDATA_CONFIDENCE
    source: str = "wikidata"
    source_fidelity: SourceFidelity = SourceFidelity.COMMUNITY_REGISTER
    licence: str = "cc0-1.0"

    @property
    def vessel_key(self) -> str:
        """The hull this claim is about."""
        return f"imo:{self.imo}"

    @property
    def company_key(self) -> str:
        """The graph key for the company, which is its Wikidata id, not its name."""
        return f"wd:{self.company_qid}"

    def to_row(self) -> dict[str, Any]:
        """Return the storage and API row form."""
        return {
            "vessel_key": self.vessel_key,
            "imo": self.imo,
            "role": str(self.role),
            "company_key": self.company_key,
            "company_qid": self.company_qid,
            "company_label": self.company_label,
            "vessel_qid": self.vessel_qid,
            "vessel_label": self.vessel_label,
            "confidence": self.confidence,
            "source": self.source,
            "source_fidelity": str(self.source_fidelity),
            "licence": self.licence,
        }


def ownership_query(imos: Sequence[int]) -> str:
    """Return a SPARQL query asking who owns, operates or manages these hulls.

    The numbers go into a ``VALUES`` block after each one has been checked against its own IMO
    checksum, so the query is built from validated integers and never from text a user supplied.

    Raises:
        AdapterError: if no usable IMO number was given, or more than :data:`MAX_BATCH`.
    """
    valid = [number for number in dict.fromkeys(imos) if is_valid_imo(number)]
    if not valid:
        raise AdapterError("no valid IMO number to ask about", source="wikidata")
    if len(valid) > MAX_BATCH:
        raise AdapterError(
            "too many hulls for one Wikidata query",
            source="wikidata",
            asked=len(valid),
            limit=MAX_BATCH,
        )
    values = " ".join(f'"{number}"' for number in valid)
    properties = " ".join(f"wdt:{code}" for code in PROPERTIES)
    return (
        "SELECT ?vessel ?vesselLabel ?imo ?property ?company ?companyLabel WHERE {\n"
        f"  VALUES ?imo {{ {values} }}\n"
        "  ?vessel wdt:P458 ?imo .\n"
        f"  VALUES ?property {{ {properties} }}\n"
        "  ?vessel ?property ?company .\n"
        '  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }\n'
        "}\n"
        f"LIMIT {MAX_BATCH * 20}\n"
    )


def _qid(uri: str) -> str:
    """Return the entity id from a Wikidata URI, or the text itself when it is already an id."""
    return uri.rsplit("/", 1)[-1].strip()


def _role_for(property_uri: str) -> Role | None:
    """Return the role a property URI means, or None for one this module does not read."""
    return PROPERTIES.get(_qid(property_uri).removeprefix("direct/"))


def parse_sparql_json(
    payload: Mapping[str, Any],
    *,
    confidence: float = WIKIDATA_CONFIDENCE,
) -> tuple[OwnershipEdge, ...]:
    """Read the SPARQL JSON results format into ownership edges.

    A binding that names no company, no readable role or an IMO number that fails its checksum is
    skipped: Wikidata is edited by anyone, so a malformed statement has to degrade into nothing
    rather than into an edge nobody can explain.

    Raises:
        AdapterError: if the payload is not SPARQL JSON at all.
    """
    results = payload.get("results")
    if not isinstance(results, Mapping):
        raise AdapterError("not a SPARQL JSON response", source="wikidata")
    bindings = results.get("bindings")
    if not isinstance(bindings, Sequence) or isinstance(bindings, (str, bytes)):
        raise AdapterError("SPARQL response has no bindings", source="wikidata")

    registration = source_for("wikidata")
    out: list[OwnershipEdge] = []
    for binding in bindings:
        if not isinstance(binding, Mapping):
            continue

        def text(name: str, row: Mapping[str, Any] = binding) -> str:
            cell = row.get(name)
            if isinstance(cell, Mapping):
                return str(cell.get("value", "")).strip()
            return ""

        try:
            imo = int(text("imo"))
        except ValueError:
            continue
        if not is_valid_imo(imo):
            continue
        role = _role_for(text("property"))
        company_qid = _qid(text("company"))
        if role is None or not company_qid:
            continue
        out.append(
            OwnershipEdge(
                imo=imo,
                role=role,
                company_qid=company_qid,
                company_label=text("companyLabel") or company_qid,
                vessel_qid=_qid(text("vessel")),
                vessel_label=text("vesselLabel"),
                confidence=confidence,
                source=registration.source,
                source_fidelity=registration.fidelity,
                licence=registration.licence_id,
            )
        )
    return tuple(out)


def add_ownership(graph: EntityGraph, edges: Iterable[OwnershipEdge]) -> int:
    """Add community-sourced ownership edges to a graph.

    The hull node is created if the graph has not met it, so a portfolio keyed on IMO numbers can
    be screened before any sanctions list mentions the vessel at all. Returns the number of edges
    added.
    """
    added = 0
    for edge in edges:
        graph.add_node(
            Node(
                key=edge.vessel_key,
                kind=NodeKind.VESSEL,
                name=edge.vessel_label,
                imo=edge.imo,
            )
        )
        company = graph.add_node(
            Node(
                key=edge.company_key,
                kind=NodeKind.COMPANY,
                name=edge.company_label,
                attributes={"wikidata_qid": edge.company_qid},
            )
        )
        if graph.add_edge(
            Edge(
                source_key=company.key,
                target_key=edge.vessel_key,
                kind=edge.role.edge_kind,
                confidence=edge.confidence,
                source=edge.source,
                detail=f"Wikidata {edge.company_qid} {edge.role} (community register)",
            )
        ):
            added += 1
    return added


def fetch_ownership(
    imos: Sequence[int],
    *,
    client: httpx.Client | None = None,
    settings: Settings | None = None,
    timeout_seconds: float = 60.0,
) -> tuple[OwnershipEdge, ...]:
    """Ask Wikidata who owns, operates or manages these hulls.

    The only function here that opens a connection. It sends a generic ``User-Agent`` and no
    personal details, and it asks for SPARQL JSON explicitly rather than relying on content
    negotiation.

    Raises:
        AdapterError: if the endpoint does not answer with SPARQL JSON.
    """
    import httpx as _httpx

    query = ownership_query(imos)
    url = "https://query.wikidata.org/sparql" if settings is None else settings.wikidata_sparql
    owns_client = client is None
    http = (
        _httpx.Client(timeout=timeout_seconds, follow_redirects=True) if client is None else client
    )
    try:
        response = http.get(
            url,
            params={"query": query, "format": "json"},
            headers={"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"},
        )
        response.raise_for_status()
        payload = response.json()
    except (_httpx.HTTPError, ValueError) as exc:
        raise AdapterError(
            "could not fetch ownership from Wikidata",
            source="wikidata",
            url=url,
            detail=str(exc),
        ) from exc
    finally:
        if owns_client:
            http.close()
    if not isinstance(payload, Mapping):
        raise AdapterError("Wikidata response was not an object", source="wikidata", url=url)
    return parse_sparql_json(payload)
