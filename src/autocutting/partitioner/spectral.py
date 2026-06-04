"""SpectralBisectionPartitioner — Fiedler-vector sign bisection.

Computes the Fiedler vector (eigenvector of the second-smallest Laplacian
eigenvalue) of the undirected graph and partitions nodes by the sign of
their Fiedler value. Cut edges are every original edge whose endpoints
land on opposite sides.

This is the classical spectral bisection from Pothen-Simon-Liou and
produces a balanced cut that optimises the normalized cut score — a
fundamentally different cut structure from edge-betweenness or community
detection. Falls back to KL-bisection on small / disconnected graphs.
"""

from __future__ import annotations

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class SpectralBisectionPartitioner(GraphPartitioner):
    def __init__(self, seed: int | None = 0) -> None:
        self._seed = seed

    def partition(self, graph: PropertyGraph) -> Partition:
        import networkx as nx
        from networkx.algorithms.community import kernighan_lin_bisection

        if not graph.nodes:
            return Partition(full_graph=graph)

        undirected = nx.Graph()
        for node_id in graph.nodes:
            undirected.add_node(node_id)
        for edge in graph.edges:
            if edge.source != edge.target:
                undirected.add_edge(edge.source, edge.target)

        # Spectral bisection requires a connected graph; if disconnected,
        # operate on the largest connected component and lump the rest
        # into block 1.
        components = list(nx.connected_components(undirected))
        if not components:
            return Partition(full_graph=graph)

        largest = max(components, key=len)
        rest = set(graph.nodes) - largest

        induced = undirected.subgraph(largest).copy()
        left: set
        right: set
        try:
            fiedler = nx.fiedler_vector(induced, seed=self._seed)
        except (nx.NetworkXError, ValueError, ImportError):
            try:
                left, right = kernighan_lin_bisection(induced, seed=self._seed)
            except (nx.NetworkXError, ValueError):
                sorted_nodes = sorted(largest)
                half = max(1, len(sorted_nodes) // 2)
                left = set(sorted_nodes[:half])
                right = set(sorted_nodes[half:])
        else:
            nodes_in_order = list(induced.nodes)
            left = {n for n, v in zip(nodes_in_order, fiedler) if v >= 0}
            right = {n for n, v in zip(nodes_in_order, fiedler) if v < 0}
            if not left or not right:
                # Degenerate eigenvector: fall back to KL.
                try:
                    left, right = kernighan_lin_bisection(induced, seed=self._seed)
                except (nx.NetworkXError, ValueError):
                    sorted_nodes = sorted(largest)
                    half = max(1, len(sorted_nodes) // 2)
                    left = set(sorted_nodes[:half])
                    right = set(sorted_nodes[half:])

        # Glue any disconnected leftovers into the smaller block to keep
        # blocks balanced.
        if rest:
            target = right if len(right) <= len(left) else left
            target.update(rest)

        node_to_block: dict[str, int] = {}
        blocks = []
        for block_id, component in enumerate((left, right)):
            node_ids = {str(node) for node in component}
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
