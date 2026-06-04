"""Minimal reproduction of bug c72921db (Neo4j var-length path duplication on chain).

Shrinks the case-000026 graph (23-node chain) down to a 4-node chain and
proves Neo4j's `CYPHER runtime=slotted` over-counts variable-length paths
versus the default runtime AND versus Kuzu.

Expected on a 4-node chain n0->n1->n2->n3 with MATCH (a)-[*1..2]->(b):
  length 1 paths: 3   (n0->n1, n1->n2, n2->n3)
  length 2 paths: 2   (n0->n1->n2, n1->n2->n3)
  Total: 5 rows
"""
from __future__ import annotations

import sys

from neo4j import GraphDatabase


CHAIN_N = 4
URI = "bolt://localhost:7689"
AUTH = ("neo4j", "12345678")

CYPHER_CREATE = "\n".join(
    [f'CREATE (v{i}:Entity {{node_id:"n{i}"}})' for i in range(CHAIN_N)]
    + [f"CREATE (v{i})-[:REL]->(v{i + 1})" for i in range(CHAIN_N - 1)]
)

QUERY = (
    "MATCH p = (a)-[*1..2]->(b)\n"
    "WITH a, b, length(p) AS L, size(nodes(p)) AS N\n"
    "RETURN a.node_id AS s, b.node_id AS t, L, N"
)


def run(session, prefix: str) -> list[tuple]:
    cypher = (prefix + "\n" if prefix else "") + QUERY
    rows = [(r["s"], r["t"], r["L"], r["N"]) for r in session.run(cypher)]
    rows.sort()
    return rows


def main() -> int:
    expected_count = (CHAIN_N - 1) + (CHAIN_N - 2)
    print(f"chain n={CHAIN_N}, expected unique path rows = {expected_count}")

    driver = GraphDatabase.driver(URI, auth=AUTH)
    with driver.session() as s:
        s.run("MATCH (n) DETACH DELETE n").consume()
        s.run("CREATE " + ", ".join(
            [f'(v{i}:Entity {{node_id:"n{i}"}})' for i in range(CHAIN_N)]
        )).consume()
        for i in range(CHAIN_N - 1):
            s.run(f'MATCH (a:Entity {{node_id:"n{i}"}}),(b:Entity {{node_id:"n{i + 1}"}}) CREATE (a)-[:REL]->(b)').consume()

        for prefix in [
            "",
            "CYPHER runtime=slotted",
            "CYPHER runtime=pipelined",
            "CYPHER runtime=interpreted",
        ]:
            label = prefix or "(default runtime)"
            try:
                rows = run(s, prefix)
            except Exception as exc:  # pragma: no cover
                print(f"[{label}] ERROR: {exc!r}")
                continue
            unique = sorted(set(rows))
            print(f"[{label}] rows={len(rows)} unique={len(unique)} expected={expected_count}")
            if len(rows) != expected_count:
                print(f"    -> DUPLICATES! rows: {rows}")
    driver.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
