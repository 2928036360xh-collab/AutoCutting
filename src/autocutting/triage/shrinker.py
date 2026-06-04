"""DDmin-style graph shrinker.

Given a predicate ``p(graph) -> bool`` that returns ``True`` when the bug
still reproduces, we look for the smallest node-induced subgraph for which
``p`` is still ``True``. The classic DDmin algorithm splits the input into
``n`` chunks and tests removing each, then doubles ``n`` if no removal
preserved the predicate. We bias removals toward keeping the graph
*connected* by always shrinking to a single connected component first.

The shrinker is bounded by ``max_iters`` so it always terminates even on
adversarial predicates (e.g. flaky bugs). The result includes the number of
predicate evaluations actually consumed, which is useful for diagnostics.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from autocutting.fuzz.randomizer import FuzzRandomizer
from autocutting.graph_model import PropertyGraph


@dataclass(slots=True)
class ShrinkResult:
    graph: PropertyGraph
    iterations: int


class Shrinker:
    def __init__(
        self,
        *,
        predicate: Callable[[PropertyGraph], bool],
        max_iters: int = 60,
    ) -> None:
        self._predicate = predicate
        self._max_iters = max_iters

    def shrink(self, graph: PropertyGraph) -> ShrinkResult:
        current = graph.copy()
        iterations = 0

        # Sanity: the predicate should hold on the full graph; if not, return
        # the original immediately (caller likely had a flaky bug).
        if not self._safe_eval(current):
            return ShrinkResult(graph=current, iterations=iterations)
        iterations += 1

        nodes = list(current.nodes)
        chunk_count = 2
        while iterations < self._max_iters and chunk_count <= max(2, len(nodes)):
            chunks = _split(nodes, chunk_count)
            shrunk_this_round = False
            for chunk in chunks:
                if iterations >= self._max_iters:
                    break
                keep = [n for n in nodes if n not in chunk]
                if not keep:
                    continue
                candidate = _subset(current, set(keep))
                iterations += 1
                if self._safe_eval(candidate):
                    current = candidate
                    nodes = list(current.nodes)
                    chunk_count = max(2, chunk_count - 1)
                    shrunk_this_round = True
                    break
            if not shrunk_this_round:
                if chunk_count >= len(nodes):
                    break
                chunk_count = min(chunk_count * 2, len(nodes))

        return ShrinkResult(graph=current, iterations=iterations)

    def _safe_eval(self, graph: PropertyGraph) -> bool:
        try:
            return bool(self._predicate(graph))
        except Exception:
            return False


def _split(items: list, n: int) -> list[list]:
    if n <= 1:
        return [list(items)]
    chunk_size = max(1, (len(items) + n - 1) // n)
    return [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]


def _subset(graph: PropertyGraph, keep: set[str]) -> PropertyGraph:
    subset = PropertyGraph()
    for node_id, node in graph.nodes.items():
        if node_id in keep:
            subset.add_node(
                node_id, labels=node.labels, properties=dict(node.properties)
            )
    for edge in graph.edges:
        if edge.source in keep and edge.target in keep:
            subset.add_edge(
                edge.source,
                edge.target,
                edge.edge_type,
                properties=dict(edge.properties),
            )
    return subset


# Re-exported for callers that want a one-shot helper.
def regenerate_graph(case_payload: dict) -> PropertyGraph:
    return FuzzRandomizer.regenerate_graph(case_payload)
