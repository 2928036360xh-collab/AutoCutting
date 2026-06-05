"""Per-template registries for :mod:`autocutting.fuzz.multi_campaign`.

Pure-data tables, no behaviour. Kept in their own module so adding a new
template (or restricting an existing one to a backend subset) is a single
focused edit that does not touch the orchestrator code.
"""

from __future__ import annotations


# Per-query backend compatibility. Lists the backends each query template
# can run on. Anything not in the map defaults to "all backends".
# `networkx` only understands the original four templates emitted by the
# legacy CypherQueryBuilder methods; the GSlicer-style extended templates
# use Cypher constructs (OPTIONAL MATCH chains, WITH ... ORDER BY ...
# LIMIT, NOT-pattern predicates, undirected variable-length, DISTINCT
# row-sets, ...) that the in-process subset evaluator deliberately
# rejects. Listing only the GDBMSes here causes the multi-backend
# orchestrator to drop networkx from the pool when one of these queries
# rolls, instead of accumulating a stream of fake "exception" bugs.
GDBMS_BACKENDS: frozenset[str] = frozenset(
    {"neo4j", "memgraph", "kuzu", "falkordb", "neug", "ladybug"}
)
EXPECTED_ORACLE_BACKENDS: frozenset[str] = GDBMS_BACKENDS | frozenset({"networkx"})

# FalkorDB/RedisGraph preserves relationship counts for a single expansion
# (`count(r)` agrees with Neo4j/Memgraph/Kuzu), but it collapses duplicate
# projected matches for some multi-relationship path/pattern templates. Exclude
# FalkorDB only from templates whose oracle expects that path/pattern match
# multiplicity to be preserved.
PATTERN_MULTIPLICITY_BACKENDS: frozenset[str] = GDBMS_BACKENDS - {"falkordb"}

# Kuzu currently rejects the CALL { WITH n ... } form emitted by the
# call_subquery template. FalkorDB accepts it and agrees on the per-node
# single-expansion count semantics.
CALL_SUBQUERY_BACKENDS: frozenset[str] = GDBMS_BACKENDS - {"kuzu"}

# Backend-native heavy Cypher templates use syntax where Neo4j and Memgraph
# have the strongest support today (pattern comprehensions, list predicates,
# and CALL-subquery UNION pipelines). Keep them in a dedicated suite instead
# of treating parser differences on Kuzu/FalkorDB as logic bugs.
ADVANCED_CYPHER_BACKENDS: frozenset[str] = frozenset({"neo4j", "memgraph"})

EXPLOSIVE_PATH_TEMPLATES: frozenset[str] = frozenset(
    {
        "path",
        "var_path",
        "undirected_path",
        "var_len_zero",
        "length_distribution",
        "named_path_metrics",
        "list_predicate_path",
        "shortest_path_len",
        "reachable_pairs",
    }
)

