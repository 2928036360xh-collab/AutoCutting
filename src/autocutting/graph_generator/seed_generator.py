from __future__ import annotations

from autocutting.graph_generator.base import GraphGenerator
from autocutting.graph_model import PropertyGraph


class SeedGraphGenerator(GraphGenerator):
    def __init__(self, seed_graph: PropertyGraph | None = None) -> None:
        self._seed_graph = seed_graph or self._default_graph()

    def generate(self) -> PropertyGraph:
        return self._seed_graph.copy()

    def _default_graph(self) -> PropertyGraph:
        graph = PropertyGraph()
        graph.add_node(
            "user:alice",
            labels=("User",),
            properties={"role": "user"},
        )
        graph.add_node(
            "resource:report",
            labels=("Resource",),
            properties={"classification": "internal"},
        )
        graph.add_node(
            "action:view",
            labels=("Action",),
            properties={"effect": "read"},
        )
        graph.add_edge(
            "user:alice",
            "action:view",
            "CAN_TRIGGER",
            properties={"channel": "ui"},
        )
        graph.add_edge(
            "action:view",
            "resource:report",
            "TARGETS",
            properties={"guard": "role_check"},
        )
        return graph
