"""EdgeBetweennessPartitioner — Girvan–Newman style highway cut.

Picks the top ``ceil(m / divisor)`` edges by edge-betweenness centrality
and removes them. These are the "highway" edges that lie on the most
shortest paths, so cutting them maximally disrupts variable-length path
enumeration and bow-tie / triangle counting.

Cost is O(V*E); to keep iteration time bounded, callers should restrict
this strategy to graphs with ``num_nodes <= 60``. The ``select_partitioner``
factory enforces that cap and falls back to SpectralBisection above it.
"""

from __future__ import annotations

import math

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class EdgeBetweennessPartitioner(GraphPartitioner):
    def __init__(self, divisor: int = 8) -> None:
        if divisor < 1:
            raise ValueError("divisor must be >= 1.")
        self._divisor = divisor

    def partition(self, graph: PropertyGraph) -> Partition:
        import networkx as nx

        if not graph.nodes:
            return Partition(full_graph=graph)

        undirected = nx.Graph()
        for node_id in graph.nodes:
            undirected.add_node(node_id)
        for edge in graph.edges:
            if edge.source != edge.target:
                undirected.add_edge(edge.source, edge.target)

        if undirected.number_of_edges() == 0:
            sorted_nodes = sorted(graph.nodes)
            half = max(1, len(sorted_nodes) // 2)
            blocks = [
                self._build_block(graph, 0, set(sorted_nodes[:half])),
                self._build_block(graph, 1, set(sorted_nodes[half:])),
            ]
            return Partition(full_graph=graph, blocks=blocks)

        try:
            scores = nx.edge_betweenness_centrality(undirected)
        except nx.NetworkXError:
            sorted_nodes = sorted(graph.nodes)
            half = max(1, len(sorted_nodes) // 2)
            blocks = [
                self._build_block(graph, 0, set(sorted_nodes[:half])),
                self._build_block(graph, 1, set(sorted_nodes[half:])),
            ]
            return Partition(full_graph=graph, blocks=blocks)

        m = undirected.number_of_edges()
        k = max(1, math.ceil(m / self._divisor))
        ranked = sorted(scores.items(), key=lambda item: -item[1])
        cut_pairs = {tuple(sorted(edge)) for edge, _ in ranked[:k]}

        cut_graph = undirected.copy()
        cut_graph.remove_edges_from([edge for edge, _ in ranked[:k]])
        components = list(nx.connected_components(cut_graph))
        if len(components) <= 1:
            # Single big component remains: bisect by node order.
            sorted_nodes = sorted(cut_graph.nodes)
            half = max(1, len(sorted_nodes) // 2)
            components = [set(sorted_nodes[:half]), set(sorted_nodes[half:])]

        node_to_block: dict[str, int] = {}
        blocks = []
        for block_id, component in enumerate(components):
            node_ids = {str(node) for node in component}
            for node_id in node_ids:
                node_to_block[node_id] = block_id
            blocks.append(self._build_block(graph, block_id, node_ids))

        partition = Partition(full_graph=graph, blocks=blocks)
        partition.cutting_edges = [
            edge
            for edge in self._collect_cut_edges(graph, node_to_block)
            if tuple(sorted((edge.source, edge.target))) in cut_pairs
            or node_to_block[edge.source] != node_to_block[edge.target]
        ]
        partition.assert_node_disjoint()
        return partition
