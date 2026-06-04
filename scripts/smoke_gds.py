"""Verify GDS templates run end-to-end on Neo4j (gds.*) and Memgraph (MAGE).

Loads a small graph, runs gds_wcc + gds_pagerank via the canonical Neo4j
form, and (for Memgraph) verifies the regex translation produces a
runnable query that returns the same partition.
"""
from __future__ import annotations

from autocutting.adapters.memgraph_adapter import MemgraphAdapter
from autocutting.adapters.neo4j_adapter import Neo4jAdapter
from autocutting.differential.runner import DifferentialRunner
from autocutting.fuzz.randomizer import FuzzRandomizer
from autocutting.query_builder.cypher_builder import CypherQueryBuilder


def main() -> None:
    rng = FuzzRandomizer(master_seed=42, seed_size_range=(80, 80))
    case = rng.next_case()

    neo = Neo4jAdapter("bolt://localhost:7689", "neo4j", "12345678")
    mem = MemgraphAdapter("bolt://localhost:7688", "", "")
    for a in (neo, mem):
        a.connect()
        a.run_query("MATCH (n) DETACH DELETE n")
        a.load_graph(case.graph)

    builder = CypherQueryBuilder()
    for qtype, qfn in [
        ("gds_wcc", builder.build_gds_wcc_query),
        ("gds_pagerank", builder.build_gds_pagerank_query),
    ]:
        cypher = qfn()
        print(f"\n=== {qtype} ===")
        print("Query:", cypher.text.replace("\n", " "))
        per_backend: dict[str, list] = {}
        for label, adapter in [("neo4j", neo), ("memgraph", mem)]:
            try:
                rows = adapter.run_query(cypher.text, cypher.parameters)
                rows_list = list(rows)
                per_backend[label] = rows_list
                print(f"  {label}: {len(rows_list)} rows  sample={rows_list[:2]}")
            except Exception as exc:
                print(f"  {label}: FAILED {type(exc).__name__}: {exc}")
        if len(per_backend) == 2:
            from autocutting.triage.canonicalizer import canonicalize_row
            from collections import Counter
            sigs = {k: Counter(canonicalize_row(r, query_type=qtype) for r in v) for k, v in per_backend.items()}
            if sigs["neo4j"] == sigs["memgraph"]:
                print("  [OK] both backends agree under canonical equivalence")
            else:
                print("  [DIFF] canonical signatures differ")
                only_n = sigs["neo4j"] - sigs["memgraph"]
                only_m = sigs["memgraph"] - sigs["neo4j"]
                print(f"    neo4j-only count: {sum(only_n.values())}, memgraph-only count: {sum(only_m.values())}")

    for a in (neo, mem):
        a.close()


if __name__ == "__main__":
    main()
