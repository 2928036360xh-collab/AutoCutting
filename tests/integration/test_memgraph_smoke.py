from __future__ import annotations

import pytest

from autocutting.cli import _annotate_subgraph_id, _make_seed_graph
from autocutting.partitioner import SparseBridgePartitioner
from autocutting.query_builder import CypherQueryBuilder, SubgraphRange
from autocutting.runtime import QueryExecutor


@pytest.mark.integration
def test_memgraph_aggregate_smoke(memgraph_adapter) -> None:
    graph = _make_seed_graph("default", 3)
    last = _annotate_subgraph_id(graph)
    partition = SparseBridgePartitioner().partition(graph)

    builder = CypherQueryBuilder()
    query = builder.build_aggregate_query(SubgraphRange(0, max(last, 0)))

    executor = QueryExecutor(memgraph_adapter)
    execution = executor.execute(query, partition)

    assert execution.full.rows
    full_row = dict(execution.full.rows[0])
    assert full_row.get("node_count") == 3
