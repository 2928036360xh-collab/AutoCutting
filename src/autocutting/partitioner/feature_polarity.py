from __future__ import annotations

import math
from collections.abc import Iterable

from autocutting.graph_model import PropertyGraph

from .base import GraphPartitioner, Partition


class FeaturePolarityPartitioner(GraphPartitioner):
    """Partition by a graph feature and an explicit high/low polarity."""

    _NODE_FEATURES = {"degree", "clustering", "node-betweenness"}

    def __init__(
        self,
        feature: str,
        polarity: str,
        *,
        node_quantile: float = 0.2,
        edge_divisor: int = 8,
        betweenness_sample: int = 64,
        seed: int = 0,
    ) -> None:
        if feature not in {*self._NODE_FEATURES, "edge-betweenness"}:
            raise ValueError(f"Unknown feature: {feature!r}")
        if polarity not in {"high", "low"}:
            raise ValueError("polarity must be 'high' or 'low'.")
        if not 0.0 < node_quantile <= 1.0:
            raise ValueError("node_quantile must be in (0, 1].")
        if edge_divisor < 1:
            raise ValueError("edge_divisor must be >= 1.")
        if betweenness_sample < 1:
            raise ValueError("betweenness_sample must be >= 1.")
        self._feature = feature
        self._polarity = polarity
        self._node_quantile = node_quantile
        self._edge_divisor = edge_divisor
        self._betweenness_sample = betweenness_sample
        self._seed = seed

    def partition(self, graph: PropertyGraph) -> Partition:
        if not graph.nodes:
            return Partition(full_graph=graph)
        if self._feature == "edge-betweenness":
            return self._partition_by_edge_betweenness(graph)
        return self._partition_by_node_feature(graph)

    def _partition_by_node_feature(self, graph: PropertyGraph) -> Partition:
        scores = self._node_scores(graph)
        ranked = self._rank_items(scores.items())
        selected_count = max(1, math.ceil(len(ranked) * self._node_quantile))
        selected = {node for node, _ in ranked[:selected_count]}
        rest = set(graph.nodes) - selected
        if not rest:
            return self._single_block_partition(graph)
        return self._partition_from_node_sets(graph, [selected, rest])

    def _partition_by_edge_betweenness(self, graph: PropertyGraph) -> Partition:
        import networkx as nx

        undirected = self._to_undirected(graph)
        if undirected.number_of_edges() == 0:
            return self._ordered_bisection(graph)

        sample = self._betweenness_k(undirected.number_of_nodes())
        try:
            scores = nx.edge_betweenness_centrality(
                undirected,
                k=sample,
                seed=self._seed,
            )
        except nx.NetworkXError:
            return self._ordered_bisection(graph)

        selected_count = max(1, math.ceil(undirected.number_of_edges() / self._edge_divisor))
        ranked = self._rank_items(
            (tuple(sorted((str(edge[0]), str(edge[1])))), score)
            for edge, score in scores.items()
        )
        selected_edges = [edge for edge, _ in ranked[:selected_count]]

        cut_graph = undirected.copy()
        cut_graph.remove_edges_from(selected_edges)
        components = [set(map(str, component)) for component in nx.connected_components(cut_graph)]
        if len(components) > 1:
            return self._partition_from_node_sets(graph, components)

        endpoint_components = self._endpoint_coloring_components(graph, selected_edges)
        return self._partition_from_node_sets(graph, endpoint_components)

    def _node_scores(self, graph: PropertyGraph) -> dict[str, float]:
        import networkx as nx

        if self._feature == "degree":
            degree: dict[str, float] = {node_id: 0.0 for node_id in graph.nodes}
            for edge in graph.edges:
                if edge.source == edge.target:
                    continue
                degree[edge.source] += 1.0
                degree[edge.target] += 1.0
            return degree

        undirected = self._to_undirected(graph)
        if self._feature == "clustering":
            return {str(node): float(score) for node, score in nx.clustering(undirected).items()}

        sample = self._betweenness_k(undirected.number_of_nodes())
        return {
            str(node): float(score)
            for node, score in nx.betweenness_centrality(
                undirected,
                k=sample,
                seed=self._seed,
            ).items()
        }

    def _rank_items(self, items: Iterable[tuple[object, float]]) -> list[tuple[object, float]]:
        if self._polarity == "high":
            return sorted(items, key=lambda item: (-item[1], item[0]))
        return sorted(items, key=lambda item: (item[1], item[0]))

    def _betweenness_k(self, node_count: int) -> int | None:
        if node_count <= self._betweenness_sample:
            return None
        return self._betweenness_sample

    def _to_undirected(self, graph: PropertyGraph):
        import networkx as nx

        undirected = nx.Graph()
        for node_id in graph.nodes:
            undirected.add_node(node_id)
        for edge in graph.edges:
            if edge.source != edge.target:
                undirected.add_edge(edge.source, edge.target)
        return undirected

    def _endpoint_coloring_components(
        self,
        graph: PropertyGraph,
        selected_edges: list[tuple[str, str]],
    ) -> list[set[str]]:
        import networkx as nx

        if not selected_edges:
            return self._ordered_bisection_components(graph)

        selected_graph = nx.Graph()
        selected_graph.add_edges_from(selected_edges)
        try:
            coloring = nx.algorithms.bipartite.color(selected_graph)
        except nx.NetworkXError:
            source, target = selected_edges[0]
            left, right = {source}, {target}
        else:
            left = {str(node) for node, color in coloring.items() if color == 0}
            right = {str(node) for node, color in coloring.items() if color == 1}
            if not left or not right:
                source, target = selected_edges[0]
                left, right = {source}, {target}

        assigned = left | right
        for node_id in sorted(set(graph.nodes) - assigned):
            if len(left) <= len(right):
                left.add(node_id)
            else:
                right.add(node_id)
        if not left or not right:
            return self._ordered_bisection_components(graph)
        return [left, right]

    def _ordered_bisection(self, graph: PropertyGraph) -> Partition:
        return self._partition_from_node_sets(graph, self._ordered_bisection_components(graph))

    def _ordered_bisection_components(self, graph: PropertyGraph) -> list[set[str]]:
        sorted_nodes = sorted(graph.nodes)
        if len(sorted_nodes) <= 1:
            return [set(sorted_nodes)]
        half = max(1, len(sorted_nodes) // 2)
        return [set(sorted_nodes[:half]), set(sorted_nodes[half:])]

    def _single_block_partition(self, graph: PropertyGraph) -> Partition:
        return Partition(
            full_graph=graph,
            blocks=[self._build_block(graph, 0, set(graph.nodes))],
        )

    def _partition_from_node_sets(
        self,
        graph: PropertyGraph,
        components: list[set[str]],
    ) -> Partition:
        components = [set(component) for component in components if component]
        if not components:
            return Partition(full_graph=graph)

        covered = set().union(*components)
        missing = set(graph.nodes) - covered
        if missing:
            components[-1].update(missing)

        node_to_block: dict[str, int] = {}
        blocks = []
        for block_id, component in enumerate(components):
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
