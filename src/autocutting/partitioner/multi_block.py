from __future__ import annotations

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class MultiBlockPartitioner(GraphPartitioner):
    """Split the graph into k blocks via recursive Kernighan-Lin bisection."""

    def __init__(self, k: int = 4, seed: int | None = 0) -> None:
        if k < 2:
            raise ValueError("MultiBlockPartitioner requires k >= 2.")
        self._k = k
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

        components: list[set[str]] = [set(map(str, graph.nodes))]
        target_k = min(self._k, len(graph.nodes))

        while len(components) < target_k:
            biggest_index = max(
                range(len(components)),
                key=lambda index: len(components[index]),
            )
            biggest = components.pop(biggest_index)
            if len(biggest) < 2:
                components.append(biggest)
                break
            subgraph = undirected.subgraph(biggest)
            try:
                left, right = kernighan_lin_bisection(
                    nx.Graph(subgraph),
                    seed=self._seed,
                )
            except (nx.NetworkXError, ValueError):
                sorted_nodes = sorted(biggest)
                half = max(1, len(sorted_nodes) // 2)
                components.extend(
                    [set(sorted_nodes[:half]), set(sorted_nodes[half:])]
                )
                continue
            components.extend([set(map(str, left)), set(map(str, right))])

        node_to_block: dict[str, int] = {}
        blocks = []
        for block_id, component in enumerate(components):
            for node_id in component:
                node_to_block[node_id] = block_id
            blocks.append(self._build_block(graph, block_id, component))

        partition = Partition(
            full_graph=graph,
            blocks=blocks,
            cutting_edges=self._collect_cut_edges(graph, node_to_block),
        )
        partition.assert_node_disjoint()
        return partition
