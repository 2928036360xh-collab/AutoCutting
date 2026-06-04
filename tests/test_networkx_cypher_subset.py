"""NetworkXAdapter Cypher-subset hint stripping.

The fuzz randomizer prepends Neo4j optimizer prefixes such as
`CYPHER runtime=slotted` / `CYPHER expressionEngine=compiled`. These are
SUT-only directives with no semantic effect, so the in-process baseline must
strip them and still match the underlying query template instead of raising
ValueError (which would surface as a spurious `exception` bug in fuzz).
"""

from __future__ import annotations

import pytest

from autocutting.adapters import NetworkXAdapter
from autocutting.graph_generator import SeedGraphGenerator


AGGREGATE_BODY = (
    "MATCH (n) WHERE n.subgraph_id >= $subgraph_min "
    "AND n.subgraph_id <= $subgraph_max "
    "RETURN count(DISTINCT n) AS node_count, "
    "sum(size([(n)-[r]->(m) WHERE m.subgraph_id >= $subgraph_min "
    "AND m.subgraph_id <= $subgraph_max | r])) AS edge_count, "
    "avg(size([(n)-[r]->(m) WHERE m.subgraph_id >= $subgraph_min "
    "AND m.subgraph_id <= $subgraph_max | r])) AS avg_out_degree, "
    "max(size([(n)-[r]->(m) WHERE m.subgraph_id >= $subgraph_min "
    "AND m.subgraph_id <= $subgraph_max | r])) AS max_out_degree"
)
PARAMS = {"subgraph_min": 0, "subgraph_max": 9999}


@pytest.mark.parametrize(
    "hint",
    [
        "",
        "CYPHER runtime=slotted\n",
        "CYPHER runtime=interpreted\n",
        "CYPHER runtime=pipelined\n",
        "CYPHER expressionEngine=compiled\n",
        "CYPHER expressionEngine=interpreted\n",
    ],
)
def test_aggregate_query_accepts_cypher_hint_prefix(hint: str) -> None:
    adapter = NetworkXAdapter()
    adapter.load_graph(SeedGraphGenerator().generate())
    rows = adapter.run_query(hint + AGGREGATE_BODY, PARAMS)
    assert len(rows) == 1
    row = rows[0]
    assert "node_count" in row
    assert "edge_count" in row


VAR_PATH_BODY = (
    "MATCH path = (start)-[*1..7]->(finish) "
    "WHERE ALL(node IN nodes(path) "
    "WHERE node.subgraph_id >= $subgraph_min "
    "AND node.subgraph_id <= $subgraph_max) "
    "RETURN start, finish, path"
)


def test_var_path_query_recognized_with_arbitrary_hop_bound() -> None:
    adapter = NetworkXAdapter()
    adapter.load_graph(SeedGraphGenerator().generate())
    rows = adapter.run_query(VAR_PATH_BODY, PARAMS)
    # Must not raise; rows is a list (possibly empty depending on seed graph).
    assert isinstance(rows, list)
