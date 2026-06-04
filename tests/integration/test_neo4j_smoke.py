from __future__ import annotations

import pytest

from autocutting.cli import _annotate_subgraph_id, _make_seed_graph
from autocutting.oracle import SubtractiveOracle
from autocutting.partitioner import SparseBridgePartitioner
from autocutting.query_builder import CypherQueryBuilder, SubgraphRange
from autocutting.runtime import QueryExecutor


@pytest.mark.integration
def test_neo4j_aggregate_self_consistency(neo4j_adapter) -> None:
    graph = _make_seed_graph("default", 3)
    last = _annotate_subgraph_id(graph)
    partition = SparseBridgePartitioner().partition(graph)

    builder = CypherQueryBuilder()
    query = builder.build_aggregate_query(SubgraphRange(0, max(last, 0)))

    executor = QueryExecutor(neo4j_adapter)
    execution = executor.execute(query, partition)

    assert execution.full.rows
    full_row = dict(execution.full.rows[0])
    assert full_row["node_count"] == 3


@pytest.mark.integration
def test_neo4j_path_oracle_passes(neo4j_adapter) -> None:
    graph = _make_seed_graph("chain", 5)
    last = _annotate_subgraph_id(graph)
    partition = SparseBridgePartitioner().partition(graph)
    if len(partition.blocks) < 2:
        pytest.skip("Chain seed produced a single block; cannot exercise k-way oracle.")

    builder = CypherQueryBuilder()
    query = builder.build_multi_hop_path_query(SubgraphRange(0, max(last, 0)))

    executor = QueryExecutor(neo4j_adapter)
    execution = executor.execute(query, partition)

    full_rows = [row.data() if hasattr(row, "data") else row for row in execution.full.rows]
    block_rows = [
        [row.data() if hasattr(row, "data") else row for row in execution.blocks[block.block_id].rows]
        for block in partition.blocks
    ]
    cutting_pairs = [(edge.source, edge.target) for edge in partition.cutting_edges]

    SubtractiveOracle().verify_k_way(
        full_rows, block_rows, cutting_pairs, query_type="path"
    )
