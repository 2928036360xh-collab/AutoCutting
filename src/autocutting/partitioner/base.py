from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from autocutting.graph_model import EdgeRecord, PropertyGraph


@dataclass(slots=True, frozen=True)
class PartitionBlock:
    block_id: int
    subgraph: PropertyGraph
    node_ids: frozenset[str]


@dataclass(slots=True)
class Partition:
    full_graph: PropertyGraph
    blocks: list[PartitionBlock] = field(default_factory=list)
    cutting_edges: list[EdgeRecord] = field(default_factory=list)

    @property
    def k(self) -> int:
        return len(self.blocks)

    def block_for_node(self, node_id: str) -> int | None:
        for block in self.blocks:
            if node_id in block.node_ids:
                return block.block_id
        return None

    def assert_node_disjoint(self) -> None:
        seen: set[str] = set()
        for block in self.blocks:
            overlap = seen & block.node_ids
            if overlap:
                raise ValueError(
                    f"Block {block.block_id} overlaps previous blocks at nodes: {sorted(overlap)!r}"
                )
            seen.update(block.node_ids)

    def covers_all_nodes(self) -> bool:
        seen: set[str] = set()
        for block in self.blocks:
            seen.update(block.node_ids)
        return seen == set(self.full_graph.nodes)


class GraphPartitioner(ABC):
    @abstractmethod
    def partition(self, graph: PropertyGraph) -> Partition:
        """Return a Partition with disjoint blocks and the cut edges between them."""

    def _build_block(
        self,
        graph: PropertyGraph,
        block_id: int,
        node_ids: set[str],
    ) -> PartitionBlock:
        subgraph = PropertyGraph()
        for node_id in node_ids:
            node = graph.nodes[node_id]
            subgraph.add_node(
                node.node_id,
                labels=node.labels,
                properties=dict(node.properties),
            )
        for edge in graph.edges:
            if edge.source in node_ids and edge.target in node_ids:
                subgraph.add_edge(
                    edge.source,
                    edge.target,
                    edge.edge_type,
                    properties=dict(edge.properties),
                )
        return PartitionBlock(
            block_id=block_id,
            subgraph=subgraph,
            node_ids=frozenset(node_ids),
        )

    def _collect_cut_edges(
        self,
        graph: PropertyGraph,
        node_to_block: dict[str, int],
    ) -> list[EdgeRecord]:
        cuts: list[EdgeRecord] = []
        for edge in graph.edges:
            source_block = node_to_block.get(edge.source)
            target_block = node_to_block.get(edge.target)
            if source_block is None or target_block is None:
                continue
            if source_block != target_block:
                cuts.append(
                    EdgeRecord(
                        source=edge.source,
                        target=edge.target,
                        edge_type=edge.edge_type,
                        properties=dict(edge.properties),
                    )
                )
        return cuts
