"""CommunityPartitioner — cut every inter-community edge.

Uses Louvain modularity (NetworkX 2.7+) when available, falling back to
greedy modularity. Communities partition the node set; every edge whose
endpoints lie in different communities becomes a cut edge.

This produces many cut edges (often O(sqrt(m)) on modular graphs) and
asymmetric blocks — maximising the bookkeeping the SubtractiveOracle and
differential canonicalizer must perform.
"""

from __future__ import annotations

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class CommunityPartitioner(GraphPartitioner):
    def __init__(self, seed: int = 0) -> None:
        self._seed = seed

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

        communities: list[set]
        try:
            communities = list(
                nx.community.louvain_communities(undirected, seed=self._seed)
            )
        except (AttributeError, nx.NetworkXError):
            try:
                communities = [
                    set(c)
                    for c in nx.community.greedy_modularity_communities(undirected)
                ]
            except (AttributeError, nx.NetworkXError):
                # Final fallback: one community per connected component.
                communities = [set(c) for c in nx.connected_components(undirected)]

        # Drop empty communities and ensure ≥2 blocks (otherwise everything
        # is in one block and there are no cut edges).
        communities = [c for c in communities if c]
        if len(communities) < 2:
            sorted_nodes = sorted(graph.nodes)
            half = max(1, len(sorted_nodes) // 2)
            communities = [set(sorted_nodes[:half]), set(sorted_nodes[half:])]

        node_to_block: dict[str, int] = {}
        blocks = []
        for block_id, community in enumerate(communities):
            node_ids = {str(node) for node in community}
            for node_id in node_ids:
                node_to_block[node_id] = block_id
            blocks.append(self._build_block(graph, block_id, node_ids))

        partition = Partition(
            full_graph=graph,
            blocks=blocks,
            cutting_edges=self._collect_cut_edges(graph, node_to_block),
        )
        partition.assert_node_disjoint()
        return partition
