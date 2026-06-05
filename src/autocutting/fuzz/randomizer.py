"""Random test-case generator for the fuzzing campaign.

Each :class:`FuzzCase` bundles a freshly generated graph plus the strategy /
query / hint choices that drive a single shot of the detect pipeline.

Graph generator widening (vs. v0): nodes carry 1..3 random labels drawn from
an 8-label pool and 5..10 random properties of mixed types (int, float, bool,
str). Edges carry 0..3 random properties. Default seed-size range is bumped
to (20, 80). This deliberately matches the GSlicer paper's data-side surface
(8 labels x ~30 properties per node) so the underlying engines see a richer
schema/value space.
"""

from __future__ import annotations

import random
import string
from dataclasses import dataclass, field
from typing import Sequence

from autocutting.fuzz.gqs_lite import GQS_LITE_QUERIES, enrich_case_extra
from autocutting.fuzz.multi_registry import EXPLOSIVE_PATH_TEMPLATES
from autocutting.graph_model import PropertyGraph
from autocutting.query_builder.cypher_generator import (
    GENERATED_CYPHER_QUERY,
    generated_query_metadata,
)


_DEFAULT_STRATEGIES: tuple[str, ...] = (
    "sparse",
    "degree-high",
    "degree-low",
    "clustering-high",
    "clustering-low",
    "node-betweenness-high",
    "node-betweenness-low",
    "edge-betweenness-high",
    "edge-betweenness-low",
    "k-way",
    # Structural partitioners complement the symmetric feature/polarity
    # strategies above with bridge, community, and spectral cut shapes.
    "anti-bridge",
    "community",
    "spectral",
)
_GENERATED_QUERY_WEIGHT: tuple[str, ...] = (GENERATED_CYPHER_QUERY,) * 80
_DEFAULT_QUERIES: tuple[str, ...] = (
    # Mainstream GDBMS fuzzing style: schema/structure-aware random Cypher
    # generation is the default surface. Repeated entries intentionally make
    # generated query families dominate, while fixed templates remain as
    # targeted oracle/regression lanes.
    *_GENERATED_QUERY_WEIGHT,
    "path",
    "triangle",
    "aggregate",
    "var_path",
    # GSlicer-style extended templates (GDBMS-only; networkx is filtered
    # out of the per-round backend pool when one of these rolls).
    "label_filter",
    "property_filter",
    "optional_match",
    "undirected_path",
    "triangle_count",
    "distinct_neighbors",
    "pattern_count",
    "with_order_limit",
    "negation",
    # GDsmith / GraphGenie style complex templates: multi-row pair /
    # group-by aggregates, UNION semantics, zero-length variable paths,
    # CASE branching and coalesce-NULL handling. These produce richer
    # row sets than the scalar count(*) templates above so the diff
    # has more surface to disagree on.
    "two_hop_pairs",
    "apr_two_hop",
    "union_in_out",
    "var_len_zero",
    "length_distribution",
    "degree_histogram",
    "with_order_limit_rows",
    "case_classification",
    "coalesce_pairs",
    # GQS-lite templates choose concrete graph elements first, synthesize
    # parameterized Cypher around them, then compare backend rows with an
    # in-memory expected result oracle.
    "gqs_lite_two_hop",
    "gqs_lite_unwind_neighbors",
    # GraphGenie-style sub-query / pipeline / pattern-comprehension forms
    # — exercise CALL{}/EXISTS{} sub-query planners, UNWIND-COLLECT
    # round-trips, ORDER BY+SKIP+LIMIT pipelines, and named-path metric
    # invariants (length(p) vs size(nodes(p))).
    "call_subquery",
    "exists_subquery",
    "unwind_collect",
    "pipeline_skip_limit",
    "named_path_metrics",
    "pattern_comprehension",
    "list_predicate_path",
    "nested_call_union",
    # GDS / graph-algorithm templates — only Neo4j (GDS plugin) and
    # Memgraph (MAGE) support these; Kuzu is filtered out by
    # `_QUERY_BACKEND_COMPAT` in `multi_campaign.py`.
    "gds_wcc",
    "gds_pagerank",
    # GSlicer-paper template parity. The latter three use partition oracle
    # (single-backend, ε-absolute on disconnected WCC subgraphs) instead
    # of cross-backend differential. See `differential/partition_oracle.py`
    # and `_QUERY_ORACLE_MODE` in `multi_campaign.py`. We deliberately
    # exclude `gds_harmonic_centrality` because GDS normalises it by
    # (N-1) and the per-node value therefore depends on subgraph size
    # rather than just the local connectivity.
    "gds_triangle_count",
    "gds_scc",
    "gds_kcore",
)
_DEFAULT_TOPOLOGIES: tuple[str, ...] = (
    "barabasi_albert",
    "erdos_renyi",
    "watts_strogatz",
    "random_regular",
    "powerlaw_cluster",
    "chain",
    # Boundary-seed family — small fixed structures that exercise
    # partition edge-cases the random generators rarely produce.
    "empty",
    "self_loop",
    "parallel_edges",
    "bridge",
    "bowtie",
    "triangle_cross_cut",
    "high_hub",
)
# Boundary topologies use a fixed intrinsic structure independent of the
# requested ``size``. Listed here so ``_generate_graph`` can skip the
# topology-parameter pre-rolls and ``_build_graph_from_extra`` can route
# directly to the boundary constructor.
_BOUNDARY_TOPOLOGIES: frozenset[str] = frozenset(
    {
        "empty",
        "self_loop",
        "parallel_edges",
        "bridge",
        "bowtie",
        "triangle_cross_cut",
        "high_hub",
    }
)
# Hints accepted by both Neo4j and Memgraph (Memgraph silently ignores unknown
# CYPHER prefixes, so they are safe to fuzz across backends).
# Pruned to options supported by Neo4j 5.x Community edition WITHOUT
# emitting WARNING notifications:
#   * `runtime=interpreted` / `expressionEngine=interpreted` are deprecated
#     in 5.x and replaced by slotted/compiled.
#   * `runtime=pipelined` is Enterprise-only — Community silently downgrades
#     to slotted with an UNSUPPORTED warning per query.
# Keeping only the widely-supported `slotted` runtime plus the empty hint so
# the fuzz log stays clean. Add more here once the SUT under test supports
# them.
_DEFAULT_HINTS: tuple[str, ...] = (
    "",
    "CYPHER runtime=slotted",
    "CYPHER planner=cost",
    "CYPHER planner=idp",
    "CYPHER connectComponentsPlanner=greedy",
    "CYPHER connectComponentsPlanner=idp",
    "CYPHER updateStrategy=eager",
    "CYPHER operatorEngine=interpreted",
)

