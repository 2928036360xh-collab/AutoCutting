"""Smoke test: verify partition oracle end-to-end against live Neo4j+GDS.

Builds a small two-WCC graph, runs each partition-oracle template on the
full graph and on each WCC, then invokes verify_partition. Expects no
violations (both backends agree under the invariants we trust).
"""
from __future__ import annotations

from autocutting.adapters.neo4j_adapter import Neo4jAdapter
from autocutting.differential.partition_oracle import (
    PARTITION_ORACLE_TEMPLATES,
    find_wccs,
    subgraph_for_nodes,
    verify_partition,
)
from autocutting.fuzz.campaign import _build_query  # noqa: PLC2701
from autocutting.graph_model import PropertyGraph
from autocutting.query_builder.cypher_builder import CypherQueryBuilder


def _two_wcc_graph() -> PropertyGraph:
    g = PropertyGraph()
    # WCC1: triangle a-b-c-a
    for n in ("a", "b", "c"):
        g.add_node(n, labels={"N"})
    g.add_edge("a", "b", "REL")
    g.add_edge("b", "c", "REL")
    g.add_edge("c", "a", "REL")
    # WCC2: chain x-y-z
    for n in ("x", "y", "z"):
        g.add_node(n, labels={"N"})
    g.add_edge("x", "y", "REL")
    g.add_edge("y", "z", "REL")
    return g


def _normalize(rec):
    if isinstance(rec, dict):
        return rec
    if hasattr(rec, "data"):
        return dict(rec.data())
    return dict(rec)


def main():
    g = _two_wcc_graph()
    wccs = sorted([w for w in find_wccs(g) if len(w) >= 2], key=lambda s: sorted(s))
    print(f"WCCs: {[sorted(w) for w in wccs]}")
    assert len(wccs) == 2

    neo = Neo4jAdapter("bolt://localhost:7689", "neo4j", "12345678")
    neo.connect()
    builder = CypherQueryBuilder()

    failed = []
    for template in PARTITION_ORACLE_TEMPLATES:
        print(f"\n=== {template} ===")
        try:
            cypher = _build_query(builder, template, subgraph_range=None, hint=None)
        except Exception as e:  # noqa: BLE001
            print(f"  build_query failed: {e}")
            continue

        # Full graph
        neo.run_query("MATCH (n) DETACH DELETE n")
        neo.load_graph(g)
        full_rows = [_normalize(r) for r in neo.run_query(cypher.text, cypher.parameters)]
        print(f"  full rows: {len(full_rows)}")

        # Per WCC
        block_rows = []
        for sub_nodes in wccs:
            sub = subgraph_for_nodes(g, sub_nodes)
            neo.run_query("MATCH (n) DETACH DELETE n")
            neo.load_graph(sub)
            rows = [_normalize(r) for r in neo.run_query(cypher.text, cypher.parameters)]
            block_rows.append(rows)
            print(f"  WCC {sorted(sub_nodes)}: {len(rows)} rows")

        result = verify_partition(
            template=template,
            backend="neo4j",
            full_rows=full_rows,
            block_rows_per_wcc=block_rows,
            wccs=wccs,
            eps=1e-3,
        )
        if result.has_violations:
            failed.append(template)
            print(f"  [FAIL] {len(result.violations)} violations:")
            for v in result.violations[:5]:
                print(f"     {v.invariant} node={v.node_id} full={v.full_value} block={v.block_value} diff={v.abs_diff}")
        else:
            print(f"  [OK] no violations (wccs={result.num_wccs})")

    neo.close()
    if failed:
        print(f"\n!!! Templates with unexpected violations: {failed}")
        raise SystemExit(1)
    print("\nAll partition-oracle templates verified OK.")


if __name__ == "__main__":
    main()
