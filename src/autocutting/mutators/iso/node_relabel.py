from __future__ import annotations

from secrets import SystemRandom

from autocutting.graph_model import NodeIdProvenance, PropertyGraph
from autocutting.mutators.iso.base import IsomorphicMutator


class NodeRelabelMutator(IsomorphicMutator):
    _ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

    def __init__(self, prefix: str = "iso", token_length: int = 16) -> None:
        self._prefix = prefix
        self._token_length = token_length
        self._random = SystemRandom()

    def mutate(self, graph: PropertyGraph) -> PropertyGraph:
        mutated = PropertyGraph()
        remap = self._build_bijective_mapping(graph)
        mutated.node_id_provenance = NodeIdProvenance(
            original_to_mutated=dict(remap),
            mutated_to_original={new_id: old_id for old_id, new_id in remap.items()},
        )

        for node in graph.nodes.values():
            mutated.add_node(
                remap[node.node_id],
                labels=node.labels,
                properties=dict(node.properties),
            )

        for edge in graph.edges:
            mutated.add_edge(
                remap[edge.source],
                remap[edge.target],
                edge.edge_type,
                properties=dict(edge.properties),
            )

        return mutated

    def _build_bijective_mapping(self, graph: PropertyGraph) -> dict[str, str]:
        remap: dict[str, str] = {}
        allocated_ids = set(graph.nodes)

        for original_id in graph.nodes:
            new_id = self._generate_unique_node_id(allocated_ids)
            remap[original_id] = new_id
            allocated_ids.add(new_id)

        return remap

    def _generate_unique_node_id(self, allocated_ids: set[str]) -> str:
        while True:
            token = "".join(
                self._random.choice(self._ALPHABET) for _ in range(self._token_length)
            )
            candidate = f"{self._prefix}:{token}"
            if candidate not in allocated_ids:
                return candidate
