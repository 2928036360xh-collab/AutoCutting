"""Direct repro: replay the exact case-000026 graph against Neo4j and Kuzu.

Reads the bug JSON, runs the create_cypher + query_cypher on Neo4j, then on Kuzu
(via the same adapter the fuzzer uses), and reports row counts + duplicate
multiplicity.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from neo4j import GraphDatabase

NEO4J_URI = "bolt://localhost:7689"
NEO4J_AUTH = ("neo4j", "12345678")

BUG = Path("fuzz_bugs_smoke24/c72921dbb978f184b23b074fce7003f81b610f5d3d60de93fcc7c853b90b233f.json")


def shrink_create(create_cypher: str, keep_n: int) -> str:
    """Keep only nodes v_n0..v_n{keep_n-1} and edges between them."""
    # Naive shrink: split on "\n       " and filter.
    parts = [p.strip().rstrip(",") for p in create_cypher.replace("CREATE ", "").split(",\n")]
    keep = []
    for p in parts:
        ok = True
        for i in range(keep_n, 50):
            if f"v_n{i}" in p:
                ok = False
                break
        if ok:
            keep.append(p)
    return "CREATE " + ",\n       ".join(keep)


def run_neo4j(create: str, query: str) -> Counter:
    driver = GraphDatabase.driver(NEO4J_URI, auth=NEO4J_AUTH)
    try:
        with driver.session() as s:
            s.run("MATCH (n) DETACH DELETE n").consume()
            s.run(create).consume()
            rows = [tuple(r.values()) for r in s.run(query)]
    finally:
        driver.close()
    return Counter(rows)


def main() -> int:
    bug = json.loads(BUG.read_text())
    create = bug["reproduction"]["create_cypher"]
    query = bug["reproduction"]["query_cypher"]
    print("=== Original case (23 nodes) ===")
    full = run_neo4j(create, query)
    expected = sum(full.values())
    print(f"neo4j total rows = {expected}, distinct = {len(full)}")
    if expected != len(full):
        print("    -> Neo4j produced DUPLICATES")
        # Show top-5 most duplicated
        for row, n in full.most_common(5):
            print(f"      {n}x  {row}")

    # Stripped variant: replace runtime hint with default
    query_no_hint = "\n".join(
        line for line in query.splitlines() if not line.strip().startswith("CYPHER ")
    )
    print(f"\n=== Same graph, NO runtime hint ===")
    full_no_hint = run_neo4j(create, query_no_hint)
    print(f"neo4j total rows = {sum(full_no_hint.values())}, distinct = {len(full_no_hint)}")

    # Shrink: try smaller chains.
    for keep_n in [4, 5, 6, 7, 8, 10, 12, 15]:
        small_create = shrink_create(create, keep_n)
        small = run_neo4j(small_create, query)
        total = sum(small.values())
        distinct = len(small)
        flag = "  <-- DUPLICATES" if total != distinct else ""
        expected_distinct = (keep_n - 1) + max(keep_n - 2, 0)
        print(f"keep={keep_n:2d}  total={total:4d}  distinct={distinct:4d}  expected={expected_distinct}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
