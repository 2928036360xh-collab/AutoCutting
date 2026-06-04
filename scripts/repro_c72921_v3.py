"""Reproduce via the actual fuzzer adapter + executor stack."""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from autocutting.adapters.neo4j_adapter import Neo4jAdapter
from autocutting.fuzz.multi_campaign import _annotate, _select_partitioner
from autocutting.runtime.query_executor import QueryExecutor
from autocutting.query_builder.cypher_builder import CypherQueryBuilder, SubgraphRange
from autocutting.fuzz.campaign import _build_query
from autocutting.graph_model import PropertyGraph

BUG = Path("fuzz_bugs_smoke24/c72921dbb978f184b23b074fce7003f81b610f5d3d60de93fcc7c853b90b233f.json")


def build_chain_graph(n: int = 23) -> PropertyGraph:
    """Build a chain n0->n1->...->n{n-1} with mixed labels and rel types."""
    g = PropertyGraph()
    label_pool = ["Entity", "Tag", "Event", "Group", "Action", "User", "Resource", "Asset"]
    rel_pool = ["TARGETS", "LINKS", "CONTAINS", "REL", "TRIGGERS", "OWNS", "FOLLOWS"]
    for i in range(n):
        labels = tuple(label_pool[(i + k) % len(label_pool)] for k in range(1 + i % 3))
        g.add_node(f"n{i}", labels=labels, properties={"node_id": f"n{i}", "subgraph_id": i})
    for i in range(n - 1):
        g.add_edge(f"n{i}", f"n{i + 1}", rel_pool[i % len(rel_pool)], properties={})
    return g


def main() -> int:
    bug = json.loads(BUG.read_text())
    case = bug["case"]
    print("case:", case["case_id"], "topology=", case["topology"], "n=", case["seed_size"])

    # Reconstruct graph: chain of 23 nodes, mixed labels, mixed rel types.
    graph = build_chain_graph(23)
    print(f"graph: nodes={len(graph.nodes)} edges={len(list(graph.edges))}")

    max_subgraph_id = _annotate(graph)
    partition = _select_partitioner("edge-betweenness", 3, num_nodes=len(graph.nodes)).partition(graph)
    print(f"partition: blocks={len(partition.blocks)}")

    builder = CypherQueryBuilder()
    cypher = _build_query(
        builder, "named_path_metrics",
        SubgraphRange(0, max(max_subgraph_id, 0)),
        "CYPHER runtime=slotted",
        max_hops=2,
    )
    print(f"query:\n{cypher.text}")

    adapter = Neo4jAdapter("bolt://localhost:7689", "neo4j", "12345678")
    try:
        # Run twice in a row to test for state leakage.
        for run_i in range(3):
            executor = QueryExecutor(adapter)
            report = executor.execute(cypher, partition)
            print(f"\nrun #{run_i + 1}:  full_rows={len(report.full.rows)}")
            cnt = Counter(tuple(r) if isinstance(r, (list, tuple)) else r for r in report.full.rows)
            print(f"   distinct={len(cnt)}  total={sum(cnt.values())}")
            top = cnt.most_common(3)
            for row, n in top:
                print(f"   {n}x  {row}")
    finally:
        adapter.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
