from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph

class KuzuAdapter(GraphAdapter):

    def __init__(
        self,
        database_path: str | Path,
        *,
        buffer_pool_size: int | None = None,
    ) -> None:
        self._database_path = str(database_path)
        self._buffer_pool_size = (
            buffer_pool_size
            if buffer_pool_size is not None
            else _default_buffer_pool_size()
        )
        self._database: Any | None = None
        self._connection: Any | None = None

    @property
    def backend_name(self) -> str:
        return "kuzu"

    def connect(self) -> None:
        if self._connection is None:
            import kuzu

            # Default Kuzu buffer pool is small (~256MB) which blows up at
            # n>=200 with our ephemeral DB pattern. Bump it modestly to
            # 512 MB and let the OS reclaim if memory pressure rises. We
            # used to set 2 GB here, but that pushed peak RAM past 4 GB
            # when triage-replays open 2-3 ephemeral kuzu instances per
            # round in parallel; the OOM killed the campaign every ~5
            # iterations on a 16 GB host. The constructor tolerates older
            # kuzu builds that don't accept ``buffer_pool_size`` by
            # falling back to defaults.
            try:
                self._database = kuzu.Database(
                    self._database_path,
                    buffer_pool_size=self._buffer_pool_size,
                )
            except TypeError:
                self._database = kuzu.Database(self._database_path)
            self._connection = kuzu.Connection(self._database)

    def close(self) -> None:
        self._connection = None
        self._database = None

    def reset(self) -> None:
        self.connect()
        # Kuzu's `CALL SHOW_TABLES() RETURN *` yields columns
        # (id, name, type, database name, comment). The 0th column is the
        # numeric internal id, NOT a valid identifier — `DROP TABLE 0` is a
        # parser error. We must drop by *name* (column index 1) and quote it
        # defensively in case the name is otherwise unsafe.
        tables = self.run_query("CALL SHOW_TABLES() RETURN *")
        rel_names: list[str] = []
        node_names: list[str] = []
        for row in tables:
            if isinstance(row, dict):
                # SHOW_TABLES columns: id, name, type, database name, comment.
                name = str(row.get("name") or row.get("Name") or "")
                ttype = str(row.get("type") or row.get("Type") or "").upper()
            elif isinstance(row, tuple):
                name = str(row[1]) if len(row) > 1 else str(row[0])
                ttype = str(row[2]).upper() if len(row) > 2 else ""
            else:
                continue
            if not name:
                continue
            if ttype.startswith("REL"):
                rel_names.append(name)
            else:
                node_names.append(name)
        # Drop REL tables first to avoid FK-style dependency errors.
        for name in rel_names + node_names:
            try:
                self.run_query(f'DROP TABLE `{name}`')
            except Exception:
                # Best-effort cleanup; some internal tables (e.g. system) may
                # refuse to drop. The subsequent CREATE TABLE will surface a
                # real conflict if it matters.
                continue

    def load_graph(self, graph: PropertyGraph) -> None:
        self.reset()
        self.run_query(
            "CREATE NODE TABLE Entity(node_id STRING, labels STRING[], payload STRING, PRIMARY KEY(node_id))"
        )
        self.run_query(
            "CREATE REL TABLE REL(FROM Entity TO Entity, edge_type STRING, payload STRING)"
        )

        # Batched UNWIND insert. Per-row CREATE was the dominant cost at
        # n>=200 because every statement re-parses, re-plans, and re-flushes
        # the WAL. Kuzu supports UNWIND $rows AS r CREATE (...) the same way
        # Neo4j does.
        node_rows = [
            {
                "node_id": n.node_id,
                "labels": list(n.labels),
                "payload": repr(n.properties),
            }
            for n in graph.nodes.values()
        ]
        if node_rows:
            for chunk in _chunks(node_rows, 500):
                self.run_query(
                    "UNWIND $rows AS r "
                    "CREATE (:Entity {node_id: r.node_id, labels: r.labels, payload: r.payload})",
                    {"rows": chunk},
                )

        edge_rows = [
            {
                "source": e.source,
                "target": e.target,
                "edge_type": e.edge_type,
                "payload": repr(e.properties),
            }
            for e in graph.edges
        ]
        if edge_rows:
            for chunk in _chunks(edge_rows, 500):
                self.run_query(
                    "UNWIND $rows AS r "
                    "MATCH (s:Entity {node_id: r.source}), (t:Entity {node_id: r.target}) "
                    "CREATE (s)-[:REL {edge_type: r.edge_type, payload: r.payload}]->(t)",
                    {"rows": chunk},
                )

    def export_graph(self) -> PropertyGraph:
        graph = PropertyGraph()

        node_rows = self.run_query(
            "MATCH (n:Entity) RETURN n.node_id, n.labels, n.payload"
        )
        for row in node_rows:
            node_id = row["n.node_id"]
            labels = row["n.labels"]
            payload = row["n.payload"]
            graph.add_node(
                str(node_id),
                labels=tuple(labels or []),
                properties={"payload": payload},
            )

        edge_rows = self.run_query(
            "MATCH (s:Entity)-[r:REL]->(t:Entity) RETURN s.node_id, t.node_id, r.edge_type, r.payload"
        )
        for row in edge_rows:
            graph.add_edge(
                str(row["s.node_id"]),
                str(row["t.node_id"]),
                str(row["r.edge_type"]),
                properties={"payload": row["r.payload"]},
            )

        return graph

    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        self.connect()
        # Kuzu does NOT understand Neo4j-specific optimizer-hint prefixes such
        # as ``CYPHER runtime=slotted``. Strip them at the adapter boundary.
        stripped = query.lstrip()
        if stripped.upper().startswith("CYPHER "):
            newline = stripped.find("\n")
            if newline != -1:
                query = stripped[newline + 1 :]
            else:
                rest = stripped[len("CYPHER ") :]
                upper_rest = rest.upper()
                for kw in ("MATCH", "CREATE", "MERGE", "RETURN", "WITH", "CALL", "UNWIND"):
                    idx = upper_rest.find(kw)
                    if idx != -1:
                        query = rest[idx:]
                        break
                else:
                    query = rest
        parameters = dict(parameters or {})
        try:
            result = self._connection.execute(query, parameters)
        except TypeError:
            result = self._connection.execute(query)

        # Return rows as dicts keyed by RETURN column name so downstream
        # canonicalization (which expects mapping rows like Neo4j returns)
        # works uniformly across backends. A positional tuple like
        # `(5, 2.0, 0.4, 1)` would otherwise be canonicalized as an empty
        # mapping and produce false-positive differential discrepancies
        # against engines that already return column-keyed rows.
        rows: list[Any] = []
        if hasattr(result, "get_as_df"):
            dataframe = result.get_as_df()
            columns = [str(col) for col in dataframe.columns]
            for record in dataframe.itertuples(index=False, name=None):
                rows.append(_strip_internal_keys(dict(zip(columns, record))))
            return rows

        column_names: list[str] = []
        if hasattr(result, "get_column_names"):
            try:
                column_names = [str(name) for name in result.get_column_names()]
            except Exception:
                column_names = []
        while hasattr(result, "has_next") and result.has_next():
            record = result.get_next()
            if column_names and isinstance(record, (list, tuple)) and len(record) == len(column_names):
                rows.append(_strip_internal_keys(dict(zip(column_names, record))))
            else:
                rows.append(_strip_internal_keys(record))
        return rows


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
# Kuzu's pandas conversion attaches per-node/per-rel internal bookkeeping keys
# (``_id`` = (table, offset), ``_label``, ``_src``, ``_dst``) on every node and
# relationship value. These IDs are reassigned on every fresh database load
# (which our QueryExecutor does once per block), so leaving them in the row
# payload causes the subtractive oracle's bag comparison to fire spurious
# "missing"/"unexpected" diffs even when the logical rows are identical. Strip
# them at the adapter boundary so downstream code only ever sees user-visible
# columns.
_KUZU_INTERNAL_KEYS = frozenset({"_id", "_label", "_labels", "_src", "_dst"})


def _chunks(seq: list[Any], size: int) -> Any:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]



def _default_buffer_pool_size() -> int:
    raw = os.environ.get("AUTOCUT_KUZU_BUFFER_POOL_MB")
    if raw:
        try:
            return max(128, int(raw)) * 1024 * 1024
        except ValueError:
            pass
    return 512 * 1024 * 1024

def _strip_internal_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_internal_keys(v) for k, v in value.items() if k not in _KUZU_INTERNAL_KEYS}
    if isinstance(value, list):
        return [_strip_internal_keys(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_strip_internal_keys(item) for item in value)
    return value