_LABEL_POOL: tuple[str, ...] = (
    "Entity",
    "User",
    "Resource",
    "Action",
    "Tag",
    "Group",
    "Event",
    "Asset",
)
_REL_POOL: tuple[str, ...] = (
    "REL",
    "LINKS",
    "OWNS",
    "TARGETS",
    "FOLLOWS",
    "TRIGGERS",
    "CONTAINS",
    "RELATES_TO",
)
_PROP_NAME_POOL: tuple[str, ...] = (
    "weight",
    "score",
    "rank",
    "flag",
    "title",
    "category",
    "cost",
    "ratio",
    "version",
    "level",
    "tag",
    "active",
)
# Use ~int63 (avoid full int64 to dodge backend-specific overflow on signed
# 64-bit integer parsing while still spanning a very wide range).
_INT_LO = -(2 ** 62)
_INT_HI = (2 ** 62) - 1
_RICH_INT_BOUNDARIES: tuple[int, ...] = (
    -1,
    0,
    1,
    (2 ** 31) - 1,
    -(2 ** 31),
    (2 ** 53) - 1,
)
_RICH_FLOAT_BOUNDARIES: tuple[float, ...] = (
    0.0,
    -0.0,
    1e-9,
    -1e-9,
    1e9,
    -1e9,
)
_RICH_REPEATED_VALUES: tuple[object, ...] = (None, "", 0, 1, -1, True, False)
_SCHEMA_MODES: tuple[str, ...] = (
    "uniform",
    "label_skew",
    "property_sparse",
    "property_dense",
    "null_heavy",
)
_EDGE_MODES: tuple[str, ...] = (
    "as_generated",
    "random_flip",
    "bidirectional_sample",
)
PATH_TEMPLATE_SEED_CAP: int = 120
PATH_TEMPLATE_HOP_CAP: int = 3


