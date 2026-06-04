"""LadybugDB adapter.

LadybugDB (https://github.com/LadybugDB/ladybug) is the post-rename continuation
of Kùzu — same C++ core, same Cypher dialect, same embedded Python API style::

    import ladybug
    db = ladybug.Database("/path/to/db")
    conn = ladybug.Connection(db)
    result = conn.execute("MATCH (n) RETURN n")

The Python wheel name is ``ladybug`` (``pip install ladybug``). This adapter
mirrors :class:`KuzuAdapter` byte-for-byte except for the import line and
``backend_name``, which keeps differential testing trivially symmetric.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph


class LadybugAdapter(GraphAdapter):
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = str(database_path)
        self._database: Any | None = None
        self._connection: Any | None = None

    @property
    def backend_name(self) -> str:
        return "ladybug"

    def connect(self) -> None:
        if self._connection is not None:
            return
        import ladybug  # local import: optional dep

        self._database = ladybug.Database(self._database_path)
        # Either ladybug.Connection(db) or db.connect() depending on version.
        if hasattr(ladybug, "Connection"):
            self._connection = ladybug.Connection(self._database)
        else:
            self._connection = self._database.connect()

    def close(self) -> None:
        self._connection = None
        self._database = None

    def reset(self) -> None:
        self.connect()
        try:
            tables = self.run_query("CALL SHOW_TABLES() RETURN *")
            for row in tables:
                name = row[0] if isinstance(row, tuple) else row.get("name")
                if name:
                    try:
                        self.run_query(f"DROP TABLE {name}")
                    except Exception:
                        pass
        except Exception:
            pass

    def load_graph(self, graph: PropertyGraph) -> None:
        self.reset()
        self.run_query(
            "CREATE NODE TABLE Entity(node_id STRING, labels STRING[], "
            "payload STRING, PRIMARY KEY(node_id))"
        )
        self.run_query(
            "CREATE REL TABLE REL(FROM Entity TO Entity, edge_type STRING, "
            "payload STRING)"
        )
        for node in graph.nodes.values():
            self.run_query(
                "CREATE (:Entity {node_id: $node_id, labels: $labels, "
                "payload: $payload})",
                {
                    "node_id": node.node_id,
                    "labels": list(node.labels),
                    "payload": repr(node.properties),
                },
            )
        for edge in graph.edges:
            self.run_query(
                "MATCH (s:Entity), (t:Entity) "
                "WHERE s.node_id = $source AND t.node_id = $target "
                "CREATE (s)-[:REL {edge_type: $edge_type, payload: $payload}]->(t)",
                {
                    "source": edge.source,
                    "target": edge.target,
                    "edge_type": edge.edge_type,
                    "payload": repr(edge.properties),
                },
            )

    def export_graph(self) -> PropertyGraph:
        out = PropertyGraph()
        for node_id, labels, payload in self.run_query(
            "MATCH (n:Entity) RETURN n.node_id, n.labels, n.payload"
        ):
            out.add_node(str(node_id), labels=tuple(labels or []),
                         properties={"payload": payload})
        for source, target, edge_type, payload in self.run_query(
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
        self.connect()
        params = dict(parameters or {})
        try:
            result = self._connection.execute(query, params) if params else \
                self._connection.execute(query)
        except TypeError:
            result = self._connection.execute(query)

        if hasattr(result, "get_as_df"):
            try:
                df = result.get_as_df()
                return list(df.itertuples(index=False, name=None))
            except Exception:
                pass
        rows: list[Any] = []
        while hasattr(result, "has_next") and result.has_next():
            rows.append(result.get_next())
        return rows