QUERY_BACKEND_COMPAT: dict[str, frozenset[str]] = {
    # Dynamic schema-aware Cypher generated per case. It intentionally uses
    # Cypher constructs outside the in-process NetworkX subset and carries
    # shape metadata so oracles dispatch through its logical query type.
    "cypher_generated": GDBMS_BACKENDS,
    # Legacy templates. Path and triangle row/path materialization depends on
    # multi-relationship match multiplicity; aggregate only uses per-node
    # single-expansion counts and remains compatible with FalkorDB.
    "path": PATTERN_MULTIPLICITY_BACKENDS,
    "triangle": PATTERN_MULTIPLICITY_BACKENDS,
    "aggregate": GDBMS_BACKENDS,
    "var_path": PATTERN_MULTIPLICITY_BACKENDS,

    "label_filter": GDBMS_BACKENDS,
    "property_filter": GDBMS_BACKENDS,
    "optional_match": GDBMS_BACKENDS,
    "undirected_path": PATTERN_MULTIPLICITY_BACKENDS,
    "triangle_count": PATTERN_MULTIPLICITY_BACKENDS,
    "distinct_neighbors": GDBMS_BACKENDS,
    "pattern_count": PATTERN_MULTIPLICITY_BACKENDS,
    "edge_count": GDBMS_BACKENDS,
    "bowtie_count": PATTERN_MULTIPLICITY_BACKENDS,
    "with_order_limit": GDBMS_BACKENDS,
    "negation": GDBMS_BACKENDS,
    # GDsmith / GraphGenie complex templates also use Cypher that networkx
    # deliberately does not implement.
    "two_hop_pairs": PATTERN_MULTIPLICITY_BACKENDS,
    "apr_two_hop": PATTERN_MULTIPLICITY_BACKENDS,
    "union_in_out": GDBMS_BACKENDS,
    "var_len_zero": PATTERN_MULTIPLICITY_BACKENDS,
    "length_distribution": PATTERN_MULTIPLICITY_BACKENDS,
    "degree_histogram": GDBMS_BACKENDS,
    "with_order_limit_rows": GDBMS_BACKENDS,
    "case_classification": GDBMS_BACKENDS,
    "coalesce_pairs": PATTERN_MULTIPLICITY_BACKENDS,
    "gqs_lite_two_hop": EXPECTED_ORACLE_BACKENDS,
    "gqs_lite_unwind_neighbors": EXPECTED_ORACLE_BACKENDS,
    # Phase-3 heavy templates (CALL{}, EXISTS{}, UNWIND/COLLECT, pipeline,
    # named-path metrics) are GDBMS-only, with dialect/model exceptions.
    "call_subquery": CALL_SUBQUERY_BACKENDS,
    "exists_subquery": PATTERN_MULTIPLICITY_BACKENDS,
    "unwind_collect": PATTERN_MULTIPLICITY_BACKENDS,
    "pipeline_skip_limit": PATTERN_MULTIPLICITY_BACKENDS,
    "named_path_metrics": PATTERN_MULTIPLICITY_BACKENDS,
    # shortest_path_len uses `shortestPath()` function. Verified
    # 2026-06-03: Memgraph rejects the bare `shortestPath(...)` form
    # with a parser_error, Kuzu uses `*SHORTEST` syntax, and FalkorDB's
    # implementation varies by version. Keep Neo4j-only until equivalents
    # are added.
    "shortest_path_len": frozenset({"neo4j"}),
    # reachable_pairs uses plain `[*1..K]` undirected variable-length match,
    # which is supported by every Cypher-style backend that already supports
    # var_path. Kept on PATTERN_MULTIPLICITY_BACKENDS (Neo4j+Memgraph+Kuzu);
    # FalkorDB excluded because its undirected var-length semantics differ
    # from the multiplicity-sensitive backends.
    "reachable_pairs": PATTERN_MULTIPLICITY_BACKENDS,
    # node_degree uses `MATCH (n) RETURN size((n)--())` — supported by every
    # Cypher-style backend including FalkorDB (no multiplicity sensitivity in
    # the scalar aggregate). Kept on full GDBMS_BACKENDS.
    "node_degree": GDBMS_BACKENDS,
    # optional_partner uses OPTIONAL MATCH; supported by all Cypher backends
    # but listed under PATTERN_MULTIPLICITY_BACKENDS to stay aligned with
    # other directed-relationship templates (FalkorDB stays out by default).
    "optional_partner": PATTERN_MULTIPLICITY_BACKENDS,
    # path_multiplicity: var-length pattern + count(DISTINCT p); same compat
    # band as reachable_pairs / two_hop_pairs.
    "path_multiplicity": PATTERN_MULTIPLICITY_BACKENDS,
    # Backend-native heavy Cypher templates: high-strength differential lanes
    # for engines with modern Cypher support.
    "pattern_comprehension": ADVANCED_CYPHER_BACKENDS,
    "list_predicate_path": ADVANCED_CYPHER_BACKENDS,
    "nested_call_union": ADVANCED_CYPHER_BACKENDS,
    # GDS-style algorithm templates: Neo4j (with GDS plugin) and Memgraph
    # (with MAGE) only. Kuzu lacks both dialects; we filter it out so the
    # round still runs on the GDS-capable subset rather than recording an
    # exception bug for every roll. Templates default to neo4j+memgraph.
    "gds_wcc": frozenset({"neo4j", "memgraph"}),
    "gds_pagerank": frozenset({"neo4j"}),
    "gds_triangle_count": frozenset({"neo4j", "memgraph"}),
    # MAGE has no native scc / kcore procedures, so restricting these to
    # Neo4j keeps the auto-ban registry short and avoids one wasted
    # Memgraph round per template per case.
    "gds_scc": frozenset({"neo4j"}),
    "gds_kcore": frozenset({"neo4j"}),
}

