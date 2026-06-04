from __future__ import annotations

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class SparseBridgePartitioner(GraphPartitioner):
    """Cut along graph bridges so cut edges fall on sparse (low-density) regions."""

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

        bridges = list(nx.bridges(undirected))
        cut_edge_set = {tuple(sorted(edge)) for edge in bridges}

        cut_graph = undirected.copy()
        cut_graph.remove_edges_from(bridges)

        components = list(nx.connected_components(cut_graph))
        if len(components) <= 1:
            # Fallback: split nodes evenly when the graph has no bridges.
            sorted_nodes = sorted(graph.nodes)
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
            if tuple(sorted((edge.source, edge.target))) in cut_edge_set
            or node_to_block[edge.source] != node_to_block[edge.target]
        ]
        partition.assert_node_disjoint()
        return partition
