from __future__ import annotations

import time
from dataclasses import dataclass, field
from collections.abc import Iterable
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.partitioner.base import Partition
from autocutting.query_builder.cypher_builder import CypherQuery


@dataclass(slots=True)
class ExecutionResult:
    rows: list[Any]
    elapsed_ms: float
    backend: str


@dataclass(slots=True)
class PartitionExecutionReport:
    full: ExecutionResult
    blocks: dict[int, ExecutionResult] = field(default_factory=dict)


class QueryExecutor:
    """Run a CypherQuery on a full graph and on each block of a partition.

    The executor calls `adapter.reset()` + `adapter.load_graph(...)` before each
    query so callers can use a single adapter to fan out across the partition.
    """

    def __init__(self, adapter: GraphAdapter) -> None:
        self._adapter = adapter

    @property
    def adapter(self) -> GraphAdapter:
        return self._adapter

    def execute(
        self,
        query: CypherQuery,
        partition: Partition,
    ) -> PartitionExecutionReport:
        return self.execute_many(
            {"primary": query},
            partition,
            block_query_keys={"primary"},
        )["primary"]

    def execute_many(
        self,
        queries: Mapping[str, CypherQuery],
        partition: Partition,
        *,
        block_query_keys: Iterable[str] | None = None,
    ) -> dict[str, PartitionExecutionReport]:
        """Run a batch of queries while reusing each loaded graph state.

        The full graph is loaded once, then all ``queries`` are executed
        against it. For block subgraphs, only keys in ``block_query_keys`` are
        run, so callers can avoid reloading every block for full-graph-only
        oracles such as APR, planner-diff, and expected-result checks.
        """
        if not queries:
            raise ValueError("execute_many requires at least one query.")
        reports = {
            key: PartitionExecutionReport(
                full=ExecutionResult(
                    rows=[],
                    elapsed_ms=0.0,
                    backend=self._adapter.backend_name,
                )
            )
            for key in queries
        }

        full_results = self._run_many_against(partition.full_graph, queries)
        for key, result in full_results.items():
            reports[key].full = result

        block_keys = set(block_query_keys or ())
        block_queries = {
            key: query for key, query in queries.items() if key in block_keys
        }
        if not block_queries:
            return reports

        for block in partition.blocks:
            block_results = self._run_many_against(block.subgraph, block_queries)
            for key, result in block_results.items():
                reports[key].blocks[block.block_id] = result
        return reports

    def _run_against(self, graph: Any, query: CypherQuery) -> ExecutionResult:
        return self._run_many_against(graph, {"primary": query})["primary"]

    def _run_many_against(
        self,
        graph: Any,
        queries: Mapping[str, CypherQuery],
    ) -> dict[str, ExecutionResult]:
        self._adapter.connect()
        self._adapter.load_graph(graph)
        results: dict[str, ExecutionResult] = {}
        for key, query in queries.items():
            rows = self._timed_run(query.text, query.parameters)
            results[key] = ExecutionResult(
                rows=list(rows.value),
                elapsed_ms=rows.elapsed_ms,
                backend=self._adapter.backend_name,
            )
        return results

    def _timed_run(
        self,
        query_text: str,
        parameters: Mapping[str, Any],
    ) -> "_TimedValue":
        start = time.perf_counter()
        value = self._adapter.run_query(query_text, parameters)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return _TimedValue(value=value, elapsed_ms=elapsed_ms)


@dataclass(slots=True)
class _TimedValue:
    value: Any
    elapsed_ms: float
