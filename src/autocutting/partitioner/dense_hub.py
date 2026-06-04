from __future__ import annotations

import math

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class DenseHubPartitioner(GraphPartitioner):
    """Carve out hub neighbourhoods so cut edges fall on dense (high-degree) regions."""

    def __init__(self, hub_quantile: float = 0.05) -> None:
        if not 0.0 < hub_quantile <= 1.0:
            raise ValueError("hub_quantile must be in (0, 1].")
        self._hub_quantile = hub_quantile

    def partition(self, graph: PropertyGraph) -> Partition:
        if not graph.nodes:
            return Partition(full_graph=graph)

        degree: dict[str, int] = {node_id: 0 for node_id in graph.nodes}
        for edge in graph.edges:
            if edge.source == edge.target:
                continue
            degree[edge.source] += 1
            degree[edge.target] += 1

        ranked = sorted(degree.items(), key=lambda item: (-item[1], item[0]))
        hub_count = max(1, math.ceil(len(ranked) * self._hub_quantile))
        hubs = {node for node, _ in ranked[:hub_count]}
        periphery = set(graph.nodes) - hubs
        if not periphery:
            periphery = {ranked[-1][0]}
            hubs = set(graph.nodes) - periphery

        node_to_block = {node_id: 0 for node_id in hubs}
        node_to_block.update({node_id: 1 for node_id in periphery})

        blocks = [
            self._build_block(graph, 0, hubs),
            self._build_block(graph, 1, periphery),
        ]
        partition = Partition(
            full_graph=graph,
            blocks=blocks,
            cutting_edges=self._collect_cut_edges(graph, node_to_block),
        )
        partition.assert_node_disjoint()
        return partition
