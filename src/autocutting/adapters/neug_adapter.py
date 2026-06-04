"""NeuG adapter (Alibaba's HTAP graph DB, https://github.com/alibaba/neug).

NeuG ships a Cypher-compatible engine inspired by Kuzu/DuckDB and exposes an
embedded Python API::

    import neug
    db = neug.Database("/path/to/db")
    conn = db.connect()
    result = conn.execute("MATCH (n) RETURN n")
    for record in result:
        print(record[0])

The adapter maps onto our ``GraphAdapter`` contract using a single
``Entity`` node table and a generic ``REL`` relationship table, mirroring the
strategy used by :class:`KuzuAdapter`.

Requires the ``neug`` Python wheel::

    pip install neug
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph


class NeuGAdapter(GraphAdapter):
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = str(database_path)
        self._database: Any | None = None
        self._connection: Any | None = None

    @property
    def backend_name(self) -> str:
        return "neug"

    def connect(self) -> None:
        if self._connection is not None:
            return
        import neug  # local import: optional dep

        self._database = neug.Database(self._database_path)
        self._connection = self._database.connect()

    def close(self) -> None:
        self._connection = None
        self._database = None

    def reset(self) -> None:
        self.connect()
        # NeuG follows Kuzu's DDL closely; mirror the same drop/create dance.
        try:
            tables = self._exec("CALL SHOW_TABLES() RETURN *")
            for row in tables:
                name = row[0] if not isinstance(row, dict) else row.get("name")
                if name:
                    try:
                        self._exec(f"DROP TABLE {name}")
                    except Exception:
                        pass
        except Exception:
            pass

    def load_graph(self, graph: PropertyGraph) -> None:
        self.reset()
        self._exec(
            "CREATE NODE TABLE Entity(node_id STRING, labels STRING[], "
            "payload STRING, PRIMARY KEY(node_id))"
        )
        self._exec(
            "CREATE REL TABLE REL(FROM Entity TO Entity, edge_type STRING, "
            "payload STRING)"
        )
        for node in graph.nodes.values():
            self._exec(
                "CREATE (:Entity {node_id: $node_id, labels: $labels, "
                "payload: $payload})",
                {
                    "node_id": node.node_id,
                    "labels": list(node.labels),
                    "payload": json.dumps(node.properties, default=str),
                },
            )
        for edge in graph.edges:
            self._exec(
                "MATCH (s:Entity), (t:Entity) "
                "WHERE s.node_id = $source AND t.node_id = $target "
                "CREATE (s)-[:REL {edge_type: $edge_type, payload: $payload}]->(t)",
                {
                    "source": edge.source,
                    "target": edge.target,
                    "edge_type": edge.edge_type,
                    "payload": json.dumps(edge.properties, default=str),
                },
            )

    def export_graph(self) -> PropertyGraph:
        out = PropertyGraph()
        for node_id, labels, payload in self._exec(
            "MATCH (n:Entity) RETURN n.node_id, n.labels, n.payload"
        ):
            out.add_node(
                str(node_id),
                labels=tuple(labels or []),
                properties={"payload": payload},
            )
        for source, target, edge_type, payload in self._exec(
            "MATCH (s:Entity)-[r:REL]->(t:Entity) "
            "RETURN s.node_id, t.node_id, r.edge_type, r.payload"
        ):
            out.add_edge(str(source), str(target), str(edge_type),
                         properties={"payload": payload})
        return out

    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        return self._exec(query, parameters)

    # ------------------------------------------------------------------
    # internal: execute + materialize rows in one place
    # ------------------------------------------------------------------
    def _exec(self, query: str, parameters: Mapping[str, Any] | None = None) -> list[Any]:
        self.connect()
        params = dict(parameters or {})
        try:
            result = self._connection.execute(query, params) if params else \
                self._connection.execute(query)
        except TypeError:
            # Some NeuG versions take only positional cypher
            result = self._connection.execute(query)

        rows: list[Any] = []
        # Try DataFrame-style first (most NeuG result objects expose this)
        if hasattr(result, "get_as_df"):
            try:
                df = result.get_as_df()
                return list(df.itertuples(index=False, name=None))
            except Exception:
                pass
        # Fall back to has_next/get_next iterator
        if hasattr(result, "has_next") and hasattr(result, "get_next"):
            while result.has_next():
                rows.append(result.get_next())
            return rows
        # Last resort: assume it's already iterable
        try:
            return [tuple(r) if not isinstance(r, (tuple, dict)) else r for r in result]
        except TypeError:
            return [result]
