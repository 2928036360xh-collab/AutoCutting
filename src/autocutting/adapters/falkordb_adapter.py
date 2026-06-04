"""FalkorDB adapter (Redis-protocol Cypher engine, port 6379 by default).

FalkorDB is the open-source successor of RedisGraph. It speaks Cypher with a
RedisGraph-flavoured dialect (mostly Neo4j-compatible for the query templates
this fuzzer emits: ``MATCH``, ``CREATE``, multi-hop ``[*N..M]``, aggregates).

The adapter requires the ``falkordb`` Python client::

    pip install falkordb
"""

from __future__ import annotations

from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph


class FalkorDBAdapter(GraphAdapter):
    def __init__(
        self,
        host: str = "localhost",
        port: int = 6379,
        graph_name: str = "autocut",
        password: str | None = None,
        username: str | None = None,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._graph_name = graph_name
        self._password = password
        self._username = username
        self._client: Any | None = None
        self._graph: Any | None = None

    @property
    def backend_name(self) -> str:
        return "falkordb"

    def connect(self) -> None:
        if self._graph is not None:
            return
        from falkordb import FalkorDB  # local import: optional dep

        kwargs: dict[str, Any] = {"host": self._host, "port": self._port}
        if self._password is not None:
            kwargs["password"] = self._password
        if self._username is not None:
            kwargs["username"] = self._username
        self._client = FalkorDB(**kwargs)
        self._graph = self._client.select_graph(self._graph_name)

    def close(self) -> None:
        self._graph = None
        self._client = None

    def reset(self) -> None:
        self.connect()
        try:
            self._graph.delete()
        except Exception:
            pass
        # Re-select after delete so the next query gets a fresh graph object.
        self._graph = self._client.select_graph(self._graph_name)

    def load_graph(self, graph: PropertyGraph) -> None:
        self.reset()
        for node in graph.nodes.values():
            labels = "".join(f":{label}" for label in node.labels) or ":Node"
            props = dict(node.properties)
            props["node_id"] = node.node_id
            # FalkorDB does NOT accept the Neo4j-style ``CREATE (n $map)``
            # inlined-properties shortcut ("Encountered unhandled type in
            # inlined properties."). It DOES accept ``SET n += $map``, so
            # we create the node with just node_id and then bulk-set the
            # rest in a second step.
            self.run_query(
                f"CREATE (n{labels} {{node_id: $node_id}}) SET n += $props",
                {"node_id": node.node_id, "props": props},
            )
        for edge in graph.edges:
            edge_props = dict(edge.properties)
            self.run_query(
                "MATCH (s {node_id: $source}), (t {node_id: $target}) "
                f"CREATE (s)-[r:{edge.edge_type}]->(t) SET r += $props",
                {
                    "source": edge.source,
                    "target": edge.target,
                    "props": edge_props,
                },
            )

    def export_graph(self) -> PropertyGraph:
        out = PropertyGraph()
        node_rows = self.run_query(
            "MATCH (n) RETURN n.node_id AS node_id, labels(n) AS labels, "
            "properties(n) AS props"
        )
        for row in node_rows:
            if isinstance(row, Mapping):
                node_id = row.get("node_id")
                labels = row.get("labels")
                props = row.get("props")
            else:
                node_id, labels, props = row
            properties = dict(props or {})
            properties.pop("node_id", None)
            out.add_node(
                str(node_id),
                labels=tuple(labels or []),
                properties=properties,
            )
        edge_rows = self.run_query(
            "MATCH (s)-[r]->(t) RETURN s.node_id AS source, t.node_id AS target, "
            "type(r) AS edge_type, properties(r) AS props"
        )
        for row in edge_rows:
            if isinstance(row, Mapping):
                source = row.get("source")
                target = row.get("target")
                edge_type = row.get("edge_type")
                props = row.get("props")
            else:
                source, target, edge_type, props = row
            out.add_edge(
                str(source),
                str(target),
                str(edge_type),
                properties=dict(props or {}),
            )
        return out

    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        self.connect()
        # FalkorDB does not understand Neo4j-only optimizer-hint prefixes
        # (e.g. ``CYPHER runtime=slotted``). Strip any leading ``CYPHER ...``
        # line so the remaining query parses as standard openCypher.
        stripped = query.lstrip()
        if stripped.upper().startswith("CYPHER "):
            newline = stripped.find("\n")
            if newline != -1:
                query = stripped[newline + 1 :]
            else:
                # Single-line "CYPHER hint MATCH ..." style: drop until first
                # known keyword that opens a clause.
                rest = stripped[len("CYPHER ") :]
                for kw in ("MATCH", "CREATE", "MERGE", "RETURN", "WITH", "CALL", "UNWIND"):
                    idx = rest.upper().find(kw)
                    if idx != -1:
                        query = rest[idx:]
                        break
                else:
                    query = rest
        params = dict(parameters or {})
        result = self._graph.query(query, params) if params else self._graph.query(query)
        rows = list(result.result_set or [])
        header = list(getattr(result, "header", None) or [])
        if header:
            column_names = [
                str(item[1] if isinstance(item, (list, tuple)) and len(item) > 1 else item)
                for item in header
            ]
            if all(isinstance(row, (list, tuple)) and len(row) == len(column_names) for row in rows):
                return [dict(zip(column_names, row)) for row in rows]
        return rows
