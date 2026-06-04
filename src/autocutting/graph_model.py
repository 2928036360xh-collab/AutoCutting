from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class NodeRecord:
    node_id: str
    labels: tuple[str, ...] = ()
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class EdgeRecord:
    source: str
    target: str
    edge_type: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class NodeIdProvenance:
    original_to_mutated: dict[str, str] = field(default_factory=dict)
    mutated_to_original: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class PropertyGraph:
    nodes: dict[str, NodeRecord] = field(default_factory=dict)
    edges: list[EdgeRecord] = field(default_factory=list)
    node_id_provenance: NodeIdProvenance | None = None

    def add_node(
        self,
        node_id: str,
        *,
        labels: tuple[str, ...] = (),
        properties: dict[str, Any] | None = None,
    ) -> None:
        self.nodes[node_id] = NodeRecord(
            node_id=node_id,
            labels=labels,
            properties=dict(properties or {}),
        )

    def add_edge(
        self,
        source: str,
        target: str,
        edge_type: str,
        *,
        properties: dict[str, Any] | None = None,
    ) -> None:
        if source not in self.nodes or target not in self.nodes:
            raise KeyError("Both source and target nodes must exist before adding an edge.")

        self.edges.append(
            EdgeRecord(
                source=source,
                target=target,
                edge_type=edge_type,
                properties=dict(properties or {}),
            )
        )

    def copy(self) -> PropertyGraph:
        clone = PropertyGraph()
        for node in self.nodes.values():
            clone.add_node(
                node.node_id,
                labels=node.labels,
                properties=node.properties,
            )
        for edge in self.edges:
            clone.add_edge(
                edge.source,
                edge.target,
                edge.edge_type,
                properties=edge.properties,
            )
        if self.node_id_provenance is not None:
            clone.node_id_provenance = NodeIdProvenance(
                original_to_mutated=dict(self.node_id_provenance.original_to_mutated),
                mutated_to_original=dict(self.node_id_provenance.mutated_to_original),
            )
        return clone
