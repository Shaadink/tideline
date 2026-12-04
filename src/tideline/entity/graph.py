"""The entity graph: who owns, operates and is the same as whom (feature M5).

A designation rarely names the hull a bank is being asked about. It names the company that owns
the company that operates it, or a person who controls that company, or a vessel the hull used to
be. The question "is this vessel exposed to sanctions" is therefore a path question, and this
module answers it as one: a small, explicit, deterministic graph, and a shortest path from a hull
to a designated node with every hop on it named.

What makes it defensible rather than merely clever:

* **Every edge carries its source and its confidence.** An ownership edge asserted by OFAC's own
  entry is not the same claim as one inferred from a shared name on Wikidata, and the path a
  customer is shown says which it walked.
* **Nothing is inferred from a name alone.** Name similarity produces an edge only through
  :mod:`tideline.entity.fuzzy`, as a ``SIMILAR_NAME`` edge with its score, and those edges are
  excluded from exposure paths unless the caller asks for them. A false positive that looks like
  a fact is the failure mode this product cannot afford.
* **Paths are shortest, then alphabetical.** Two paths of equal length must not depend on
  insertion order, or the same question would get different evidence on different days.

The graph is small by construction - a tenant's portfolio and its neighbourhood, not the world -
so it is held in memory as adjacency maps and rebuilt from its sources. There is no graph
database, and `LIMITATIONS.md` says so.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from tideline.entity.fuzzy import Candidate, screen_name
from tideline.entity.identity_scd import IdentityHistory
from tideline.reference.sanctions.models import SanctionsAssertion, SubjectType


class NodeKind(StrEnum):
    """What a node is."""

    VESSEL = "VESSEL"
    PERSON = "PERSON"
    COMPANY = "COMPANY"
    #: A designation itself, so a path can end at the thing that makes it matter.
    DESIGNATION = "DESIGNATION"

    @classmethod
    def from_subject_type(cls, subject_type: SubjectType) -> NodeKind:
        """Map a sanctions subject type onto a node kind."""
        match subject_type:
            case SubjectType.VESSEL:
                return cls.VESSEL
            case SubjectType.PERSON:
                return cls.PERSON
            case _:
                return cls.COMPANY


class EdgeKind(StrEnum):
    """What one node is to another."""

    OWNS = "OWNS"
    OPERATES = "OPERATES"
    MANAGES = "MANAGES"
    #: The subject is designated by this list entry.
    DESIGNATED_BY = "DESIGNATED_BY"
    #: Two records are the same hull: same IMO, different reported identity.
    SAME_HULL = "SAME_HULL"
    #: A published alias of the same subject.
    ALIAS_OF = "ALIAS_OF"
    #: Names resemble each other. Never evidence on its own.
    SIMILAR_NAME = "SIMILAR_NAME"

    @property
    def is_asserted(self) -> bool:
        """True for edges a publisher stated, as opposed to ones TIDELINE inferred."""
        return self is not EdgeKind.SIMILAR_NAME


@dataclass(frozen=True, slots=True)
class Node:
    """One entity in the graph."""

    key: str
    kind: NodeKind
    name: str = ""
    imo: int | None = None
    mmsi: int | None = None
    flag: str | None = None
    #: True when this node is itself designated.
    designated: bool = False
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        """Return the row form the workbench draws from."""
        return {
            "key": self.key,
            "kind": str(self.kind),
            "name": self.name,
            "imo": self.imo,
            "mmsi": self.mmsi,
            "flag": self.flag,
            "designated": self.designated,
        }


@dataclass(frozen=True, slots=True)
class Edge:
    """One relationship, with where it came from and how much it is worth."""

    source_key: str
    target_key: str
    kind: EdgeKind
    #: 0.0 to 1.0. An edge a publisher asserted is 1.0; an inferred one carries its score.
    confidence: float = 1.0
    #: The registered source that asserted it, for example ``ofac_sdn``.
    source: str = ""
    detail: str = ""

    @property
    def identity(self) -> tuple[str, str, str]:
        """The edge's identity: both ends and the kind."""
        return (self.source_key, self.target_key, str(self.kind))

    def reversed(self) -> Edge:
        """The same relationship, walked the other way."""
        return Edge(
            source_key=self.target_key,
            target_key=self.source_key,
            kind=self.kind,
            confidence=self.confidence,
            source=self.source,
            detail=self.detail,
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "source_key": self.source_key,
            "target_key": self.target_key,
            "kind": str(self.kind),
            "confidence": round(self.confidence, 4),
            "source": self.source,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class Hop:
    """One step of a path: the edge walked and the node reached."""

    edge: Edge
    node: Node

    def describe(self) -> str:
        """One line a human can read."""
        label = self.node.name or self.node.key
        return f"-[{self.edge.kind} {self.edge.confidence:.2f}]-> {label}"


@dataclass(frozen=True, slots=True)
class Path:
    """A route from a starting node to a designated one."""

    start: Node
    hops: tuple[Hop, ...] = ()

    @property
    def length(self) -> int:
        """How many edges were walked."""
        return len(self.hops)

    @property
    def end(self) -> Node:
        """Where the path arrives."""
        return self.hops[-1].node if self.hops else self.start

    @property
    def confidence(self) -> float:
        """The weakest link, which is what a path is worth."""
        if not self.hops:
            return 1.0
        return min(hop.edge.confidence for hop in self.hops)

    @property
    def is_asserted(self) -> bool:
        """True when every hop was asserted by a publisher rather than inferred."""
        return all(hop.edge.kind.is_asserted for hop in self.hops)

    def keys(self) -> tuple[str, ...]:
        """Every node key on the path, in order."""
        return (self.start.key, *(hop.node.key for hop in self.hops))

    def describe(self) -> str:
        """The whole path on one line."""
        return (
            (self.start.name or self.start.key)
            + " "
            + " ".join(hop.describe() for hop in self.hops)
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in the API and in evidence packs."""
        return {
            "start": self.start.to_row(),
            "end": self.end.to_row(),
            "length": self.length,
            "confidence": round(self.confidence, 4),
            "asserted": self.is_asserted,
            "hops": [{"edge": hop.edge.to_row(), "node": hop.node.to_row()} for hop in self.hops],
            "keys": list(self.keys()),
        }


@dataclass(frozen=True, slots=True)
class Exposure:
    """What a hull's sanctions exposure is, and how it was established."""

    vessel_key: str
    paths: tuple[Path, ...] = ()

    @property
    def is_exposed(self) -> bool:
        """True when any path reaches a designated node."""
        return bool(self.paths)

    @property
    def is_directly_designated(self) -> bool:
        """True when the hull itself is designated, not merely connected to one that is."""
        return any(path.length <= 1 for path in self.paths)

    @property
    def shortest(self) -> Path | None:
        """The shortest path, or None when there is none."""
        return self.paths[0] if self.paths else None

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        shortest = self.shortest
        return {
            "vessel_key": self.vessel_key,
            "exposed": self.is_exposed,
            "directly_designated": self.is_directly_designated,
            "degrees": None if shortest is None else shortest.length,
            "confidence": None if shortest is None else round(shortest.confidence, 4),
            "paths": [path.to_row() for path in self.paths],
        }


#: Edge kinds walked when looking for exposure, unless the caller says otherwise. Name similarity
#: is deliberately absent: it is a lead, not a link.
DEFAULT_WALKABLE: Final[frozenset[EdgeKind]] = frozenset(
    {
        EdgeKind.OWNS,
        EdgeKind.OPERATES,
        EdgeKind.MANAGES,
        EdgeKind.DESIGNATED_BY,
        EdgeKind.SAME_HULL,
        EdgeKind.ALIAS_OF,
    }
)


class EntityGraph:
    """Nodes, edges, and the paths between them.

    Undirected for traversal, directed for reading: an ownership edge is stored once, from owner
    to owned, and walked in both directions, because "this hull is owned by a designated company"
    and "this company owns a hull" are the same fact asked from two ends.
    """

    __slots__ = ("_edges", "_neighbours", "_nodes")

    def __init__(self) -> None:
        """Create an empty graph."""
        self._nodes: dict[str, Node] = {}
        self._edges: dict[tuple[str, str, str], Edge] = {}
        self._neighbours: dict[str, list[Edge]] = {}

    def __len__(self) -> int:
        """How many nodes the graph holds."""
        return len(self._nodes)

    @property
    def edge_count(self) -> int:
        """How many distinct edges the graph holds."""
        return len(self._edges)

    def add_node(self, node: Node) -> Node:
        """Add or update a node, keeping whatever either copy knew.

        Merging rather than replacing matters because the same company arrives from a sanctions
        list with a subject key and from an ownership record with a name, and losing either would
        make the path unreadable.
        """
        existing = self._nodes.get(node.key)
        if existing is None:
            self._nodes[node.key] = node
            self._neighbours.setdefault(node.key, [])
            return node
        merged = Node(
            key=node.key,
            kind=existing.kind if node.kind is NodeKind.COMPANY else node.kind,
            name=node.name or existing.name,
            imo=node.imo if node.imo is not None else existing.imo,
            mmsi=node.mmsi if node.mmsi is not None else existing.mmsi,
            flag=node.flag or existing.flag,
            designated=existing.designated or node.designated,
            attributes={**dict(existing.attributes), **dict(node.attributes)},
        )
        self._nodes[node.key] = merged
        return merged

    def add_edge(self, edge: Edge) -> Edge | None:
        """Add an edge, keeping the more confident of two that say the same thing.

        Returns None when both ends are not already nodes: an edge to nothing would make a path
        that cannot be explained.
        """
        if edge.source_key not in self._nodes or edge.target_key not in self._nodes:
            return None
        if edge.source_key == edge.target_key:
            return None
        existing = self._edges.get(edge.identity)
        if existing is not None and existing.confidence >= edge.confidence:
            return existing
        if existing is not None:
            self._neighbours[existing.source_key].remove(existing)
            self._neighbours[existing.target_key].remove(existing.reversed())
        self._edges[edge.identity] = edge
        self._neighbours[edge.source_key].append(edge)
        self._neighbours[edge.target_key].append(edge.reversed())
        return edge

    def node(self, key: str) -> Node | None:
        """Return one node by key."""
        return self._nodes.get(key)

    def nodes(self) -> tuple[Node, ...]:
        """Every node, in key order."""
        return tuple(self._nodes[key] for key in sorted(self._nodes))

    def edges(self) -> tuple[Edge, ...]:
        """Every edge, in a deterministic order."""
        return tuple(self._edges[key] for key in sorted(self._edges))

    def neighbours(
        self, key: str, *, kinds: frozenset[EdgeKind] | None = None
    ) -> tuple[tuple[Edge, Node], ...]:
        """Return the edges leaving a node and the nodes they reach, in a stable order."""
        walkable = DEFAULT_WALKABLE if kinds is None else kinds
        out: list[tuple[Edge, Node]] = []
        for edge in self._neighbours.get(key, []):
            if edge.kind not in walkable:
                continue
            target = self._nodes.get(edge.target_key)
            if target is not None:
                out.append((edge, target))
        return tuple(sorted(out, key=lambda item: (item[1].key, str(item[0].kind))))

    def designated_keys(self) -> tuple[str, ...]:
        """Every designated node, in key order."""
        return tuple(node.key for node in self.nodes() if node.designated)

    # --- traversal ----------------------------------------------------------------------------

    def paths_to_designated(
        self,
        start_key: str,
        *,
        max_degrees: int = 3,
        kinds: frozenset[EdgeKind] | None = None,
        limit: int = 5,
    ) -> tuple[Path, ...]:
        """Return shortest paths from a node to designated nodes.

        Breadth first, so the first path found to each designated node is a shortest one. Ties
        are broken on node key, never on insertion order, so the same question yields the same
        evidence every time.

        Args:
            start_key: where to start.
            max_degrees: how many hops to walk. Three is the default because beyond that almost
                everything connects to almost everything and the answer stops meaning anything.
            kinds: which edge kinds to walk. Defaults to the asserted ones only.
            limit: the most paths to return.
        """
        start = self._nodes.get(start_key)
        if start is None:
            return ()

        found: list[Path] = []
        if start.designated:
            found.append(Path(start=start))

        seen: set[str] = {start_key}
        queue: deque[Path] = deque([Path(start=start)])
        while queue:
            path = queue.popleft()
            if path.length >= max_degrees:
                continue
            for edge, node in self.neighbours(path.end.key, kinds=kinds):
                if node.key in seen:
                    continue
                seen.add(node.key)
                extended = Path(start=start, hops=(*path.hops, Hop(edge=edge, node=node)))
                # Only a node that is *currently* designated ends a path. A designation node
                # whose valid time has closed is history worth keeping in the graph and worth
                # nothing as exposure: treating every DESIGNATION node as an endpoint would
                # report a delisted vessel as sanctioned for ever (D-072).
                if node.designated:
                    found.append(extended)
                queue.append(extended)

        ordered = sorted(found, key=lambda item: (item.length, -item.confidence, item.keys()))
        return tuple(ordered[:limit])

    def exposure(
        self,
        vessel_key: str,
        *,
        max_degrees: int = 3,
        kinds: frozenset[EdgeKind] | None = None,
    ) -> Exposure:
        """Return a hull's sanctions exposure, with the paths that establish it."""
        return Exposure(
            vessel_key=vessel_key,
            paths=self.paths_to_designated(vessel_key, max_degrees=max_degrees, kinds=kinds),
        )

    def to_rows(self) -> dict[str, list[dict[str, Any]]]:
        """Return the whole graph in row form, for storage or for the UI."""
        return {
            "nodes": [node.to_row() for node in self.nodes()],
            "edges": [edge.to_row() for edge in self.edges()],
        }


# --- building the graph -----------------------------------------------------------------------


def add_assertions(graph: EntityGraph, assertions: Iterable[SanctionsAssertion]) -> int:
    """Add designated subjects, their designations and the entities they name.

    Returns the number of edges added. Ownership edges come from the list's own
    ``linked_entities``: those are claims the publisher made, so they are asserted at full
    confidence and carry the list id as their source.
    """
    added = 0
    for assertion in assertions:
        subject = graph.add_node(
            Node(
                key=assertion.subject_key,
                kind=NodeKind.from_subject_type(assertion.subject_type),
                name=assertion.subject_name,
                imo=assertion.imo,
                mmsi=assertion.mmsi,
                flag=assertion.flag,
                designated=assertion.is_in_force,
                attributes={"programme": assertion.programme, "list_id": str(assertion.list_id)},
            )
        )
        designation = graph.add_node(
            Node(
                key=f"designation:{assertion.assertion_id}",
                kind=NodeKind.DESIGNATION,
                name=f"{assertion.list_id} {assertion.programme}",
                designated=assertion.is_in_force,
                attributes={
                    "measure": str(assertion.measure),
                    "valid_from_ms": assertion.valid_from_ms,
                    "valid_to_ms": assertion.valid_to_ms,
                },
            )
        )
        if graph.add_edge(
            Edge(
                source_key=subject.key,
                target_key=designation.key,
                kind=EdgeKind.DESIGNATED_BY,
                source=str(assertion.list_id),
                detail=assertion.programme,
            )
        ):
            added += 1

        # The hull itself, when the list gave a joinable identifier, so a portfolio keyed on IMO
        # meets the designation without anyone matching on a name.
        for vessel_key in assertion.vessel_keys():
            hull = graph.add_node(
                Node(
                    key=vessel_key,
                    kind=NodeKind.VESSEL,
                    name=assertion.subject_name,
                    imo=assertion.imo,
                    mmsi=assertion.mmsi,
                    flag=assertion.flag,
                )
            )
            if hull.key != subject.key and graph.add_edge(
                Edge(
                    source_key=hull.key,
                    target_key=subject.key,
                    kind=EdgeKind.SAME_HULL,
                    source=str(assertion.list_id),
                    detail="identifier published by the list",
                )
            ):
                added += 1

        for linked in assertion.linked_entities:
            owner = graph.add_node(
                Node(key=f"name:{linked.upper()}", kind=NodeKind.COMPANY, name=linked)
            )
            if graph.add_edge(
                Edge(
                    source_key=owner.key,
                    target_key=subject.key,
                    kind=EdgeKind.OWNS,
                    source=str(assertion.list_id),
                    detail="owner named by the list entry",
                )
            ):
                added += 1
    return added


def add_identity_history(graph: EntityGraph, history: IdentityHistory) -> int:
    """Add a hull and the identities it has used, so a former name still leads to it."""
    current = history.current
    if current is None:
        return 0
    hull = graph.add_node(
        Node(
            key=history.vessel_key,
            kind=NodeKind.VESSEL,
            name=current.facts.vessel_name or "",
            mmsi=current.facts.mmsi,
            flag=current.facts.flag,
            attributes={"identity_changes": history.change_count},
        )
    )
    added = 0
    for name in history.names():
        if name == hull.name:
            continue
        former = graph.add_node(Node(key=f"name:{name}", kind=NodeKind.VESSEL, name=name))
        if graph.add_edge(
            Edge(
                source_key=former.key,
                target_key=hull.key,
                kind=EdgeKind.ALIAS_OF,
                source="identity_history",
                detail="name previously reported by this hull",
            )
        ):
            added += 1
    return added


def add_name_similarity(
    graph: EntityGraph,
    *,
    threshold: float = 0.92,
    kinds: Sequence[NodeKind] = (NodeKind.COMPANY, NodeKind.VESSEL),
) -> int:
    """Add ``SIMILAR_NAME`` edges between nodes whose names resemble each other.

    These are leads for an investigator, not evidence: they are excluded from exposure paths
    unless a caller explicitly asks for them, and they carry their score so a reviewer can see
    how thin the resemblance is.
    """
    nodes = [node for node in graph.nodes() if node.kind in kinds and node.name]
    added = 0
    for index, node in enumerate(nodes):
        candidates = [
            Candidate(name=other.name, subject_key=other.key) for other in nodes[index + 1 :]
        ]
        for match in screen_name(node.name, candidates, threshold=threshold):
            if match.subject_key is None:
                continue
            if graph.add_edge(
                Edge(
                    source_key=node.key,
                    target_key=match.subject_key,
                    kind=EdgeKind.SIMILAR_NAME,
                    confidence=match.score,
                    source="fuzzy",
                    detail=match.explain(),
                )
            ):
                added += 1
    return added


def build_graph(
    *,
    assertions: Iterable[SanctionsAssertion] = (),
    histories: Iterable[IdentityHistory] = (),
    link_similar_names: bool = False,
    similarity_threshold: float = 0.92,
) -> EntityGraph:
    """Build a graph from sanctions assertions and identity histories."""
    graph = EntityGraph()
    add_assertions(graph, assertions)
    for history in histories:
        add_identity_history(graph, history)
    if link_similar_names:
        add_name_similarity(graph, threshold=similarity_threshold)
    return graph
