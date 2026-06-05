from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from autocutting.graph_model import PropertyGraph
from autocutting.query_builder.cypher_builder import CypherQuery


GENERATED_CYPHER_QUERY = "cypher_generated"

LOSSY_SAFE_SHAPES: frozenset[str] = frozenset(
    {
        "path",
        "two_hop_path",
        "edge_count",
        "node_degree",
        "optional_partner",
        "unwind_collect",
    }
)

SHAPE_TO_ORACLE_QUERY_TYPE: dict[str, str] = {
    "path": "path",
    "two_hop_path": "two_hop_pairs",
    "edge_count": "edge_count",
    "node_degree": "node_degree",
    "optional_partner": "optional_partner",
    "unwind_collect": "unwind_collect",
    "pipeline_pairs": "pipeline_skip_limit",
    "optional_degree": "optional_match",
    "exists_cycle": "exists_subquery",
    "degree_histogram": "degree_histogram",
}

_DEFAULT_SHAPES: tuple[str, ...] = (
    # Repeat lossy-safe shapes so default campaigns favour high-signal
    # single-backend partition checks while still sampling planner-heavy forms.
    "path",
    "path",
    "two_hop_path",
    "two_hop_path",
    "edge_count",
    "node_degree",
    "optional_partner",
    "unwind_collect",
    "pipeline_pairs",
    "optional_degree",
    "exists_cycle",
    "degree_histogram",
)


@dataclass(slots=True, frozen=True)
class GraphCypherSchema:
    labels: tuple[str, ...]
    relationship_types: tuple[str, ...]
    node_property_names: tuple[str, ...]
    edge_property_names: tuple[str, ...]
    node_ids: tuple[str, ...]
    edge_pairs: tuple[tuple[str, str], ...]


@dataclass(slots=True, frozen=True)
class GeneratedCypher:
    query: CypherQuery
    shape: str
    oracle_query_type: str
    lossy_safe: bool
    metadata: dict[str, Any]

    @property
    def text(self) -> str:
        return self.query.text

    @property
    def parameters(self) -> dict[str, Any]:
        return self.query.parameters


class CypherGenerator:
    """Schema-aware GDSmith/GSlicer-style Cypher generator.

    The generator intentionally keeps emitted Cypher inside a compact,
    cross-backend subset: all current adapters expose ``node_id`` and generic
    relationship expansion, while label/property visibility differs by backend
    (notably Kuzu's ``Entity/REL/payload`` loader). Schema still drives the
    random choices: shape, hop caps, predicates, skip/limit windows, and
    direction choices are sampled from the concrete graph.
    """

    def generate(
        self,
        graph: PropertyGraph,
        *,
        seed: int,
        shape: str | None = None,
        max_hops: int = 3,
        optimizer_hint: str | None = None,
    ) -> GeneratedCypher:
        schema = extract_graph_cypher_schema(graph)
        rng = random.Random(int(seed))
        selected_shape = shape or self.choose_shape(graph, rng)
        if selected_shape not in SHAPE_TO_ORACLE_QUERY_TYPE:
            selected_shape = "path"
        hop_cap = max(1, min(int(max_hops), self._shape_hop_cap(selected_shape)))
        builder = _GeneratedQueryBuilder(schema, rng, hop_cap)
        body = builder.build(selected_shape)
        text = self._with_hint(optimizer_hint, body)
        oracle_query_type = SHAPE_TO_ORACLE_QUERY_TYPE[selected_shape]
        return GeneratedCypher(
            query=CypherQuery(text=text, parameters={}),
            shape=selected_shape,
            oracle_query_type=oracle_query_type,
            lossy_safe=selected_shape in LOSSY_SAFE_SHAPES,
            metadata={
                "schema_labels": len(schema.labels),
                "schema_relationship_types": len(schema.relationship_types),
                "node_property_names": len(schema.node_property_names),
                "edge_property_names": len(schema.edge_property_names),
                "hop_cap": hop_cap,
            },
        )

    def choose_shape(self, graph: PropertyGraph, rng: random.Random) -> str:
        schema = extract_graph_cypher_schema(graph)
        shapes = list(_DEFAULT_SHAPES)
        if len(graph.edges) == 0:
            shapes = [
                "edge_count",
                "node_degree",
                "optional_partner",
                "degree_histogram",
                "optional_degree",
            ]
        elif len(schema.edge_pairs) < 2:
            shapes = [s for s in shapes if s != "two_hop_path"] or shapes
        return rng.choice(shapes)

    def _shape_hop_cap(self, shape: str) -> int:
        if shape in {"path", "pipeline_pairs", "unwind_collect"}:
            return 3
        if shape == "exists_cycle":
            return 2
        return 1

    def _with_hint(self, optimizer_hint: str | None, body: str) -> str:
        cleaned = (optimizer_hint or "").strip()
        return f"{cleaned}\n{body}" if cleaned else body