@dataclass(slots=True)
class FuzzCase:
    case_id: str
    graph: PropertyGraph
    topology: str
    seed_size: int
    strategy: str
    blocks: int
    query: str
    hint: str
    rng_seed: int
    extra: dict[str, int | float | str] = field(default_factory=dict)


class FuzzRandomizer:
    """Generate randomized fuzz cases.

    The generator is deterministic given ``master_seed`` so a campaign can be
    replayed by passing the same seed; individual cases also expose their own
    ``rng_seed`` for minimal reproduction.
    """

    def __init__(
        self,
        *,
        master_seed: int = 0,
        seed_size_range: tuple[int, int] = (50, 600),
        block_range: tuple[int, int] = (2, 5),
        strategies: Sequence[str] = _DEFAULT_STRATEGIES,
        queries: Sequence[str] = _DEFAULT_QUERIES,
        topologies: Sequence[str] = _DEFAULT_TOPOLOGIES,
        hints: Sequence[str] = _DEFAULT_HINTS,
        value_profile: str = "classic",
        small_case_rate: float = 0.20,
    ) -> None:
        if seed_size_range[0] < 3 or seed_size_range[0] > seed_size_range[1]:
            raise ValueError("seed_size_range must satisfy 3 <= min <= max.")
        if block_range[0] < 2 or block_range[0] > block_range[1]:
            raise ValueError("block_range must satisfy 2 <= min <= max.")
        if not strategies or not queries or not topologies:
            raise ValueError("strategies / queries / topologies must be non-empty.")
        if value_profile not in {"classic", "rich"}:
            raise ValueError("value_profile must be 'classic' or 'rich'.")
        if not 0.0 <= small_case_rate <= 1.0:
            raise ValueError("small_case_rate must be in [0.0, 1.0].")

        self._master = random.Random(master_seed)
        self._seed_size_range = seed_size_range
        self._block_range = block_range
        self._strategies = tuple(strategies)
        self._queries = tuple(queries)
        self._topologies = tuple(topologies)
        self._hints = tuple(hints)
        self._value_profile = value_profile
        self._small_case_rate = float(small_case_rate)
        self._counter = 0

    def next_case(self) -> FuzzCase:
        self._counter += 1
        rng_seed = self._master.randrange(1, 2**31 - 1)
        rng = random.Random(rng_seed)

        query = rng.choice(self._queries)
        topology = rng.choice(self._topologies)
        seed_low, seed_high = self._seed_size_range
        if query in EXPLOSIVE_PATH_TEMPLATES:
            seed_high = min(seed_high, PATH_TEMPLATE_SEED_CAP)
            seed_low = min(seed_low, seed_high)
        if self._small_case_rate > 0.0 and rng.random() < self._small_case_rate:
            seed_low = 3
            seed_high = min(seed_high, 12)
        seed_size = rng.randint(seed_low, seed_high)
        strategy = rng.choice(self._strategies)
        blocks = rng.randint(*self._block_range)
        hint = rng.choice(self._hints)

        graph, extra = self._generate_graph(topology, seed_size, rng)
        if query == GENERATED_CYPHER_QUERY:
            cypher_seed = rng.randrange(1, 2**31 - 1)
            extra.update(
                generated_query_metadata(
                    graph,
                    seed=cypher_seed,
                    max_hops=PATH_TEMPLATE_HOP_CAP,
                )
            )
        if query in GQS_LITE_QUERIES:
            enrich_case_extra(graph, query, rng, extra)
        extra["small_case"] = int(seed_size <= 12)
        # Scale variable-length hop caps inversely with seed size so large
        # graphs do not blow up the path enumerator. Empirical thresholds:
        #  n <= 60  → original wide range
        #  n <= 200 → at most 4 hops
        #  n <= 500 → at most 3 hops
        #  n  > 500 → at most 2 hops
        def _hop_cap(default_hi: int) -> int:
            if seed_size <= 60:
                return default_hi
            if seed_size <= 200:
                return min(default_hi, 4)
            if seed_size <= 500:
                return min(default_hi, 3)
            return min(default_hi, 2)

        if query == "path":
            extra["max_hops"] = rng.randint(2, _hop_cap(PATH_TEMPLATE_HOP_CAP))
        elif query == "var_path":
            extra["max_hops"] = rng.randint(2, _hop_cap(PATH_TEMPLATE_HOP_CAP))
        elif query == "undirected_path":
            extra["max_hops"] = rng.randint(2, _hop_cap(PATH_TEMPLATE_HOP_CAP))
        elif query == "var_len_zero":
            extra["max_hops"] = rng.randint(1, _hop_cap(3))
        elif query == "length_distribution":
            extra["max_hops"] = rng.randint(2, _hop_cap(PATH_TEMPLATE_HOP_CAP))
        elif query == "named_path_metrics":
            extra["max_hops"] = rng.randint(2, _hop_cap(PATH_TEMPLATE_HOP_CAP))
        elif query == "list_predicate_path":
            extra["max_hops"] = rng.randint(1, _hop_cap(PATH_TEMPLATE_HOP_CAP))
        elif query == "pipeline_skip_limit":
            extra["skip"] = rng.randint(0, 10)
            extra["limit"] = rng.randint(5, 30)

        return FuzzCase(
            case_id=f"case-{self._counter:06d}-{rng_seed:08x}",
            graph=graph,
            topology=topology,
            seed_size=seed_size,
            strategy=strategy,
            blocks=blocks,
            query=query,
            hint=hint,
            rng_seed=rng_seed,
            extra=extra,
        )

    @classmethod
    def regenerate_graph(
        cls,
        case_payload: dict,
    ) -> PropertyGraph:
        """Deterministically rebuild a graph from a persisted case payload.

        Uses ``extra.nx_seed`` and the recorded topology parameters so the
        generated structure is identical to the original run. Labels and
        edge types are reseeded from ``rng_seed`` (their exact values are
        irrelevant for replay/shrinking, only the topology matters).
        """
        topology = case_payload["topology"]
        size = int(case_payload["seed_size"])
        extra = dict(case_payload.get("extra") or {})
        rng = random.Random(int(case_payload["rng_seed"]))
        return cls._build_graph_from_extra(topology, size, extra, rng)

    @classmethod
    def build_graph_subset(
        cls,
        case_payload: dict,
        keep_node_ids: set[str],
    ) -> PropertyGraph:
        """Reconstruct the case graph but keep only ``keep_node_ids``."""
        graph = cls.regenerate_graph(case_payload)
        subset = PropertyGraph()
        for node_id, node in graph.nodes.items():
            if node_id in keep_node_ids:
                subset.add_node(
                    node_id, labels=node.labels, properties=dict(node.properties)
                )
        for edge in graph.edges:
            if edge.source in keep_node_ids and edge.target in keep_node_ids:
                subset.add_edge(
                    edge.source,
                    edge.target,
                    edge.edge_type,
                    properties=dict(edge.properties),
                )
        return subset

    def _generate_graph(
        self,
        topology: str,
        size: int,
        rng: random.Random,
    ) -> tuple[PropertyGraph, dict[str, int | float | str]]:
        nx_seed = rng.randrange(1, 2**31 - 1)
        graph_seed = rng.randrange(1, 2**31 - 1)
        schema_mode = rng.choice(_SCHEMA_MODES)
        edge_mode = rng.choice(_EDGE_MODES)
        extra: dict[str, int | float | str] = {
            "nx_seed": nx_seed,
            "graph_seed": graph_seed,
            "value_profile": self._value_profile,
            "schema_mode": schema_mode,
            "edge_mode": edge_mode,
            "parallel_edge_rate": round(
                rng.uniform(0.0, 0.16 if self._value_profile == "rich" else 0.08),
                3,
            ),
            "self_loop_rate": round(
                rng.uniform(0.0, 0.04 if self._value_profile == "rich" else 0.02),
                3,
            ),
        }
        # Pre-roll topology parameters with the case rng so subsequent label /
        # edge-type rolls stay aligned with what next_case() produced.
        if topology in _BOUNDARY_TOPOLOGIES:
            return (
                type(self)._build_graph_from_extra(
                    topology, size, extra, random.Random(graph_seed)
                ),
                extra,
            )
        if topology == "barabasi_albert":
            extra["m"] = max(1, min(size - 1, rng.randint(1, max(1, size // 3))))
        elif topology == "erdos_renyi":
            extra["p"] = round(rng.uniform(0.1, 0.4), 3)
        elif topology == "watts_strogatz":
            k = max(2, min(size - 1, rng.choice([2, 4, 6])))
            if k % 2 == 1:
                k += 1
            extra["k"] = k
            extra["p"] = round(rng.uniform(0.05, 0.5), 3)
        elif topology == "random_regular":
            d = rng.choice([2, 3, 4])
            if (d * size) % 2 == 1:
                d = max(2, d - 1)
            extra["d"] = min(d, size - 1)
        elif topology == "powerlaw_cluster":
            extra["m"] = max(1, min(size - 1, rng.randint(1, max(1, size // 4))))
            extra["p"] = round(rng.uniform(0.1, 0.5), 3)
        elif topology == "chain":
            pass
        else:
            raise ValueError(f"Unknown topology: {topology!r}")
        return (
            type(self)._build_graph_from_extra(
                topology, size, extra, random.Random(graph_seed)
            ),
            extra,
        )

    @staticmethod
    def _build_graph_from_extra(
        topology: str,
        size: int,
        extra: dict,
        rng: random.Random,
    ) -> PropertyGraph:
        import networkx as nx

        nx_seed = int(extra["nx_seed"])
        graph_seed = extra.get("graph_seed")
        if graph_seed is not None:
            try:
                rng = random.Random(int(graph_seed))
            except (TypeError, ValueError):
                pass
        if topology == "barabasi_albert":
            nx_graph = nx.barabasi_albert_graph(size, int(extra["m"]), seed=nx_seed)
        elif topology == "erdos_renyi":
            nx_graph = nx.erdos_renyi_graph(
                size, float(extra["p"]), seed=nx_seed, directed=False
            )
        elif topology == "watts_strogatz":
            nx_graph = nx.watts_strogatz_graph(
                size, int(extra["k"]), float(extra["p"]), seed=nx_seed
            )
        elif topology == "random_regular":
            nx_graph = nx.random_regular_graph(int(extra["d"]), size, seed=nx_seed)
        elif topology == "powerlaw_cluster":
            nx_graph = nx.powerlaw_cluster_graph(
                size, int(extra["m"]), float(extra["p"]), seed=nx_seed
            )
        elif topology == "chain":
            nx_graph = nx.path_graph(size)
        elif topology in _BOUNDARY_TOPOLOGIES:
            return _build_boundary_graph(topology, rng, extra)
        else:
            raise ValueError(f"Unknown topology: {topology!r}")

        value_profile = str(extra.get("value_profile", "classic"))
        if value_profile not in {"classic", "rich"}:
            value_profile = "classic"
        schema_mode = str(extra.get("schema_mode", "uniform"))
        if schema_mode not in _SCHEMA_MODES:
            schema_mode = "uniform"
        edge_mode = str(extra.get("edge_mode", "as_generated"))
        if edge_mode not in _EDGE_MODES:
            edge_mode = "as_generated"
        try:
            parallel_edge_rate = max(0.0, min(0.25, float(extra.get("parallel_edge_rate", 0.0))))
        except (TypeError, ValueError):
            parallel_edge_rate = 0.0
        try:
            self_loop_rate = max(0.0, min(0.08, float(extra.get("self_loop_rate", 0.0))))
        except (TypeError, ValueError):
            self_loop_rate = 0.0
        graph = PropertyGraph()
        for node_id in nx_graph.nodes:
            graph.add_node(
                f"n{node_id}",
                labels=_random_labels(rng, schema_mode=schema_mode),
                properties=_random_properties(
                    rng,
                    count=_random_property_count(
                        rng,
                        value_profile=value_profile,
                        schema_mode=schema_mode,
                        edge=False,
                    ),
                    value_profile=value_profile,
                    schema_mode=schema_mode,
                ),
            )
        for source, target in nx_graph.edges:
            src, dst = f"n{source}", f"n{target}"
            if edge_mode in {"random_flip", "bidirectional_sample"} and rng.random() < 0.5:
                src, dst = dst, src
            _add_random_edge(
                graph,
                src,
                dst,
                rng,
                value_profile=value_profile,
                schema_mode=schema_mode,
            )
            if edge_mode == "bidirectional_sample" and rng.random() < 0.30:
                _add_random_edge(
                    graph,
                    dst,
                    src,
                    rng,
                    value_profile=value_profile,
                    schema_mode=schema_mode,
                )
            extra_copies = int(rng.random() < parallel_edge_rate) + int(
                rng.random() < parallel_edge_rate * 0.35
            )
            for _ in range(extra_copies):
                _add_random_edge(
                    graph,
                    src,
                    dst,
                    rng,
                    value_profile=value_profile,
                    schema_mode=schema_mode,
                )
        for node_id in list(graph.nodes):
            if rng.random() < self_loop_rate:
                _add_random_edge(
                    graph,
                    node_id,
                    node_id,
                    rng,
                    value_profile=value_profile,
                    schema_mode=schema_mode,
                )
        return graph


def _random_labels(
    rng: random.Random,
    *,
    schema_mode: str = "uniform",
) -> tuple[str, ...]:
    if schema_mode == "label_skew":
        labels = ["Entity"]
        if rng.random() < 0.45:
            labels.append(rng.choice(_LABEL_POOL[1:]))
        if rng.random() < 0.15:
            candidate = rng.choice(_LABEL_POOL[1:])
            if candidate not in labels:
                labels.append(candidate)
        return tuple(labels)
    label_count = rng.randint(1, 3)
    return tuple(rng.sample(_LABEL_POOL, k=label_count))


def _random_property_count(
    rng: random.Random,
    *,
    value_profile: str,
    schema_mode: str,
    edge: bool,
) -> int:
    if edge:
        if schema_mode == "property_dense":
            return rng.randint(2, 5 if value_profile == "rich" else 3)
        if schema_mode in {"property_sparse", "null_heavy"}:
            return rng.randint(0, 1)
        return rng.randint(0, 4 if value_profile == "rich" else 3)
    if value_profile != "rich":
        return rng.randint(5, 10)
    if schema_mode == "property_sparse":
        return rng.randint(0, 4)
    if schema_mode == "property_dense":
        return rng.randint(8, 12)
    if schema_mode == "null_heavy":
        return rng.randint(1, 10)
    return rng.randint(0, 12)


def _random_properties(
    rng: random.Random,
    *,
    count: int,
    value_profile: str = "classic",
    schema_mode: str = "uniform",
) -> dict[str, object]:
    """Generate ``count`` random property entries with mixed value types.

    Names are sampled WITHOUT replacement from ``_PROP_NAME_POOL`` so a node
    never has duplicate keys. Property values span int/float/bool/str so the
    SUT exercises type-coercion and value-range edge cases (per GSlicer-style
    schema fuzzing).
    """
    if count <= 0:
        return {}
    name_count = min(count, len(_PROP_NAME_POOL))
    names = rng.sample(_PROP_NAME_POOL, k=name_count)
    props: dict[str, object] = {}
    for name in names:
        if value_profile == "rich":
            props[name] = _random_rich_value(rng, schema_mode=schema_mode)
            continue
        kind = rng.choice(("int", "float", "bool", "str"))
        if kind == "int":
            props[name] = rng.randint(_INT_LO, _INT_HI)
        elif kind == "float":
            # Span small and large magnitudes; avoid inf/nan.
            props[name] = round(rng.uniform(-1e6, 1e6), 6)
        elif kind == "bool":
            props[name] = rng.choice((True, False))
        else:  # str
            length = rng.randint(1, 12)
            alphabet = string.ascii_letters + string.digits
            props[name] = "".join(rng.choices(alphabet, k=length))
    return props


def _random_rich_value(
    rng: random.Random,
    *,
    schema_mode: str = "uniform",
) -> object:
    kinds = [
        "int_boundary",
        "float_boundary",
        "none",
        "empty_str",
        "repeated",
        "int",
        "float",
        "bool",
        "str",
    ]
    if schema_mode == "null_heavy":
        kinds.extend(["none", "none", "repeated"])
    kind = rng.choice(tuple(kinds))
    if kind == "int_boundary":
        return rng.choice(_RICH_INT_BOUNDARIES)
    if kind == "float_boundary":
        return rng.choice(_RICH_FLOAT_BOUNDARIES)
    if kind == "none":
        return None
    if kind == "empty_str":
        return ""
    if kind == "repeated":
        return rng.choice(_RICH_REPEATED_VALUES)
    if kind == "int":
        return rng.randint(_INT_LO, _INT_HI)
    if kind == "float":
        return round(rng.uniform(-1e9, 1e9), 9)
    if kind == "bool":
        return rng.choice((True, False))
    length = rng.randint(0, 24)
    alphabet = string.ascii_letters + string.digits + "_-"
    return "".join(rng.choices(alphabet, k=length))


def _build_boundary_graph(
    topology: str,
    rng: random.Random,
    extra: dict,
) -> "PropertyGraph":
    """Construct a boundary-seed graph with fixed intrinsic structure.

    These graphs deliberately exercise partition edge-cases:
      * empty            — zero edges, isolated nodes (single block)
      * self_loop        — a single node with a (n)-[r]->(n) edge
      * parallel_edges   — two nodes connected by multiple distinct edges
      * bridge           — two triangles joined by a single cut-vulnerable edge
      * bowtie           — two triangles sharing exactly one center node
      * triangle_cross_cut — a triangle where every edge crosses a cut
      * high_hub         — a star: one central node, many leaves
    Labels/properties are still randomized so downstream value comparisons
    behave normally.
    """
    value_profile = str(extra.get("value_profile", "classic"))
    if value_profile not in {"classic", "rich"}:
        value_profile = "classic"
    schema_mode = str(extra.get("schema_mode", "uniform"))
    if schema_mode not in _SCHEMA_MODES:
        schema_mode = "uniform"
    graph = PropertyGraph()

    def _add_node(node_id: str) -> None:
        graph.add_node(
            node_id,
            labels=_random_labels(rng, schema_mode=schema_mode),
            properties=_random_properties(
                rng,
                count=_random_property_count(
                    rng,
                    value_profile=value_profile,
                    schema_mode=schema_mode,
                    edge=False,
                ),
                value_profile=value_profile,
                schema_mode=schema_mode,
            ),
        )

    def _add_edge(src: str, dst: str) -> None:
        _add_random_edge(
            graph,
            src,
            dst,
            rng,
            value_profile=value_profile,
            schema_mode=schema_mode,
        )

    if topology == "empty":
        for i in range(3):
            _add_node(f"n{i}")
    elif topology == "self_loop":
        _add_node("n0")
        _add_edge("n0", "n0")
    elif topology == "parallel_edges":
        _add_node("n0")
        _add_node("n1")
        for _ in range(3):
            _add_edge("n0", "n1")
    elif topology == "bridge":
        for i in range(6):
            _add_node(f"n{i}")
        # Left triangle 0-1-2, right triangle 3-4-5, bridge 2-3.
        for a, b in [(0, 1), (1, 2), (0, 2), (3, 4), (4, 5), (3, 5), (2, 3)]:
            _add_edge(f"n{a}", f"n{b}")
    elif topology == "bowtie":
        for i in range(5):
            _add_node(f"n{i}")
        # Shared center n0, triangles {0,1,2} and {0,3,4}.
        for a, b in [(0, 1), (1, 2), (0, 2), (0, 3), (3, 4), (0, 4)]:
            _add_edge(f"n{a}", f"n{b}")
    elif topology == "triangle_cross_cut":
        # Three nodes, complete triangle; partitioner is expected to place
        # all three in different blocks so every edge is a cut edge.
        for i in range(3):
            _add_node(f"n{i}")
        for a, b in [(0, 1), (1, 2), (0, 2)]:
            _add_edge(f"n{a}", f"n{b}")
    elif topology == "high_hub":
        hub_size = max(6, int(extra.get("nx_seed", 6)) % 20 + 6)
        _add_node("n0")
        for i in range(1, hub_size):
            _add_node(f"n{i}")
            _add_edge("n0", f"n{i}")
    else:
        raise ValueError(f"Unknown boundary topology: {topology!r}")
    return graph


def _add_random_edge(
    graph: PropertyGraph,
    src: str,
    dst: str,
    rng: random.Random,
    *,
    value_profile: str,
    schema_mode: str,
) -> None:
    graph.add_edge(
        src,
        dst,
        rng.choice(_REL_POOL),
        properties=_random_properties(
            rng,
            count=_random_property_count(
                rng,
                value_profile=value_profile,
                schema_mode=schema_mode,
                edge=True,
            ),
            value_profile=value_profile,
            schema_mode=schema_mode,
        ),
    )