# Per-template oracle mode. "differential" (default) runs the existing
# cross-backend diff. "partition" runs the GSlicer-style partition oracle on
# a single backend (no cross-backend assumption). Templates whose result is
# numerical and sensitive to graph normalisation (PageRank) MUST use
# partition; templates that are integer-valued and structurally invariant
# (WCC component partition, triangle counts) work fine cross-backend.
QUERY_ORACLE_MODE: dict[str, str] = {
    "gds_wcc": "partition",
    "gds_triangle_count": "partition",
    "gds_pagerank": "partition",
    "gds_scc": "partition",
    "gds_kcore": "partition",
    "gqs_lite_two_hop": "expected",
    "gqs_lite_unwind_neighbors": "expected",
}


# Subtractive-oracle reducer registry. Maps a fuzz template to the
# *algebra* the oracle should use:
#   "path"      — set-union of row-sets, cut-crossing detected via the
#                 row's `path` / `path_edges` column.
#   "triangle"  — set-union of triangle row-sets; cut-crossing detected
#                 from the (a, b, c) node ids alone.
#   "aggregate" — scalar field aggregator, only checks fields registered
#                 in `_AGGREGATE_SOUND_FIELDS` (currently `node_count`
#                 and `edge_count`). Other scalar columns are silently
#                 ignored.
#
# Templates absent from this registry are intentionally NOT subjected to
# the subtractive oracle. The unhandled 23 fall into one of two camps:
#   (a) row-set queries that do not return path information (e.g.
#       `two_hop_pairs`, `var_len_zero`, `named_path_metrics`) — without
#       the path we cannot decide whether a row "uses" a cut edge, so the
#       cut-residual is unknowable.
#   (b) aggregates whose merge operator is not a clean (⊕, ⪯, F) over the
#       cut edge set alone (e.g. `max`, `DISTINCT count`, `LIMIT`-bounded
#       row counts, `triangle_count` requires per-cut-edge adjacency).
# Adding a new entry here is a 1-line change once a sound algebra is
# proven and `SubtractiveOracle` knows the row-extraction shape.
SUBTRACTIVE_REDUCERS: dict[str, str] = {
    "path": "path",
    "triangle": "triangle",
    "aggregate": "aggregate",
    "var_path": "path",
    "label_filter": "aggregate",
    "property_filter": "aggregate",
    "optional_match": "aggregate",
    "two_hop_pairs": "path",
    "apr_two_hop": "path",
    "union_in_out": "path",
    "unwind_collect": "path",
}


# Templates that can opt into the lossy partition oracle when the
# campaign is invoked with `--lossy-oracle`. The lossy oracle verifies
# bag-union / scalar-sum invariants against the full graph result with a
# witness-aware cut filter (see
# autocutting.differential.partition_oracle.LOSSY_PARTITION_ORACLE_SPECS for
# the registered specs and their proof notes).
LOSSY_ORACLE_TEMPLATES: frozenset[str] = frozenset({
    "path",
    "var_path",
    "triangle",
    "two_hop_pairs",
    "apr_two_hop",
    "edge_count",
    "bowtie_count",
    # shortest_path_len: full-graph distance is a lower bound for any
    # block-restricted distance (block is a subgraph, so block paths
    # exist in the full graph too while cut edges may shortcut).
    "shortest_path_len",
    # reachable_pairs: block reachable (s,t) subset full reachable
    # (s,t) because cut edges may only add reachability in full.
    "reachable_pairs",
    # node_degree: monotone per-node aggregate (degree). Block degree
    # <= full degree because cut edges may only add to full.
    "node_degree",
    # optional_partner: OPTIONAL MATCH null-padding subset invariant.
    "optional_partner",
    # path_multiplicity: per-pair count >= invariant on simple paths.
    "path_multiplicity",
    # GDS lossy: gds_wcc uses subgraph-monotone same-component
    # implication (sound for arbitrary node-disjoint partitions, since
    # adding cut edges only fuses components); gds_triangle_count uses
    # per-node monotone >= (sound because removing cut edges only
    # destroys triangles through v). gds_pagerank is intentionally
    # excluded: scores depend on cross-cut walks so no sound lossy
    # invariant exists; it stays in the lossless WCC partition lane.
    "gds_wcc",
    "gds_triangle_count",
})


__all__ = [
    "ADVANCED_CYPHER_BACKENDS",
    "EXPECTED_ORACLE_BACKENDS",
    "EXPLOSIVE_PATH_TEMPLATES",
    "GDBMS_BACKENDS",
    "LOSSY_ORACLE_TEMPLATES",
    "QUERY_BACKEND_COMPAT",
    "QUERY_ORACLE_MODE",
    "SUBTRACTIVE_REDUCERS",
]