class _GeneratedQueryBuilder:
    def __init__(
        self,
        schema: GraphCypherSchema,
        rng: random.Random,
        max_hops: int,
    ) -> None:
        self.schema = schema
        self.rng = rng
        self.max_hops = max_hops

    def build(self, shape: str) -> str:
        return {
            "path": self._build_path,
            "two_hop_path": self._build_two_hop_path,
            "edge_count": self._build_edge_count,
            "node_degree": self._build_node_degree,
            "optional_partner": self._build_optional_partner,
            "unwind_collect": self._build_unwind_collect,
            "pipeline_pairs": self._build_pipeline_pairs,
            "optional_degree": self._build_optional_degree,
            "exists_cycle": self._build_exists_cycle,
            "degree_histogram": self._build_degree_histogram,
        }[shape]()

    def _build_path(self) -> str:
        min_hops = self.rng.randint(1, self.max_hops)
        max_hops = self.rng.randint(min_hops, self.max_hops)
        where = self._where_for_pair("start", "finish")
        return (
            f"MATCH path = (start)-[*{min_hops}..{max_hops}]->(finish)\n"
            f"{where}\n"
            "RETURN start.node_id AS start, finish.node_id AS finish, "
            "[i IN range(0, length(path) - 1) | "
            "[nodes(path)[i].node_id, nodes(path)[i + 1].node_id]] AS path_edges"
        )

    def _build_two_hop_path(self) -> str:
        where_terms = ["s.node_id <> t.node_id"]
        if self.rng.random() < 0.5:
            where_terms.append(self._node_id_predicate("s", "t"))
        where = " AND ".join(where_terms)
        return (
            "MATCH (s)-[]->(mid)-[]->(t)\n"
            f"WHERE {where}\n"
            "RETURN s.node_id AS s, mid.node_id AS mid, t.node_id AS t, "
            "[[s.node_id, mid.node_id], [mid.node_id, t.node_id]] AS path_edges"
        )

    def _build_edge_count(self) -> str:
        return "MATCH ()-[r]->()\nRETURN count(r) AS edge_count"

    def _build_node_degree(self) -> str:
        return "MATCH (n)\nRETURN n.node_id AS node_id, size((n)--()) AS degree"

    def _build_optional_partner(self) -> str:
        match = "OPTIONAL MATCH (a)-[]->(b)"
        return f"MATCH (a)\n{match}\nRETURN a.node_id AS anchor, b.node_id AS partner"

    def _build_unwind_collect(self) -> str:
        return (
            "MATCH (n)-[]->(m)\n"
            "WITH n, collect(m.node_id) AS partners\n"
            "UNWIND partners AS p\n"
            "RETURN n.node_id AS s, p AS t, [[n.node_id, p]] AS path_edges"
        )

    def _build_pipeline_pairs(self) -> str:
        skip = self.rng.randint(0, 5)
        limit = self.rng.randint(5, 25)
        return (
            "MATCH (n)-[]->(m)\n"
            "WITH n.node_id AS s, m.node_id AS t\n"
            f"ORDER BY s, t SKIP {skip} LIMIT {limit}\n"
            "RETURN s, t"
        )

    def _build_optional_degree(self) -> str:
        return (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[r]->(m)\n"
            "WITH n, count(r) AS out_degree\n"
            "RETURN count(DISTINCT n) AS node_count, "
            "sum(out_degree) AS edge_count, "
            "avg(out_degree) AS avg_out_degree, "
            "max(out_degree) AS max_out_degree"
        )

    def _build_exists_cycle(self) -> str:
        return (
            "MATCH (n)\n"
            "WHERE EXISTS { MATCH (n)-[]->()-[]->(n) }\n"
            "RETURN n.node_id AS id"
        )

    def _build_degree_histogram(self) -> str:
        return (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[r]->()\n"
            "WITH n, count(r) AS degree\n"
            "RETURN degree, count(n) AS c"
        )

    def _where_for_pair(self, left: str, right: str) -> str:
        terms = [f"{left}.node_id <> {right}.node_id"]
        if self.rng.random() < 0.7:
            terms.append(self._node_id_predicate(left, right))
        if self.schema.node_ids and self.rng.random() < 0.35:
            terms.append(self._node_id_literal_predicate(left))
        return "WHERE " + self._join_predicates(terms)

    def _node_id_predicate(self, left: str, right: str) -> str:
        op = self.rng.choice(("<", "<=", "<>", ">=", ">"))
        return f"{left}.node_id {op} {right}.node_id"

    def _node_id_literal_predicate(self, var: str) -> str:
        value = self.rng.choice(self.schema.node_ids)
        literal = _cypher_literal(value)
        op = self.rng.choice(("<>", "=", "<=", ">="))
        return f"{var}.node_id {op} {literal}"

    def _join_predicates(self, terms: list[str]) -> str:
        if not terms:
            return "true"
        out = terms[0]
        for term in terms[1:]:
            connector = self.rng.choice(("AND", "AND", "OR"))
            if self.rng.random() < 0.2:
                term = f"NOT ({term})"
            out = f"({out}) {connector} ({term})"
        return out


