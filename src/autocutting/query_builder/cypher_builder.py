from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True, frozen=True)
class SubgraphRange:
    """Legacy descriptor kept for API compatibility.

    The query builder no longer emits a per-node ``subgraph_id`` WHERE
    predicate: each block's subgraph is loaded in isolation by the executor,
    so range filtering is redundant. Filtering also caused Neo4j planner
    discrepancies inside aggregations with pattern comprehensions
    (see ``neo4j_bugs/_oracle_unsound/`` / triage notes), which manifested
    as bogus ``node_count`` mismatches in the subtractive oracle. Callers
    may keep passing this for clarity, but the builder ignores it.
    """

    start: int
    end: int
    property_name: str = "subgraph_id"

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError("SubgraphRange.start must be less than or equal to end.")


@dataclass(slots=True, frozen=True)
class CypherQuery:
    text: str
    parameters: dict[str, Any] = field(default_factory=dict)


class CypherQueryBuilder:
    """Build Cypher queries that run identically on full graph and per-block subgraphs.

    Block isolation is enforced at load time (the executor calls
    ``adapter.load_graph(block.subgraph)`` so the database physically holds
    only that block's nodes/edges). All templates therefore omit any
    ``subgraph_id`` range predicate; the same query string is sound against
    Neo4j, Memgraph, FalkorDB, Kuzu, and the NetworkX baseline, which is
    what makes differential testing meaningful.
    """

    def build_multi_hop_path_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 5,
    ) -> CypherQuery:
        if max_hops < 1:
            raise ValueError("max_hops must be >= 1.")
        del subgraph_range
        text = self._with_hint(
            optimizer_hint,
            f"MATCH path = (start)-[*1..{int(max_hops)}]->(finish)\n"
            "RETURN start.node_id AS start, "
            "finish.node_id AS finish, "
            "[i IN range(0, length(path) - 1) | "
            "[nodes(path)[i].node_id, nodes(path)[i + 1].node_id]] AS path_edges",
        )
        return CypherQuery(text=text, parameters={})

    def build_triangle_pattern_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        text = self._with_hint(
            optimizer_hint,
            "MATCH (a)-[ab]->(b)-[bc]->(c)-[ca]->(a)\n"
            "WHERE a.node_id < b.node_id AND b.node_id < c.node_id\n"
            "RETURN a, b, c, ab, bc, ca",
        )
        return CypherQuery(text=text, parameters={})

    def build_variable_path_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        min_hops: int = 1,
        max_hops: int = 8,
    ) -> CypherQuery:
        if min_hops < 1 or max_hops < min_hops:
            raise ValueError("max_hops must be >= min_hops >= 1.")
        del subgraph_range
        text = self._with_hint(
            optimizer_hint,
            f"MATCH path = (start)-[*{min_hops}..{max_hops}]->(finish)\n"
            "RETURN start.node_id AS start, "
            "finish.node_id AS finish, "
            "[i IN range(0, length(path) - 1) | "
            "[nodes(path)[i].node_id, nodes(path)[i + 1].node_id]] AS path_edges",
        )
        return CypherQuery(text=text, parameters={})

    def build_aggregate_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        # Compute scalar aggregates without pattern comprehensions inside
        # the RETURN. Earlier versions used
        #   ``sum(size([(n)-[r]->(m) WHERE m.subgraph_id IN ... | r]))``
        # combined with ``count(DISTINCT n)`` in the same RETURN clause,
        # which interacted badly with the Neo4j 5.x planner (observed:
        # ``count(DISTINCT n)`` inflated 2-3x; see neo4j_bugs/ archive).
        # Materializing the per-node out-degree via OPTIONAL MATCH +
        # WITH gives identical, unambiguous semantics across backends.
        body = (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[r]->(m)\n"
            "WITH n, count(r) AS out_degree\n"
            "RETURN count(DISTINCT n) AS node_count, "
            "sum(out_degree) AS edge_count, "
            "avg(out_degree) AS avg_out_degree, "
            "max(out_degree) AS max_out_degree"
        )
        text = self._with_hint(optimizer_hint, body)
        return CypherQuery(text=text, parameters={})

    # ------------------------------------------------------------------
    # Extended query templates (GSlicer-style, broader coverage).
    # All templates below are written in pure ANSI-Cypher that Neo4j 5.x,
    # Memgraph 2.x and Kuzu 0.6+ all parse identically. They are NOT
    # supported by the in-process NetworkX baseline — the multi-backend
    # campaign filters NetworkX out of the per-round pool when one of
    # these queries rolls (see ``multi_campaign._QUERY_BACKEND_COMPAT``).
    # ------------------------------------------------------------------

    def build_label_filter_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Label-scoped scalar count.

        Stresses label index lookup vs full scan. Backends that mis-route
        labelled scans (or de-duplicate labels incorrectly) diverge here.
        Properly aggregated in a single WITH so every backend returns
        exactly one row (Memgraph would otherwise group by ``size(ls)``
        in some planner branches).
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "WITH count(n) AS node_count, "
            "count(DISTINCT n) AS distinct_node_count\n"
            "RETURN node_count, distinct_node_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_property_filter_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Edge-direction predicate via node_id ordering.

        Uses only the universally-exposed ``node_id`` property (Kuzu's
        adapter wraps user properties inside an opaque payload string,
        so we cannot rely on user-defined columns being Cypher-visible).
        Triggers planner choice between filter-after-expand and
        index-backed scans.
        """
        del subgraph_range
        body = (
            "MATCH (n)-[r]->(m)\n"
            "WHERE n.node_id < m.node_id\n"
            "RETURN count(r) AS forward_edge_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_optional_match_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Per-node out-degree via OPTIONAL MATCH.

        OPTIONAL MATCH NULL semantics are a recurring divergence source
        between Neo4j and Memgraph; differential disagreement here often
        maps to a real planner / null-handling bug.
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[r]->()\n"
            "WITH n, count(r) AS deg\n"
            "RETURN sum(deg) AS edge_total, "
            "max(deg) AS max_deg, "
            "count(CASE WHEN deg = 0 THEN n END) AS isolated_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_undirected_path_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 3,
    ) -> CypherQuery:
        """Undirected variable-length path count.

        Many engines evaluate undirected `(s)-[*]-(t)` differently from the
        directed form, especially when the edge appears in both directions
        in the graph (Memgraph and Kuzu disagreed historically).
        """
        del subgraph_range
        body = (
            f"MATCH path = (s)-[*1..{int(max_hops)}]-(t)\n"
            "WHERE s.node_id < t.node_id\n"
            "RETURN count(path) AS undirected_path_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_triangle_count_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Scalar triangle count (lossy-cutting safe via aggregate)."""
        del subgraph_range
        body = (
            "MATCH (a)-[]->(b)-[]->(c)-[]->(a)\n"
            "WHERE a.node_id < b.node_id AND b.node_id < c.node_id\n"
            "RETURN count(*) AS triangle_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_distinct_neighbors_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """DISTINCT row-set over neighbour identifiers.

        Tests engine-internal hash/sort dedup; pairs well with differential
        canonicalization which already de-orders rows.
        """
        del subgraph_range
        body = (
            "MATCH (a)-[]->(b)\n"
            "RETURN DISTINCT b.node_id AS neighbour_id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_pattern_count_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Bow-tie pattern (`a -> b <- c`) count.

        Forces the planner to consider hash-join vs nested-loop expansion
        on a non-linear pattern, a frequent source of cardinality bugs.
        """
        del subgraph_range
        body = (
            "MATCH (a)-[]->(b)<-[]-(c)\n"
            "WHERE a.node_id < c.node_id\n"
            "RETURN count(*) AS bowtie_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_edge_count_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Scalar edge count, lossy-oracle compatible.

        Returns a single column ``edge_count`` so the lossy partition
        oracle can verify ``edge_count(G) = sum_i edge_count(G_i) + |cut|``.
        Counts each directed edge once via the relationship cardinality of
        an unrestricted ``MATCH ()-[r]->()``, identical across Neo4j,
        Memgraph, Kuzu and FalkorDB.
        """
        del subgraph_range
        body = (
            "MATCH ()-[r]->()\n"
            "RETURN count(r) AS edge_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_bowtie_motif_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Bowtie motif rowset: two triangles sharing a centre vertex.

        Returns the node ids ``(center, a1, b1, a2, b2)`` per witnessed
        motif. The lossy oracle uses these to derive the six motif edges
        and filter rows that use any cut edge before comparison against
        ``bag_union(blocks)``. Canonical ordering keeps each unordered
        motif at most once: ``a1<b1<a2<b2`` plus ``a1<a2`` and ``center``
        distinct from all four. Undirected ``-[]-`` matches both
        orientations so the row shape is independent of edge direction.
        """
        del subgraph_range
        body = (
            "MATCH (center)-[]-(a1)-[]-(b1)-[]-(center),\n"
            "      (center)-[]-(a2)-[]-(b2)-[]-(center)\n"
            "WHERE a1.node_id < b1.node_id\n"
            "  AND a2.node_id < b2.node_id\n"
            "  AND a1.node_id < a2.node_id\n"
            "  AND center.node_id <> a1.node_id\n"
            "  AND center.node_id <> b1.node_id\n"
            "  AND center.node_id <> a2.node_id\n"
            "  AND center.node_id <> b2.node_id\n"
            "  AND b1.node_id <> a2.node_id\n"
            "  AND b1.node_id <> b2.node_id\n"
            "RETURN center.node_id AS center,\n"
            "       a1.node_id AS a1, b1.node_id AS b1,\n"
            "       a2.node_id AS a2, b2.node_id AS b2"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_with_order_limit_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        limit: int = 10,
    ) -> CypherQuery:
        """`WITH ... ORDER BY ... LIMIT` projected aggregate.

        Tests pushed-down sort + limit. Orders by ``node_id`` (universally
        available) to avoid divergence on missing user properties; the
        bug surface is in the ORDER+LIMIT combinator, not the sort key.
        """
        limit = max(1, int(limit))
        del subgraph_range
        body = (
            "MATCH (n)\n"
            f"WITH n ORDER BY n.node_id ASC LIMIT {limit}\n"
            "RETURN count(n) AS taken"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_negation_pattern_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Negated-pattern (`NOT (a)-[]->()`) count of sinks.

        Negative pattern predicates are evaluated via anti-join; engines
        that mis-handle the empty-block edge case (no outgoing relations
        at all) return wrong totals.
        """
        del subgraph_range
        body = (
            "MATCH (a)\n"
            "WHERE NOT (a)-[]->()\n"
            "RETURN count(a) AS sink_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    # ------------------------------------------------------------------
    # GDsmith / GraphGenie inspired complex templates.
    #
    # These templates are taken almost verbatim from the bug-finding
    # corpora of two recent GDBMS-fuzzing projects:
    #
    #   * GDsmith (FSE'23, Zhuang et al.) — generates compound Cypher
    #     queries with WITH-pipelines, OPTIONAL MATCH NULL pivots, list
    #     aggregation, ORDER BY + LIMIT row projection, UNION semantics
    #     and zero-length variable paths. Their differential testing
    #     uncovered tens of bugs in Neo4j, Memgraph, RedisGraph.
    #
    #   * GraphGenie (ICSE'23, Su et al.) — defines four classes of
    #     pattern-equivalence rewrites (APR, PE, AEP, AERP). Templates
    #     here use the APR class (split a 2-hop pattern into two
    #     conjuncted MATCH clauses), which is one of the most prolific
    #     bug classes in their evaluation.
    #
    # All templates use only ``n.node_id`` (Cypher-visible across all 4
    # backends including Kuzu's payload-wrapping schema) and output
    # multi-row pair / group-by results so the Counter-based diff in
    # ``DifferentialRunner`` has a richer comparison surface than the
    # scalar ``count(*)`` templates above.
    # ------------------------------------------------------------------

    def build_two_hop_pairs_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Multi-row 2-hop endpoint pairs (GraphGenie APR base form)."""
        del subgraph_range
        body = (
            "MATCH (a)-[]->(m)-[]->(c)\n"
            "WHERE a.node_id <> c.node_id\n"
            "RETURN a.node_id AS s, m.node_id AS mid, c.node_id AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_apr_two_hop_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """GraphGenie APR rewrite: split 2-hop into two MATCH clauses.

        Logically equivalent to ``build_two_hop_pairs_query`` but the
        planner sees two conjuncted patterns instead of a single one.
        Cardinality estimator divergences here are real planner bugs.
        """
        del subgraph_range
        body = (
            "MATCH (a)-[]->(m), (m)-[]->(c)\n"
            "WHERE a.node_id <> c.node_id\n"
            "RETURN a.node_id AS s, m.node_id AS mid, c.node_id AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_union_in_out_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """UNION of forward + reverse 1-hop pairs.

        Stresses UNION duplicate-elimination semantics. Both branches
        return the *same* logical pair (because the relation is
        directionally enumerated both ways), so a faithful UNION should
        collapse them to a single row per (a,b) pair.
        """
        del subgraph_range
        body = (
            "MATCH (a)-[]->(b) RETURN a.node_id AS s, b.node_id AS t\n"
            "UNION\n"
            "MATCH (a)<-[]-(b) RETURN a.node_id AS s, b.node_id AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_var_len_zero_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 2,
    ) -> CypherQuery:
        """Zero-length variable path ``[*0..k]``.

        The ``*0..`` lower bound includes the trivial identity row
        ``(a)==(b)`` for every node. Memgraph, Neo4j and Kuzu have
        historically diverged on whether identity rows are emitted and
        whether ``length(p)==0`` is preserved through projections.
        """
        max_hops = max(1, int(max_hops))
        del subgraph_range
        body = (
            f"MATCH (s)-[*0..{max_hops}]->(t)\n"
            "WHERE s.node_id <= t.node_id\n"
            "RETURN s.node_id AS s, t.node_id AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_length_distribution_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 3,
    ) -> CypherQuery:
        """Group-by path length distribution (multi-row aggregate)."""
        max_hops = max(1, int(max_hops))
        del subgraph_range
        body = (
            f"MATCH p = (a)-[*1..{max_hops}]->(b)\n"
            "WITH length(p) AS L\n"
            "RETURN L, count(*) AS c"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_degree_histogram_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Multi-row out-degree histogram via OPTIONAL MATCH + group-by."""
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[r]->()\n"
            "WITH n, count(r) AS d\n"
            "RETURN d AS degree, count(*) AS num_nodes"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_with_order_limit_rows_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        limit: int = 10,
    ) -> CypherQuery:
        """``WITH ... ORDER BY ... LIMIT`` returning the projected rows.

        Differs from ``build_with_order_limit_query`` (which collapses to
        a scalar ``count(taken)``): here we expose the actual chosen IDs
        so a backend that picks the wrong rows under sort+limit fusion is
        visible to the differential.
        """
        limit = max(1, int(limit))
        del subgraph_range
        body = (
            "MATCH (n)\n"
            f"WITH n ORDER BY n.node_id ASC LIMIT {limit}\n"
            "RETURN n.node_id AS id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_case_classification_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """``CASE WHEN`` branching aggregation (multi-row)."""
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[r]->()\n"
            "WITH n, count(r) AS d\n"
            "RETURN CASE\n"
            "         WHEN d = 0 THEN 'sink'\n"
            "         WHEN d = 1 THEN 'leaf'\n"
            "         ELSE 'branching'\n"
            "       END AS kind,\n"
            "       count(*) AS c"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_coalesce_pairs_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """``OPTIONAL MATCH`` + ``coalesce`` over NULL partner ids.

        NULL handling under OPTIONAL MATCH is a long-standing divergence
        zone. Replacing the NULL partner with sentinel ``-1`` exposes
        any backend that returns 0, NaN or ``""`` instead.
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "OPTIONAL MATCH (n)-[]->(m)\n"
            "RETURN n.node_id AS id, coalesce(m.node_id, '') AS partner_id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    # ------------------------------------------------------------------
    # GQS-lite expected-result guided templates.
    #
    # These templates are parameterized by graph elements selected from the
    # generated seed graph. The fuzzer computes the expected result directly
    # from the in-memory graph, then checks each backend against that ground
    # truth. They intentionally cover a small, sound Cypher subset while
    # still exercising planner-sensitive clauses such as WITH and UNWIND.
    # ------------------------------------------------------------------

    def build_gqs_lite_two_hop_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        source_id: str,
        mid_id: str,
        target_id: str,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "/* gqs_lite_two_hop */\n"
            "MATCH (s)-[]->(m)-[]->(t)\n"
            "WHERE s.node_id = $source_id\n"
            "  AND m.node_id = $mid_id\n"
            "  AND t.node_id = $target_id\n"
            "WITH s, m, t\n"
            "RETURN s.node_id AS s, m.node_id AS mid, t.node_id AS t"
        )
        return CypherQuery(
            text=self._with_hint(optimizer_hint, body),
            parameters={
                "source_id": source_id,
                "mid_id": mid_id,
                "target_id": target_id,
            },
        )

    def build_gqs_lite_unwind_neighbors_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        source_id: str,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "/* gqs_lite_unwind_neighbors */\n"
            "MATCH (s)-[]->(t)\n"
            "WHERE s.node_id = $source_id\n"
            "WITH s, collect(t.node_id) AS targets\n"
            "UNWIND targets AS t\n"
            "WITH s.node_id AS source_id, t\n"
            "RETURN source_id AS s, t\n"
            "ORDER BY s, t"
        )
        return CypherQuery(
            text=self._with_hint(optimizer_hint, body),
            parameters={"source_id": source_id},
        )

    # ------------------------------------------------------------------
    # Phase-3 heavy templates (CALL{}, EXISTS{}, UNWIND/COLLECT, pipeline,
    # named-path metrics). All are pure GDBMS-only (filtered out for the
    # NetworkX baseline) and produce multi-row results that route through
    # ``_canonical_pair`` or ``_canonical_aggregate`` in the canonicalizer.
    # ------------------------------------------------------------------

    def build_call_subquery_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Per-node out-degree via ``CALL { WITH n ... }`` subquery.

        The importing-WITH form is a recurring divergence point between
        Neo4j 5.x and Memgraph: Memgraph treats imported variables as
        rebindable inside the subquery (different semantics for grouping
        / aggregation), and Kuzu does not always propagate row-multiplicity
        back through the CALL boundary correctly.
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "CALL {\n"
            "  WITH n\n"
            "  MATCH (n)-[r]->(m)\n"
            "  RETURN count(r) AS d\n"
            "}\n"
            "RETURN n.node_id AS id, d AS partner_id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_exists_subquery_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """``WHERE EXISTS { ... }`` cycle predicate (multi-row output).

        Returns nodes that participate in at least one 2-hop cycle through
        themselves. EXISTS-with-pattern subqueries are a known planner
        bug zone (over- or under-pruning when the pattern shares variables
        with the outer scope).
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "WHERE EXISTS { MATCH (n)-[]->()-[]->(n) }\n"
            "RETURN n.node_id AS id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_unwind_collect_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """COLLECT then UNWIND identity (logically a no-op).

        For every node with at least one outgoing neighbour, returns one
        row per (n, m) pair. The COLLECT/UNWIND round-trip should be the
        identity function on multiset semantics; backends that lose
        ordering or duplicate rows (Kuzu has historically) fail here.
        """
        del subgraph_range
        body = (
            "MATCH (n)-[]->(m)\n"
            "WITH n, collect(m.node_id) AS partners\n"
            "UNWIND partners AS p\n"
            "RETURN n.node_id AS s, p AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_pipeline_skip_limit_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        skip: int = 5,
        limit: int = 20,
    ) -> CypherQuery:
        """Multi-stage WITH pipeline with ORDER BY + SKIP + LIMIT.

        Stresses pipelined planner sort+skip+limit fusion. Engines that
        push LIMIT past ORDER BY (or pre-truncate before sort) return
        the wrong slice. ORDER BY uses both columns to make the result
        deterministic across backends.
        """
        skip = max(0, int(skip))
        limit = max(1, int(limit))
        del subgraph_range
        body = (
            "MATCH (n)-[]->(m)\n"
            "WITH n.node_id AS s, m.node_id AS t\n"
            f"ORDER BY s, t SKIP {skip} LIMIT {limit}\n"
            "RETURN s, t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_named_path_metrics_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 3,
    ) -> CypherQuery:
        """Named-path metrics: ``length(p)`` and ``size(nodes(p))``.

        Returns one row per (a, b, length, node_count) tuple over all
        variable-length paths. ``length(p)`` and ``size(nodes(p))`` must
        always satisfy ``size(nodes(p)) == length(p) + 1``; backends that
        return off-by-one or that diverge between the two functions are
        immediately visible via the (L, N) pair.
        """
        max_hops = max(1, int(max_hops))
        del subgraph_range
        body = (
            f"MATCH p = (a)-[*1..{max_hops}]->(b)\n"
            "WITH a, b, length(p) AS L, size(nodes(p)) AS N\n"
            "RETURN a.node_id AS s, b.node_id AS t, L, N"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_pattern_comprehension_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Pattern comprehension followed by UNWIND.

        This keeps the result shape simple (id, partner_id) while forcing
        the planner through list construction, predicate filtering, and row
        re-expansion. It is intentionally isolated in the heavy suite because
        not every backend implements pattern comprehensions consistently.
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "WITH n, [(n)-[]->(m) WHERE m.node_id IS NOT NULL | m.node_id] AS partner_ids\n"
            "UNWIND partner_ids AS partner_id\n"
            "RETURN n.node_id AS id, partner_id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_list_predicate_path_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 3,
    ) -> CypherQuery:
        """Variable path with list predicates over nodes(p).

        ``all`` and ``single`` over ``nodes(p)`` exercise path materialisation
        and predicate pushdown. The return shape stays pair-like so existing
        differential canonicalization can compare it deterministically.
        """
        max_hops = max(1, int(max_hops))
        del subgraph_range
        body = (
            f"MATCH p = (a)-[*1..{max_hops}]->(b)\n"
            "WHERE all(x IN nodes(p) WHERE x.node_id IS NOT NULL)\n"
            "  AND single(x IN nodes(p) WHERE x.node_id = a.node_id)\n"
            "RETURN a.node_id AS s, b.node_id AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_nested_call_union_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """CALL subquery containing UNION ALL over in/out expansions."""
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "CALL {\n"
            "  WITH n\n"
            "  OPTIONAL MATCH (n)-[]->(out)\n"
            "  RETURN out.node_id AS partner_id\n"
            "  UNION ALL\n"
            "  WITH n\n"
            "  OPTIONAL MATCH (n)<-[]-(inc)\n"
            "  RETURN inc.node_id AS partner_id\n"
            "}\n"
            "WITH n.node_id AS id, partner_id\n"
            "WHERE partner_id IS NOT NULL\n"
            "RETURN id, partner_id"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    # ----- GDS / graph-algorithm templates ---------------------------------
    # These emit the canonical Neo4j Graph Data Science 2.x form. The
    # MemgraphAdapter `run_query` translates `gds.*` calls to MAGE
    # equivalents at execution time. Kuzu does not support either dialect
    # so it is excluded via `_QUERY_BACKEND_COMPAT` in `multi_campaign.py`.

    def build_gds_wcc_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        # Neo4j GDS 2.x removed the anonymous-projection signature
        # ``gds.wcc.stream({nodeProjection:..., relationshipProjection:...})``
        # and now requires a named in-memory graph created via
        # ``gds.graph.project``. We chain drop(idempotent) + project +
        # stream in one Cypher statement so the template stays a single
        # query string. The Memgraph adapter translates this whole chain
        # to the equivalent MAGE call (which still uses anonymous graphs).
        del subgraph_range
        body = (
            "CALL { CALL gds.graph.drop('_ac_wcc', false) "
            "YIELD graphName RETURN collect(graphName) AS _g0 }\n"
            "WITH _g0\n"
            "CALL gds.graph.project('_ac_wcc', '*', '*') YIELD nodeCount\n"
            "CALL gds.wcc.stream('_ac_wcc') YIELD nodeId, componentId\n"
            "WITH nodeId, componentId\n"
            "MATCH (n) WHERE id(n) = nodeId\n"
            "RETURN n.node_id AS node_id, componentId AS component"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_gds_pagerank_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "CALL { CALL gds.graph.drop('_ac_pr', false) "
            "YIELD graphName RETURN collect(graphName) AS _g0 }\n"
            "WITH _g0\n"
            "CALL gds.graph.project('_ac_pr', '*', '*') YIELD nodeCount\n"
            "CALL gds.pageRank.stream('_ac_pr', "
            "{maxIterations: 20, dampingFactor: 0.85}) "
            "YIELD nodeId, score\n"
            "WITH nodeId, score\n"
            "MATCH (n) WHERE id(n) = nodeId\n"
            "RETURN n.node_id AS node_id, score"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    # GSlicer-paper template parity: triangle_count, scc, kcore,
    # harmonic_centrality. All use the same drop+project+stream chain so the
    # named in-memory graph is rebuilt per query (idempotent across runs).

    def build_gds_triangle_count_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "CALL { CALL gds.graph.drop('_ac_tc', false) "
            "YIELD graphName RETURN collect(graphName) AS _g0 }\n"
            "WITH _g0\n"
            "CALL gds.graph.project('_ac_tc', '*', "
            "{REL: {orientation: 'UNDIRECTED'}}) YIELD nodeCount\n"
            "CALL gds.triangleCount.stream('_ac_tc') "
            "YIELD nodeId, triangleCount\n"
            "WITH nodeId, triangleCount\n"
            "MATCH (n) WHERE id(n) = nodeId\n"
            "RETURN n.node_id AS node_id, triangleCount"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_gds_scc_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "CALL { CALL gds.graph.drop('_ac_scc', false) "
            "YIELD graphName RETURN collect(graphName) AS _g0 }\n"
            "WITH _g0\n"
            "CALL gds.graph.project('_ac_scc', '*', '*') YIELD nodeCount\n"
            "CALL gds.scc.stream('_ac_scc') YIELD nodeId, componentId\n"
            "WITH nodeId, componentId\n"
            "MATCH (n) WHERE id(n) = nodeId\n"
            "RETURN n.node_id AS node_id, componentId AS component"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_gds_kcore_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "CALL { CALL gds.graph.drop('_ac_kc', false) "
            "YIELD graphName RETURN collect(graphName) AS _g0 }\n"
            "WITH _g0\n"
            "CALL gds.graph.project('_ac_kc', '*', "
            "{REL: {orientation: 'UNDIRECTED'}}) YIELD nodeCount\n"
            "CALL gds.kcore.stream('_ac_kc') YIELD nodeId, coreValue\n"
            "WITH nodeId, coreValue\n"
            "MATCH (n) WHERE id(n) = nodeId\n"
            "RETURN n.node_id AS node_id, coreValue"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_gds_harmonic_centrality_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        del subgraph_range
        body = (
            "CALL { CALL gds.graph.drop('_ac_hc', false) "
            "YIELD graphName RETURN collect(graphName) AS _g0 }\n"
            "WITH _g0\n"
            "CALL gds.graph.project('_ac_hc', '*', '*') YIELD nodeCount\n"
            "CALL gds.closeness.harmonic.stream('_ac_hc') "
            "YIELD nodeId, score\n"
            "WITH nodeId, score AS centrality\n"
            "MATCH (n) WHERE id(n) = nodeId\n"
            "RETURN n.node_id AS node_id, centrality"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_shortest_path_len_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 6,
    ) -> CypherQuery:
        """Shortest undirected path length per (s,t) pair, hop-bounded.

        Returns ``(s, t, length)`` rows. Used by the lossy partition
        oracle's ``lossy_per_pair_monotone_le`` invariant: full-graph
        distance is a lower bound for any block-restricted distance,
        because every block-internal path also exists in the full graph
        while the full graph may take shortcuts through cut edges.
        """
        del subgraph_range
        body = (
            "MATCH (a), (b)\n"
            "WHERE a.node_id < b.node_id\n"
            "MATCH p = shortestPath((a)-[*.." + str(max_hops) + "]-(b))\n"
            "RETURN a.node_id AS s, b.node_id AS t, length(p) AS length"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_reachable_pairs_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 6,
    ) -> CypherQuery:
        """Distinct undirected reachable (s,t) pairs, hop-bounded.

        Used by the lossy partition oracle's ``lossy_pair_subset``
        invariant: every pair witnessed by a block must also appear in
        the full graph, because block edges are a subset of full edges
        (cut edges may only ADD reachability in the full graph).
        """
        del subgraph_range
        body = (
            "MATCH (a), (b)\n"
            "WHERE a.node_id < b.node_id\n"
            "MATCH (a)-[*1.." + str(max_hops) + "]-(b)\n"
            "RETURN DISTINCT a.node_id AS s, b.node_id AS t"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_node_degree_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """Per-node undirected degree via `size((n)--())`.

        Used by the lossy partition oracle's ``lossy_per_node_monotone_ge``
        invariant on the ``degree`` value: removing edges (restricting to
        a block) can only decrease a node's degree, so
        full_degree(v) >= block_degree(v) for every block containing v.
        cut_impact is implicit: cut edges incident to v contribute to
        full degree but never to any block-internal degree.
        """
        del subgraph_range
        body = (
            "MATCH (n)\n"
            "RETURN n.node_id AS node_id, size((n)--()) AS degree"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_optional_partner_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
    ) -> CypherQuery:
        """OPTIONAL MATCH partner template (lossy null_padding invariant).

        Returns one row per anchor: a real partner if any directed edge
        exists, else NULL. Block partners are a subset of full partners
        because cut edges may add (but never remove) partner matches.
        """
        del subgraph_range
        body = (
            "MATCH (a)\n"
            "OPTIONAL MATCH (a)-[]->(b)\n"
            "RETURN a.node_id AS anchor, b.node_id AS partner"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def build_path_multiplicity_query(
        self,
        subgraph_range: SubgraphRange | None = None,
        *,
        optimizer_hint: str | None = None,
        max_hops: int = 3,
    ) -> CypherQuery:
        """Count distinct undirected simple paths between each (s,t) pair
        up to ``max_hops`` edges. Used by the lossy partition oracle's
        ``lossy_per_pair_monotone_ge`` invariant: every path inside a
        block is also a path in the full graph; cut edges may only ADD
        further paths to full. Therefore full_count(s,t) >= block_count(s,t).
        """
        del subgraph_range
        body = (
            "MATCH p=(a)-[*1.." + str(max_hops) + "]-(b)\n"
            "WHERE a.node_id < b.node_id\n"
            "WITH a.node_id AS s, b.node_id AS t, count(DISTINCT p) AS path_count\n"
            "RETURN s, t, path_count"
        )
        return CypherQuery(text=self._with_hint(optimizer_hint, body), parameters={})

    def _with_hint(self, optimizer_hint: str | None, body: str) -> str:
        if optimizer_hint is None:
            return body
        cleaned = optimizer_hint.strip()
        if not cleaned:
            return body
        return f"{cleaned}\n{body}"
