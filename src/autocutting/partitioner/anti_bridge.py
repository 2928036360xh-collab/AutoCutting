"""AntiBridgePartitioner — cut INSIDE biconnected components.

Where SparseBridgePartitioner cuts at bridges (edges whose removal
disconnects the graph), AntiBridgePartitioner does the opposite: it finds
the largest biconnected component (a maximal subgraph where every pair of
vertices lies on a common simple cycle, i.e. NO bridges exist) and cuts a
minimum edge cut INSIDE it. By construction every cut edge has at least one
parallel path around it, so every removed edge participates in a real cycle.

This is the "perpendicular to bridges" cut shape — the most challenging
input for path / triangle / pattern enumeration planners because cut
filtering must reason about the parallel paths, not just the cut edges.

Falls back to SparseBridge behaviour when the graph has no biconnected
component of size >= 3 (e.g. a tree or empty graph).
"""

from __future__ import annotations

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition
from .sparse_bridge import SparseBridgePartitioner


class AntiBridgePartitioner(GraphPartitioner):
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

        # Find the largest biconnected component (>= 3 nodes, otherwise it
        # is just an edge, i.e. a bridge — defeats the purpose).
        bccs = [bcc for bcc in nx.biconnected_components(undirected) if len(bcc) >= 3]
        if not bccs:
            return SparseBridgePartitioner().partition(graph)
        target = max(bccs, key=len)

        induced = undirected.subgraph(target).copy()
        try:
            cut_edges = nx.minimum_edge_cut(induced)
        except (nx.NetworkXError, nx.NetworkXNotImplemented):
            return SparseBridgePartitioner().partition(graph)
        if not cut_edges:
            return SparseBridgePartitioner().partition(graph)

        cut_edge_set = {tuple(sorted(edge)) for edge in cut_edges}
        cut_graph = undirected.copy()
        cut_graph.remove_edges_from(cut_edges)

        components = list(nx.connected_components(cut_graph))
        if len(components) <= 1:
            return SparseBridgePartitioner().partition(graph)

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
            if tuple(sorted((edge.source, edge.target))) in cut_edge_set
            or node_to_block[edge.source] != node_to_block[edge.target]
        ]
        partition.assert_node_disjoint()
        return partition