def extract_graph_cypher_schema(graph: PropertyGraph) -> GraphCypherSchema:
    labels: set[str] = set()
    rel_types: set[str] = set()
    node_props: set[str] = set()
    edge_props: set[str] = set()
    for node in graph.nodes.values():
        labels.update(str(label) for label in node.labels)
        node_props.update(str(key) for key in node.properties)
    for edge in graph.edges:
        rel_types.add(str(edge.edge_type))
        edge_props.update(str(key) for key in edge.properties)
    return GraphCypherSchema(
        labels=tuple(sorted(labels)),
        relationship_types=tuple(sorted(rel_types)),
        node_property_names=tuple(sorted(node_props)),
        edge_property_names=tuple(sorted(edge_props)),
        node_ids=tuple(sorted(str(node_id) for node_id in graph.nodes)),
        edge_pairs=tuple((edge.source, edge.target) for edge in graph.edges),
    )


def generated_query_metadata(
    graph: PropertyGraph,
    *,
    seed: int,
    shape: str | None = None,
    max_hops: int = 3,
) -> dict[str, Any]:
    generated = CypherGenerator().generate(
        graph,
        seed=seed,
        shape=shape,
        max_hops=max_hops,
    )
    return {
        "cypher_generator_seed": int(seed),
        "cypher_generator_shape": generated.shape,
        "cypher_oracle_query_type": generated.oracle_query_type,
        "cypher_lossy_safe": int(generated.lossy_safe),
        "max_hops": generated.metadata["hop_cap"],
    }


def resolve_generated_query_type(query_type: str, extra: Mapping[str, Any] | None) -> str:
    if query_type != GENERATED_CYPHER_QUERY:
        return query_type
    values = dict(extra or {})
    oracle_type = str(values.get("cypher_oracle_query_type") or "")
    return oracle_type or GENERATED_CYPHER_QUERY


def generated_query_is_lossy_safe(query_type: str, extra: Mapping[str, Any] | None) -> bool:
    if query_type != GENERATED_CYPHER_QUERY:
        return False
    value = dict(extra or {}).get("cypher_lossy_safe")
    return value in {1, True, "1", "true", "True", "yes"}


def _cypher_literal(value: Any) -> str:
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"
