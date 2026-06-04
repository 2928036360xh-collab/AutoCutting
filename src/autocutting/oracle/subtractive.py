"""Subtractive (Lossy-Cutting) oracle for graph queries.

All checks here are concrete instantiations of the GSlicer master invariant
("Finding Logic Bugs in Graph-processing Systems via Graph-cutting",
DOI 10.1145/3725300):

    res(G^(1), Q)  ⊕  res(G^(2), Q)   ⪯   F( res(G, Q),  E )

where E is the set of cutting edges, ⊕ is a merge operator, ⪯ is a
comparator, and F removes / accounts for patterns that touch any edge in E.

A query type is admitted to this oracle ONLY if we can write down a closed
form of (⊕, ⪯, F) and prove correctness. Per-query proofs:

* path  (MATCH p=(s)-[*1..k]->(t) WHERE all nodes ∈ chosen blocks)
    ⊕ = bag-union of result rows.
    ⪯ = '='.
    F  = drop rows whose path traverses any edge in E.
    Proof: a path lies inside G^(i) iff every node lies inside block i, iff
    every edge of the path is internal (no cut edge). Therefore the disjoint
    bag-union of per-block results equals res(G) minus exactly the rows that
    use ≥ 1 cut edge.

* triangle  (MATCH (a)-[]->(b)-[]->(c)-[]->(a))
    Same (⊕, ⪯, F) as path. A triangle lies inside G^(i) iff a,b,c are all
    in block i, iff none of the three induced edges (a,b),(b,c),(c,a) is a
    cut edge. We must detect cut-crossing triangles by inspecting these
    three edges (see _extract_path_edges).

* aggregate  (returns scalar tuple {node_count, edge_count, avg_out_degree,
  max_out_degree})
    Only the FIRST TWO fields admit a sound oracle:
      - node_count :  ⊕ = +,  F = identity,                    ⪯ = '='.
        Proof: blocks partition the node set; each node is counted exactly
        once across all blocks.
      - edge_count :  ⊕ = +,  F(x, E) = x - |E|,                ⪯ = '='.
        Proof: every edge is either internal to one block (counted by
        exactly one G^(i)) or a cut edge (counted by none). Hence
        edge_count(G) = sum_i edge_count(G^(i)) + |E|.
    `avg_out_degree` and `max_out_degree` have NO sound (⊕, ⪯, F) over E
    alone (avg's denominator changes per block; max requires per-node
    cross-block neighbour counts that are not in E). They are deliberately
    IGNORED, not checked. Reporting on them would be a harness bug, not a
    SUT bug (cf. neo4j_bugs/_oracle_unsound/REASON.md).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping


PathEdge = tuple[str, str]

# Query types whose results are scalar aggregates handled by
# `_verify_aggregate_scalars`, NOT by the row-set bag arithmetic.
_AGGREGATE_QUERY_TYPES = {
    "aggregate",
    "label_filter",
    "property_filter",
    "optional_match",
}

# Aggregate field -> (⊕ op, F adjustment given |E|). Fields not listed here
# are intentionally NOT checked because no sound oracle exists.
_AGGREGATE_SOUND_FIELDS: dict[str, str] = {
    "node_count": "identity",   # F = identity, sum equals full
    "distinct_node_count": "identity",
    "edge_count": "plus_cut",   # F = full - |E|, i.e. sum + |E| == full
    "edge_total": "plus_cut",
    "forward_edge_count": "plus_forward_cut",
}


@dataclass(slots=True)
class OracleViolation(Exception):
    query_type: str
    expected_g2: list[Any]
    actual_g2: list[Any]
    missing_results: list[Any] = field(default_factory=list)
    unexpected_results: list[Any] = field(default_factory=list)
    cut_filtered_results: list[Any] = field(default_factory=list)
    negative_balance_results: list[Any] = field(default_factory=list)
    cutting_edges: list[PathEdge] = field(default_factory=list)

    def __post_init__(self) -> None:
        details: list[str] = [f"Subtractive oracle mismatch for query_type={self.query_type!r}."]
        if self.missing_results:
            details.append(f"Missing results: {self.missing_results!r}")
        if self.unexpected_results:
            details.append(f"Unexpected results: {self.unexpected_results!r}")
        if self.cut_filtered_results:
            details.append(f"Cut-filtered results: {self.cut_filtered_results!r}")
        if self.negative_balance_results:
            details.append(
                f"Negative subtraction balance: {self.negative_balance_results!r}"
            )
        if self.cutting_edges:
            details.append(f"Cutting edges: {self.cutting_edges!r}")
        Exception.__init__(self, " ".join(details))


class SubtractiveOracle:
    _PATH_QUERY_TYPES = {"path", "paths", "shortest_path", "reachability", "var_path"}
    _EDGE_PAIR_QUERY_TYPES = {"union_in_out", "unwind_collect"}
    _TWO_HOP_QUERY_TYPES = {"two_hop_pairs", "apr_two_hop"}
    # Triangle results expose three edges via column triples; we treat them
    # like path queries when filtering cut-crossing rows.
    _TRIANGLE_QUERY_TYPES = {"triangle", "triangles"}

    def verify_k_way(
        self,
        full_result: Iterable[Any],
        block_results: list[Iterable[Any]],
        cutting_edges: Iterable[tuple[Any, Any]],
        query_type: str,
    ) -> None:
        """Verify the GSlicer invariant for k>=2 blocks.

        For row-set queries (path / triangle): res(G) == sum(res(Gi)) +
        cut-crossing rows. Implemented as a rolling subtraction reusing
        `verify`.

        For aggregate scalar queries: dispatch to `_verify_aggregate_scalars`
        which checks only fields with a proven (⊕, ⪯, F) decomposition.
        """
        materialised = [list(rows) for rows in block_results]
        if len(materialised) < 2:
            raise ValueError("verify_k_way requires at least 2 block results.")
        cutting = list(cutting_edges)
        if query_type.lower() in _AGGREGATE_QUERY_TYPES:
            self._verify_aggregate_scalars(
                full_result, materialised, cutting, query_type
            )
            return
        accumulated: list[Any] = list(materialised[0])
        for index in range(1, len(materialised) - 1):
            remaining: list[Any] = []
            for tail in materialised[index:]:
                remaining.extend(tail)
            self.verify(full_result, accumulated, remaining, cutting, query_type)
            accumulated.extend(materialised[index])
        self.verify(full_result, accumulated, materialised[-1], cutting, query_type)

    def verify(
        self,
        G_full_result: Iterable[Any],
        G1_result: Iterable[Any],
        G2_result: Iterable[Any],
        cutting_edges: Iterable[tuple[Any, Any]],
        query_type: str,
    ) -> None:
        if query_type.lower() in _AGGREGATE_QUERY_TYPES:
            self._verify_aggregate_scalars(
                G_full_result,
                [list(G1_result), list(G2_result)],
                list(cutting_edges),
                query_type,
            )
            return
        full_results = list(G_full_result)
        g1_results = list(G1_result)
        g2_results = list(G2_result)
        normalized_cutting_edges = sorted(
            {self._normalize_edge(edge) for edge in cutting_edges},
            key=lambda item: (item[0], item[1]),
        )

        full_counter = Counter(
            self._normalize_result(result, query_type) for result in full_results
        )
        g1_counter = Counter(
            self._normalize_result(result, query_type) for result in g1_results
        )

        cut_filtered_results = [
            result
            for result in full_results
            if self._result_crosses_cut(result, normalized_cutting_edges, query_type)
        ]
        cut_counter = Counter(
            self._normalize_result(result, query_type) for result in cut_filtered_results
        )
        actual_g2_counter = Counter(
            self._normalize_result(result, query_type) for result in g2_results
        )

        expected_g2_counter: Counter[Any] = Counter()
        negative_balance_results: list[Any] = []
        for normalized_result, full_count in full_counter.items():
            residual = full_count - g1_counter.get(normalized_result, 0) - cut_counter.get(
                normalized_result, 0
            )
            if residual < 0:
                negative_balance_results.extend([normalized_result] * abs(residual))
                residual = 0
            if residual > 0:
                expected_g2_counter[normalized_result] = residual

        if expected_g2_counter != actual_g2_counter or negative_balance_results:
            missing_results = self._expand_counter(expected_g2_counter - actual_g2_counter)
            unexpected_results = self._expand_counter(actual_g2_counter - expected_g2_counter)
            raise OracleViolation(
                query_type=query_type,
                expected_g2=self._expand_counter(expected_g2_counter),
                actual_g2=self._expand_counter(actual_g2_counter),
                missing_results=missing_results,
                unexpected_results=unexpected_results,
                cut_filtered_results=[
                    self._normalize_result(result, query_type)
                    for result in cut_filtered_results
                ],
                negative_balance_results=negative_balance_results,
                cutting_edges=normalized_cutting_edges,
            )

    # ------------------------------------------------------------------
    # Aggregate scalar oracle (sound subset only)
    # ------------------------------------------------------------------
    def _verify_aggregate_scalars(
        self,
        full_result: Iterable[Any],
        block_results: list[list[Any]],
        cutting_edges: list[tuple[Any, Any]],
        query_type: str,
    ) -> None:
        full_rows = list(full_result)
        if not full_rows:
            return
        full_row = self._as_aggregate_mapping(full_rows[0])
        if full_row is None:
            return
        block_rows: list[Mapping[str, Any]] = []
        for block in block_results:
            if not block:
                # Empty block result is treated as zeroed scalars.
                block_rows.append({})
                continue
            mapping = self._as_aggregate_mapping(block[0])
            if mapping is None:
                return
            block_rows.append(mapping)

        # |E| counted as undirected unique cutting edges, matching how the
        # builder filters edges via subgraph_id range predicates.
        cut_count = len({self._normalize_edge(edge) for edge in cutting_edges})

        for field_name, rule in _AGGREGATE_SOUND_FIELDS.items():
            if field_name not in full_row:
                continue
            try:
                full_value = float(full_row[field_name])
                block_values = [
                    float(row.get(field_name, 0)) for row in block_rows
                ]
            except (TypeError, ValueError):
                continue
            block_sum = sum(block_values)
            if rule == "identity":
                expected = full_value
            elif rule == "plus_cut":
                expected = full_value - cut_count
            elif rule == "plus_forward_cut":
                forward_cut_count = sum(
                    1
                    for edge in cutting_edges
                    if len(edge) >= 2 and str(edge[0]) < str(edge[1])
                )
                expected = full_value - forward_cut_count
            else:  # pragma: no cover - defensive
                continue
            # Allow tiny FP wobble (counts are exact ints in practice).
            if abs(block_sum - expected) > 1e-9:
                raise OracleViolation(
                    query_type=query_type,
                    expected_g2=[{field_name: expected, "_sum_blocks": block_sum}],
                    actual_g2=[{field_name: block_sum}],
                    missing_results=[
                        {
                            "field": field_name,
                            "rule": rule,
                            "full": full_value,
                            "sum_blocks": block_sum,
                            "cut_edges": cut_count,
                        }
                    ],
                    cutting_edges=sorted(
                        {self._normalize_edge(edge) for edge in cutting_edges},
                        key=lambda item: (item[0], item[1]),
                    ),
                )

    def _as_aggregate_mapping(self, row: Any) -> Mapping[str, Any] | None:
        if isinstance(row, Mapping):
            return row
        if isinstance(row, tuple) and row and all(
            isinstance(item, tuple) and len(item) == 2 for item in row
        ):
            return dict(row)
        return None

    def _result_crosses_cut(
        self,
        result: Any,
        cutting_edges: list[PathEdge],
        query_type: str,
    ) -> bool:
        if not cutting_edges:
            return False

        path_edges = self._extract_path_edges(result, query_type)
        if not path_edges:
            return False
        cut_edge_set = set(cutting_edges)
        return any(edge in cut_edge_set for edge in path_edges)

    def _extract_path_edges(self, result: Any, query_type: str) -> list[PathEdge]:
        if isinstance(result, Mapping):
            if "path_edges" in result:
                return [self._normalize_edge(edge) for edge in result["path_edges"]]
            if "path" in result:
                return self._path_value_to_edges(result["path"])
            if "edges" in result:
                return [self._normalize_edge(edge) for edge in result["edges"]]
            if query_type.lower() in self._TRIANGLE_QUERY_TYPES:
                triangle_edges = self._triangle_edges_from_mapping(result)
                if triangle_edges:
                    return triangle_edges
            if query_type.lower() in self._TWO_HOP_QUERY_TYPES:
                two_hop_edges = self._two_hop_edges_from_mapping(result)
                if two_hop_edges:
                    return two_hop_edges
            if query_type.lower() in self._EDGE_PAIR_QUERY_TYPES:
                edge_pair = self._edge_pair_from_mapping(result)
                if edge_pair:
                    return edge_pair

        for attr_name in ("path_edges", "path", "edges"):
            if hasattr(result, attr_name):
                return self._path_value_to_edges(getattr(result, attr_name))

        if isinstance(result, (list, tuple)):
            for item in result:
                candidate = self._path_value_to_edges(item)
                if candidate:
                    return candidate

        if query_type.lower() in self._PATH_QUERY_TYPES:
            raise TypeError(
                "Path-based query results must expose path information via 'path_edges', 'path', or 'edges'."
            )
        if query_type.lower() in self._TRIANGLE_QUERY_TYPES:
            raise TypeError(
                "Triangle query results must expose nodes via columns 'a','b','c'."
            )
        if query_type.lower() in self._TWO_HOP_QUERY_TYPES:
            raise TypeError(
                "Two-hop query results must expose columns 's','mid','t' or path_edges."
            )
        if query_type.lower() in self._EDGE_PAIR_QUERY_TYPES:
            raise TypeError(
                "Edge-pair query results must expose columns 's','t' or path_edges."
            )
        return []

    def _triangle_edges_from_mapping(self, row: Mapping[str, Any]) -> list[PathEdge]:
        """Derive the three triangle edges {(a,b),(b,c),(c,a)} from a row.

        The query builder emits triangle results as `RETURN a, b, c, ab, bc, ca`
        where a/b/c are node payloads. We don't trust the relationship cells
        because backends serialize them differently; we infer edges from the
        node identifiers, which is correct for a simple triangle.
        """
        if not all(key in row for key in ("a", "b", "c")):
            return []
        ids = [self._extract_node_identifier(row[key]) for key in ("a", "b", "c")]
        if any(node_id is None for node_id in ids):
            return []
        a, b, c = ids
        return [
            self._normalize_edge((a, b)),
            self._normalize_edge((b, c)),
            self._normalize_edge((c, a)),
        ]

    def _two_hop_edges_from_mapping(self, row: Mapping[str, Any]) -> list[PathEdge]:
        if not all(key in row for key in ("s", "mid", "t")):
            return []
        s = self._extract_node_identifier(row["s"])
        mid = self._extract_node_identifier(row["mid"])
        t = self._extract_node_identifier(row["t"])
        if s is None or mid is None or t is None:
            return []
        return [
            self._normalize_edge((s, mid)),
            self._normalize_edge((mid, t)),
        ]

    def _edge_pair_from_mapping(self, row: Mapping[str, Any]) -> list[PathEdge]:
        if not all(key in row for key in ("s", "t")):
            return []
        s = self._extract_node_identifier(row["s"])
        t = self._extract_node_identifier(row["t"])
        if s is None or t is None:
            return []
        return [self._normalize_edge((s, t))]

    def _path_value_to_edges(self, value: Any) -> list[PathEdge]:
        # Kuzu serializes path values as {"_nodes": [...], "_rels": [...]}.
        # Extract the ordered node sequence so cut-edge filtering works on the
        # same logical path as Neo4j/NetworkX list-shaped results.
        if isinstance(value, Mapping):
            nodes = value.get("_nodes") or value.get("nodes")
            if isinstance(nodes, (list, tuple)) and len(nodes) >= 2:
                node_ids: list[Any] = []
                for node in nodes:
                    node_id = self._extract_node_identifier(node)
                    if node_id is None:
                        return []
                    node_ids.append(node_id)
                return [
                    self._normalize_edge((node_ids[index], node_ids[index + 1]))
                    for index in range(len(node_ids) - 1)
                ]
            return []

        nodes_method = getattr(value, "nodes", None)
        if callable(nodes_method):
            try:
                nodes = nodes_method()
            except TypeError:
                nodes = None
            if isinstance(nodes, (list, tuple)) and len(nodes) >= 2:
                node_ids: list[Any] = []
                for node in nodes:
                    node_id = self._extract_node_identifier(node)
                    if node_id is None:
                        return []
                    node_ids.append(node_id)
                return [
                    self._normalize_edge((node_ids[index], node_ids[index + 1]))
                    for index in range(len(node_ids) - 1)
                ]

        if not isinstance(value, (list, tuple)) or not value:
            return []

        if all(self._is_edge_like(item) for item in value):
            return [self._normalize_edge(item) for item in value]

        if all(not isinstance(item, (list, tuple, Mapping)) for item in value) and len(value) >= 2:
            return [
                self._normalize_edge((value[index], value[index + 1]))
                for index in range(len(value) - 1)
            ]

        # Neo4j path serialization: [node, rel, node, rel, node, ...] where
        # nodes are Mappings (or normalized tuples of (key, value) pairs) and
        # relationships are strings or dicts. Pick out node identifiers at the
        # even indexes and pair consecutive nodes as edges.
        if len(value) >= 3 and len(value) % 2 == 1:
            node_ids: list[Any] = []
            for index in range(0, len(value), 2):
                node_id = self._extract_node_identifier(value[index])
                if node_id is None:
                    return []
                node_ids.append(node_id)
            return [
                self._normalize_edge((node_ids[index], node_ids[index + 1]))
                for index in range(len(node_ids) - 1)
            ]

        return []

    def _extract_node_identifier(self, node: Any) -> Any:
        if isinstance(node, Mapping):
            for key in ("node_id", "id", "identity"):
                if key in node:
                    return node[key]
            return None
        properties = getattr(node, "properties", None)
        if isinstance(properties, Mapping):
            for key in ("node_id", "id", "identity"):
                if key in properties:
                    return properties[key]
        if isinstance(node, tuple) and node and all(
            isinstance(item, tuple) and len(item) == 2 for item in node
        ):
            mapping = dict(node)
            for key in ("node_id", "id", "identity"):
                if key in mapping:
                    return mapping[key]
            return None
        # Plain scalar identifier (e.g. NetworkX adapter returns "n3" directly).
        if isinstance(node, (str, int)):
            return node
        return None

    def _is_edge_like(self, value: Any) -> bool:
        return isinstance(value, (list, tuple)) and len(value) >= 2

    def _normalize_result(self, result: Any, query_type: str | None = None) -> Any:
        qt = (query_type or "").lower()
        if (
            qt in self._PATH_QUERY_TYPES
            or qt in self._TRIANGLE_QUERY_TYPES
            or qt in self._EDGE_PAIR_QUERY_TYPES
            or qt in self._TWO_HOP_QUERY_TYPES
        ):
            # Backend row serialization is intentionally not part of the
            # subtractive invariant. Kuzu, Neo4j and NetworkX expose the same
            # path as different Python shapes, so compare logical rows.
            from autocutting.triage.canonicalizer import canonicalize_row

            return canonicalize_row(result, query_type or "")
        if isinstance(result, Mapping):
            return tuple(
                sorted((str(key), self._freeze(value)) for key, value in result.items())
            )
        return self._freeze(result)

    def _freeze(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return tuple(sorted((str(key), self._freeze(item)) for key, item in value.items()))
        if isinstance(value, (list, tuple)):
            return tuple(self._freeze(item) for item in value)
        if isinstance(value, set):
            return tuple(sorted(self._freeze(item) for item in value))
        # Some backends (FalkorDB, neo4j driver) return graph entity objects
        # (Node/Edge/Path) that are not hashable. Try to extract a stable
        # canonical form, falling back to repr() for anything still exotic.
        try:
            hash(value)
            return value
        except TypeError:
            properties = getattr(value, "properties", None)
            if isinstance(properties, Mapping):
                labels = getattr(value, "labels", None)
                identifier = getattr(value, "id", None)
                return (
                    "node" if labels is not None else "entity",
                    tuple(sorted(map(str, labels))) if labels is not None else (),
                    identifier,
                    self._freeze(dict(properties)),
                )
            return repr(value)

    def _normalize_edge(self, edge: tuple[Any, Any] | list[Any]) -> PathEdge:
        if len(edge) < 2:
            raise ValueError("Each cutting edge must contain at least two endpoints.")
        left = str(edge[0])
        right = str(edge[1])
        return (left, right) if left <= right else (right, left)

    def _expand_counter(self, counter: Counter[Any]) -> list[Any]:
        expanded: list[Any] = []
        for result, count in counter.items():
            expanded.extend([result] * count)
        return expanded
