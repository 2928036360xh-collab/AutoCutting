from __future__ import annotations

import re
from typing import Any, Mapping

from autocutting.adapters.base import GraphAdapter
from autocutting.graph_model import PropertyGraph


class NetworkXAdapter(GraphAdapter):
    def __init__(self, graph: Any | None = None) -> None:
        self._graph = graph

    @property
    def backend_name(self) -> str:
        return "networkx"

    @property
    def graph(self) -> Any:
        return self._graph

    def connect(self) -> None:
        if self._graph is None:
            import networkx as nx

            self._graph = nx.MultiDiGraph()

    def close(self) -> None:
        self._graph = None

    def reset(self) -> None:
        self.connect()
        self._graph.clear()

    def load_graph(self, graph: PropertyGraph) -> None:
        self.reset()
        for node in graph.nodes.values():
            self._graph.add_node(
                node.node_id,
                labels=node.labels,
                **node.properties,
            )
        for edge in graph.edges:
            self._graph.add_edge(
                edge.source,
                edge.target,
                key=edge.edge_type,
                edge_type=edge.edge_type,
                **edge.properties,
            )

    def export_graph(self) -> PropertyGraph:
        self.connect()
        graph = PropertyGraph()
        for node_id, attrs in self._graph.nodes(data=True):
            labels = tuple(attrs.get("labels", ()))
            properties = {k: v for k, v in attrs.items() if k != "labels"}
            graph.add_node(str(node_id), labels=labels, properties=properties)

        for source, target, edge_key, attrs in self._graph.edges(keys=True, data=True):
            edge_type = attrs.get("edge_type", str(edge_key))
            properties = {
                key: value
                for key, value in attrs.items()
                if key not in {"edge_type"}
            }
            graph.add_edge(str(source), str(target), edge_type, properties=properties)

        return graph

    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        self.connect()
        operation = query.strip().lower()
        if operation == "nodes":
            return list(self._graph.nodes(data=True))
        if operation == "edges":
            return list(self._graph.edges(keys=True, data=True))
        return self._run_cypher_subset(query, dict(parameters or {}))

    # --- Minimal Cypher subset interpreter -------------------------------------
    # Recognises the three query shapes emitted by CypherQueryBuilder:
    #   * MATCH path = (start)-[*1..5]->(finish) WHERE ... RETURN start,finish,path
    #   * MATCH (a)-[ab]->(b)-[bc]->(c)-[ca]->(a) WHERE ... RETURN a,b,c,...
    #   * MATCH (n) WHERE ... RETURN count/sum/avg/max ...
    # Anything else raises ValueError so callers fall back to a real backend.

    def _run_cypher_subset(
        self,
        query: str,
        parameters: dict[str, Any],
    ) -> list[dict[str, Any]]:
        text = " ".join(query.split())
        raw_lowered = text.lower()
        # Strip Neo4j-only optimizer prefix tokens of the form
        # `CYPHER key=value [key=value ...]` that the fuzz randomizer prepends
        # as plan hints. These tokens have no effect on result semantics, so
        # the in-process baseline must ignore them rather than fail to parse.
        # Remove repeatedly in case multiple prefixes are concatenated.
        while True:
            lowered_head = text.lower()
            if not lowered_head.startswith("cypher "):
                break
            # Find the start of the actual query keyword (MATCH / RETURN / ...).
            match_at = lowered_head.find("match ")
            return_at = lowered_head.find("return ")
            candidates = [pos for pos in (match_at, return_at) if pos > 0]
            if not candidates:
                break
            text = text[min(candidates):].strip()
        lowered = text.lower()

        if "gqs_lite_two_hop" in raw_lowered:
            return self._eval_gqs_lite_two_hop(parameters)
        if "gqs_lite_unwind_neighbors" in raw_lowered:
            return self._eval_gqs_lite_unwind_neighbors(parameters)
        if "match path = (start)-[*1..5]->(finish)" in lowered:
            return self._eval_multi_hop_path(text, parameters, max_hops=5)
        var_path_match = re.search(
            r"match\s+path\s*=\s*\(start\)-\[\*(\d+)\.\.(\d+)\]->\(finish\)",
            lowered,
        )
        if var_path_match:
            min_hops = int(var_path_match.group(1))
            max_hops = int(var_path_match.group(2))
            return self._eval_multi_hop_path(
                text, parameters, max_hops=max_hops, min_hops=min_hops
            )
        if lowered.startswith("match (s)-[]->(mid)-[]->(t)"):
            return self._eval_two_hop_path()
        if lowered.startswith("match ()-[r]->()") and "return count(r) as edge_count" in lowered:
            return [{"edge_count": self._graph.number_of_edges()}]
        if lowered.startswith("match (n)") and " as degree" in lowered and "return n.node_id as node_id" in lowered:
            return self._eval_node_degree()
        if lowered.startswith("match (a) optional match (a)-[]->(b)"):
            return self._eval_optional_partner()
        if lowered.startswith("match (n)-[]->(m) with n, collect(m.node_id) as partners"):
            return self._eval_unwind_collect()
        if lowered.startswith("match (n)-[]->(m) with n.node_id as s, m.node_id as t"):
            return self._eval_pipeline_pairs(lowered)
        if lowered.startswith("match (n) where exists"):
            return self._eval_exists_cycle()
        if lowered.startswith("match (n) optional match (n)-[r]->()"):
            return self._eval_degree_histogram()
        if "match (a)-[ab]->(b)-[bc]->(c)-[ca]->(a)" in lowered:
            return self._eval_triangle(text, parameters)
        prop_count = re.match(
            r"match\s+\(n\)\s+where\s+n\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(-?\d+)\s+return\s+count\(n\)\s+as\s+([A-Za-z_][A-Za-z0-9_]*)",
            lowered,
        )
        if prop_count:
            prop, raw_value, alias = prop_count.groups()
            value = int(raw_value)
            return [{alias: sum(1 for _, attrs in self._graph.nodes(data=True) if attrs.get(prop) == value)}]
        if lowered.startswith("match (n)") and "return count(distinct n)" in lowered:
            return self._eval_aggregate(text, parameters)
        raise ValueError(
            "NetworkXAdapter Cypher subset cannot interpret the query: " + query
        )

    def _node_in_range(self, node_id: Any, parameters: dict[str, Any]) -> bool:
        # The current query templates do not filter by subgraph_id (each block
        # is loaded in isolation, making the predicate redundant). When the
        # range parameters are absent every node is in scope. We keep the
        # range check for backward compatibility with any caller that still
        # passes subgraph_min/subgraph_max explicitly.
        if "subgraph_min" not in parameters or "subgraph_max" not in parameters:
            return True
        attrs = self._graph.nodes[node_id]
        property_name = "subgraph_id"
        if property_name not in attrs:
            return True
        value = attrs[property_name]
        return parameters["subgraph_min"] <= value <= parameters["subgraph_max"]

    def _eval_multi_hop_path(
        self,
        _text: str,
        parameters: dict[str, Any],
        *,
        max_hops: int = 5,
        min_hops: int = 1,
    ) -> list[dict[str, Any]]:
        import networkx as nx

        rows: list[dict[str, Any]] = []
        nodes = list(self._graph.nodes)
        for start in nodes:
            if not self._node_in_range(start, parameters):
                continue
            for finish in nodes:
                if start == finish or not self._node_in_range(finish, parameters):
                    continue
                try:
                    paths = nx.all_simple_paths(
                        self._graph, start, finish, cutoff=max_hops
                    )
                except nx.NodeNotFound:
                    continue
                for path in paths:
                    if len(path) - 1 < min_hops:
                        continue
                    if not all(self._node_in_range(node, parameters) for node in path):
                        continue
                    edges = [(path[i], path[i + 1]) for i in range(len(path) - 1)]
                    rows.append(
                        {
                            "start": start,
                            "finish": finish,
                            "path": list(path),
                            "path_edges": edges,
                        }
                    )
        return rows

    def _eval_triangle(
        self,
        _text: str,
        parameters: dict[str, Any],
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        adjacency: dict[Any, set[Any]] = {
            node: set(self._graph.successors(node)) for node in self._graph.nodes
        }
        in_range = [
            node for node in self._graph.nodes if self._node_in_range(node, parameters)
        ]
        order = {node: index for index, node in enumerate(in_range)}
        for a in in_range:
            for b in adjacency[a]:
                if b not in order or order[b] <= order[a]:
                    continue
                for c in adjacency[b]:
                    if c not in order or order[c] <= order[b]:
                        continue
                    if a not in adjacency[c]:
                        continue
                    rows.append({"a": a, "b": b, "c": c})
        return rows

    def _eval_aggregate(
        self,
        _text: str,
        parameters: dict[str, Any],
    ) -> list[dict[str, Any]]:
        in_range_nodes = [
            node for node in self._graph.nodes if self._node_in_range(node, parameters)
        ]
        # Mirror the Cypher template:
        #   OPTIONAL MATCH (n)-[r]->(m)
        #   WITH n, count(r) AS out_degree
        # i.e. count every outgoing edge whose source is in scope. The
        # destination is NOT filtered (the new template dropped the range
        # predicate on m), so we count all outgoing parallel edges.
        out_degrees: list[int] = []
        edge_count = 0
        for node in in_range_nodes:
            scoped_edges = sum(
                len(self._graph.get_edge_data(node, neighbour) or {})
                for neighbour in self._graph.successors(node)
            )
            out_degrees.append(scoped_edges)
            edge_count += scoped_edges
        if out_degrees:
            avg_out = edge_count / len(out_degrees)
            max_out = max(out_degrees)
        else:
            avg_out = 0.0
            max_out = 0
        return [
            {
                "node_count": len(in_range_nodes),
                "edge_count": edge_count,
                "avg_out_degree": avg_out,
                "max_out_degree": max_out,
            }
        ]

    def _eval_gqs_lite_two_hop(self, parameters: dict[str, Any]) -> list[dict[str, Any]]:
        source = parameters.get("source_id")
        mid = parameters.get("mid_id")
        target = parameters.get("target_id")
        if source not in self._graph or mid not in self._graph or target not in self._graph:
            return []
        left = len(self._graph.get_edge_data(source, mid) or {})
        right = len(self._graph.get_edge_data(mid, target) or {})
        return [
            {"s": source, "mid": mid, "t": target}
            for _ in range(left * right)
        ]

    def _eval_two_hop_path(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for s in self._graph.nodes:
            for mid in self._graph.successors(s):
                left = len(self._graph.get_edge_data(s, mid) or {})
                for t in self._graph.successors(mid):
                    if s == t:
                        continue
                    right = len(self._graph.get_edge_data(mid, t) or {})
                    for _ in range(left * right):
                        rows.append(
                            {
                                "s": s,
                                "mid": mid,
                                "t": t,
                                "path_edges": [(s, mid), (mid, t)],
                            }
                        )
        return rows

    def _eval_node_degree(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for node in self._graph.nodes:
            degree = self._graph.in_degree(node) + self._graph.out_degree(node)
            rows.append({"node_id": node, "degree": degree})
        return rows

    def _eval_optional_partner(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for anchor in self._graph.nodes:
            emitted = False
            for partner in self._graph.successors(anchor):
                for _ in self._graph.get_edge_data(anchor, partner) or {}:
                    rows.append({"anchor": anchor, "partner": partner})
                    emitted = True
            if not emitted:
                rows.append({"anchor": anchor, "partner": None})
        return rows

    def _eval_unwind_collect(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for source in self._graph.nodes:
            for target in self._graph.successors(source):
                for _ in self._graph.get_edge_data(source, target) or {}:
                    rows.append(
                        {
                            "s": source,
                            "t": target,
                            "path_edges": [(source, target)],
                        }
                    )
        return rows

    def _eval_pipeline_pairs(self, lowered: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for source in self._graph.nodes:
            for target in self._graph.successors(source):
                for _ in self._graph.get_edge_data(source, target) or {}:
                    rows.append({"s": source, "t": target})
        rows.sort(key=lambda row: (str(row["s"]), str(row["t"])))
        match = re.search(r"skip\s+(\d+)\s+limit\s+(\d+)", lowered)
        if match:
            skip = int(match.group(1))
            limit = int(match.group(2))
            return rows[skip : skip + limit]
        return rows

    def _eval_exists_cycle(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for node in self._graph.nodes:
            found = False
            for mid in self._graph.successors(node):
                if self._graph.has_edge(mid, node):
                    found = True
                    break
            if found:
                rows.append({"id": node})
        return rows

    def _eval_degree_histogram(self) -> list[dict[str, Any]]:
        counts: dict[int, int] = {}
        for node in self._graph.nodes:
            degree = self._graph.out_degree(node)
            counts[int(degree)] = counts.get(int(degree), 0) + 1
        return [{"degree": degree, "c": count} for degree, count in sorted(counts.items())]

    def _eval_gqs_lite_unwind_neighbors(
        self,
        parameters: dict[str, Any],
    ) -> list[dict[str, Any]]:
        source = parameters.get("source_id")
        if source not in self._graph:
            return []
        rows: list[dict[str, Any]] = []
        for target in sorted(self._graph.successors(source)):
            for _ in self._graph.get_edge_data(source, target) or {}:
                rows.append({"s": source, "t": target})
        return rows
