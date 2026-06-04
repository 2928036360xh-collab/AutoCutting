from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph
from autocutting.partitioner.base import Partition


@dataclass(slots=True)
class DifferentialDiscrepancy:
    backend_a: str
    backend_b: str
    only_in_a: list[Any] = field(default_factory=list)
    only_in_b: list[Any] = field(default_factory=list)


class DifferentialRunner:
    """Run the same logical query across multiple backends and diff results.

    Usage patterns:
    1. Pass `partition=None` and a single graph to compare engines on the full graph.
    2. Pass a `Partition` with an `assignment` mapping block_id -> backend name to
       distribute blocks across backends and compare per-block result sets.
    """

    def __init__(self, adapters: Mapping[str, GraphAdapter]) -> None:
        if not adapters:
            raise ValueError("DifferentialRunner requires at least one adapter.")
        self._adapters = dict(adapters)

    @property
    def backends(self) -> list[str]:
        return list(self._adapters)

    def run_full_graph(
        self,
        graph: PropertyGraph,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> dict[str, list[Any]]:
        results: dict[str, list[Any]] = {}
        for name, adapter in self._adapters.items():
            adapter.connect()
            adapter.load_graph(graph)
            results[name] = list(adapter.run_query(query, parameters))
        return results

    def run_partition(
        self,
        partition: Partition,
        query: str,
        assignment: Mapping[int, str],
        parameters: Mapping[str, Any] | None = None,
    ) -> dict[int, tuple[str, list[Any]]]:
        block_results: dict[int, tuple[str, list[Any]]] = {}
        for block in partition.blocks:
            backend_name = assignment.get(block.block_id)
            if backend_name is None:
                raise KeyError(
                    f"No backend assigned for block {block.block_id}."
                )
            adapter = self._adapters[backend_name]
            adapter.connect()
            adapter.load_graph(block.subgraph)
            block_results[block.block_id] = (
                backend_name,
                list(adapter.run_query(query, parameters)),
            )
        return block_results

    def diff_results(
        self,
        results: Mapping[str, list[Any]],
        *,
        query_type: str | None = None,
    ) -> list[DifferentialDiscrepancy]:
        """Diff per-backend result sets.

        When ``query_type`` is provided the rows are first canonicalized so
        serialization differences across backends do not surface as
        discrepancies (use ``query_type=None`` for raw byte-level diffs).
        """
        if query_type is not None:
            from autocutting.triage.canonicalizer import canonicalize_row

            # Special case: GDS WCC. Component-id values are
            # implementation-defined (Neo4j GDS uses internal node ids,
            # Memgraph MAGE uses an arbitrary representative). Comparing
            # raw `(node_id, component_id)` rows would always disagree,
            # even when the partitions are identical. Convert each result
            # to a frozenset-of-frozensets partition first; backends agree
            # iff their partitions are equal.
            if query_type == "gds_wcc":
                from autocutting.triage.canonicalizer import _row_to_mapping

                def _partition(rows: list[Any]) -> frozenset[frozenset[Any]]:
                    groups: dict[Any, list[Any]] = {}
                    for r in rows:
                        f = _row_to_mapping(r)
                        groups.setdefault(f.get("component"), []).append(
                            f.get("node_id")
                        )
                    return frozenset(frozenset(v) for v in groups.values())

                normalized = {
                    name: Counter([_partition(items)])
                    for name, items in results.items()
                }
            else:
                from autocutting.triage.canonicalizer import (
                    ORDER_SENSITIVE_TEMPLATES,
                )
                if query_type in ORDER_SENSITIVE_TEMPLATES:
                    # Order-sensitive templates use ORDER BY ... LIMIT so
                    # two backends that emit the same multiset in
                    # different orders are themselves divergent. Wrap the
                    # ordered tuple in a Counter of one element so the
                    # downstream subtraction still yields meaningful
                    # only_in_a / only_in_b lists.
                    normalized = {
                        name: Counter([
                            tuple(canonicalize_row(item, query_type) for item in items)
                        ])
                        for name, items in results.items()
                    }
                else:
                    normalized = {
                        name: Counter(canonicalize_row(item, query_type) for item in items)
                        for name, items in results.items()
                    }
        else:
            normalized = {
                name: Counter(self._freeze(item) for item in items)
                for name, items in results.items()
            }
        names = list(normalized)
        discrepancies: list[DifferentialDiscrepancy] = []
        for index, name_a in enumerate(names):
            for name_b in names[index + 1 :]:
                if normalized[name_a] == normalized[name_b]:
                    continue
                only_in_a = list((normalized[name_a] - normalized[name_b]).elements())
                only_in_b = list((normalized[name_b] - normalized[name_a]).elements())
                discrepancies.append(
                    DifferentialDiscrepancy(
                        backend_a=name_a,
                        backend_b=name_b,
                        only_in_a=only_in_a,
                        only_in_b=only_in_b,
                    )
                )
        return discrepancies

    def _freeze(self, value: Any) -> Any:
        if isinstance(value, dict):
            return tuple(sorted((str(k), self._freeze(v)) for k, v in value.items()))
        if isinstance(value, (list, tuple)):
            return tuple(self._freeze(item) for item in value)
        if isinstance(value, set):
            return tuple(sorted(self._freeze(item) for item in value))
        return value
