from __future__ import annotations

import json
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph


class Neo4jAdapter(GraphAdapter):
    def __init__(
        self,
        uri: str,
        username: str,
        password: str,
        *,
        database: str | None = None,
    ) -> None:
        self._uri = uri
        self._username = username
        self._password = password
        self._database = database
        self._driver: Any | None = None

    @property
    def backend_name(self) -> str:
        return "neo4j"

    def connect(self) -> None:
        if self._driver is None:
            from neo4j import GraphDatabase

            # ``warn_notification_severity=OFF`` silences the per-query
            # "Received notification from DBMS server" log spam emitted by
            # the driver for DEPRECATION / UNSUPPORTED warnings (e.g. when
            # the Community edition silently downgrades a `runtime=` hint).
            # These notifications are NOT bugs — they are advisories from
            # the SUT — so suppress them at the source. If we ever want to
            # surface them as fuzz signals, we should ingest them via
            # `result.consume().notifications` instead of stderr.
            # Try the kwarg name from current neo4j-driver versions; fall
            # back through historical names. If none are accepted we just
            # accept the noise rather than failing connect().
            for kwargs in (
                {"notifications_min_severity": "OFF"},
                {"warn_notification_severity": "OFF"},
                {},
            ):
                try:
                    self._driver = GraphDatabase.driver(
                        self._uri,
                        auth=(self._username, self._password),
                        **kwargs,
                    )
                    break
                except (TypeError, ValueError):
                    continue

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    def reset(self) -> None:
        self.run_query("MATCH (n) DETACH DELETE n")

    # Universal label injected on every node so we can build a single
    # node_id index that covers MATCH lookups during edge loading and
    # any user query that does ``MATCH (n)``. Pre-existing fuzz templates
    # never reference this label, so it is invisible to them.
    _UNIVERSAL_LABEL = "_FuzzNode"

    def load_graph(self, graph: PropertyGraph) -> None:
        """Batched load: group nodes by label tuple and edges by type, then
        emit one UNWIND CREATE per group. Reduces round-trip count from
        O(N+E) to O(distinct_label_combos + distinct_edge_types).

        A property index on ``(_FuzzNode, node_id)`` is created up-front so
        the per-edge MATCH lookups during the edge UNWIND are O(1) instead
        of O(N).
        """
        self.reset()

        # Index/constraint creation is best-effort: Memgraph uses a
        # different DDL syntax and may not support both forms. We try the
        # Neo4j 5.x form first, then fall back to the 4.x/Memgraph form,
        # and silently move on if neither sticks (at worst we lose the
        # index and load is slower).
        for ddl in (
            f"CREATE INDEX IF NOT EXISTS FOR (n:{self._UNIVERSAL_LABEL}) ON (n.node_id)",
            f"CREATE INDEX ON :{self._UNIVERSAL_LABEL}(node_id)",
        ):
            try:
                self.run_query(ddl)
                break
            except Exception:
                continue

        # ---- Node load (grouped by label combo) ----
        nodes_by_labels: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for node in graph.nodes.values():
            key = tuple(node.labels) if node.labels else ("Entity",)
            nodes_by_labels.setdefault(key, []).append(
                {
                    "node_id": node.node_id,
                    "properties": dict(node.properties),
                }
            )
        for labels, batch in nodes_by_labels.items():
            label_str = ":".join((*labels, self._UNIVERSAL_LABEL))
            self.run_query(
                f"UNWIND $rows AS row "
                f"CREATE (n:{label_str} {{node_id: row.node_id}}) "
                f"SET n += row.properties",
                {"rows": batch},
            )

        # ---- Edge load (grouped by edge type) ----
        edges_by_type: dict[str, list[dict[str, Any]]] = {}
        for edge in graph.edges:
            edges_by_type.setdefault(edge.edge_type, []).append(
                {
                    "source": edge.source,
                    "target": edge.target,
                    "properties": dict(edge.properties),
                }
            )
        for edge_type, batch in edges_by_type.items():
            self.run_query(
                f"UNWIND $rows AS row "
                f"MATCH (source:{self._UNIVERSAL_LABEL} {{node_id: row.source}}), "
                f"(target:{self._UNIVERSAL_LABEL} {{node_id: row.target}}) "
                f"CREATE (source)-[rel:{edge_type}]->(target) "
                f"SET rel += row.properties",
                {"rows": batch},
            )

    def export_graph(self) -> PropertyGraph:
        graph = PropertyGraph()

        node_records = self.run_query(
            "MATCH (n) RETURN n.node_id AS node_id, labels(n) AS labels, properties(n) AS props"
        )
        for record in node_records:
            properties = dict(record["props"])
            properties.pop("node_id", None)
            graph.add_node(
                str(record["node_id"]),
                labels=tuple(record["labels"]),
                properties=properties,
            )

        edge_records = self.run_query(
            "MATCH (source)-[rel]->(target) "
            "RETURN source.node_id AS source, target.node_id AS target, "
            "type(rel) AS edge_type, properties(rel) AS props"
        )
        for record in edge_records:
            graph.add_edge(
                str(record["source"]),
                str(record["target"]),
                str(record["edge_type"]),
                properties=dict(record["props"]),
            )

        return graph

    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        self.connect()
        parameters = dict(parameters or {})
        with self._driver.session(database=self._database) as session:
            result = session.run(query, parameters)
            if result.keys():
                return list(result)
            result.consume()
            return []

    def run_explain(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.connect()
        parameters = dict(parameters or {})
        explain_query = query if query.lstrip().upper().startswith("EXPLAIN") else f"EXPLAIN {query}"

        with self._driver.session(database=self._database) as session:
            result = session.run(explain_query, parameters)
            summary = result.consume()

        plan = getattr(summary, "plan", None)
        if plan is None:
            raise ValueError("Neo4j EXPLAIN did not return an execution plan.")

        return self._normalize_plan(plan)

    def _normalize_plan(self, plan: Any) -> dict[str, Any]:
        if isinstance(plan, str):
            loaded = json.loads(plan)
            if not isinstance(loaded, dict):
                raise TypeError("JSON execution plan must decode to an object.")
            return loaded

        if isinstance(plan, dict):
            return dict(plan)

        operator_type = getattr(plan, "operator_type", None)
        arguments = getattr(plan, "arguments", None)
        identifiers = getattr(plan, "identifiers", None)
        children = getattr(plan, "children", None)
        if operator_type is None and hasattr(plan, "get"):
            operator_type = plan.get("operatorType") or plan.get("operator_type")
            arguments = plan.get("arguments")
            identifiers = plan.get("identifiers")
            children = plan.get("children")

        normalized_children = [
            self._normalize_plan(child) for child in list(children or [])
        ]
        normalized: dict[str, Any] = {
            "operatorType": operator_type,
            "arguments": dict(arguments or {}),
            "identifiers": list(identifiers or []),
            "children": normalized_children,
        }
        return normalized
