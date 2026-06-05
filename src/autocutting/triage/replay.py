"""Replay a stored fuzz case multiple times and classify reproducibility.

The classification distinguishes:

* ``confirmed`` — the same logical bug fires on every replay (modulo
  serialization). This is the strongest evidence the symptom is a real
  engine bug.
* ``flaky`` — fires sometimes; usually means timing-dependent (e.g. a perf
  oracle) or backend non-determinism. Worth reporting but lower priority.
* ``gone`` — never fires on replay. Either the original bug was racy, the
  database state changed, or the original report was an artifact.
* ``adapter_artifact`` — only fires under the *raw* (uncanonicalized) diff
  but disappears once we canonicalize rows. False positive.
* ``oracle_internal_error`` — replay raised an exception unrelated to the
  oracle.

The replay reuses the same pipeline as :class:`autocutting.fuzz.FuzzCampaign`
to keep semantics aligned, but never writes to the corpus.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from autocutting.adapters import NetworkXAdapter
from autocutting.adapters.base import GraphAdapter
from autocutting.differential import DifferentialRunner
from autocutting.fuzz.randomizer import FuzzRandomizer
from autocutting.fuzz.gqs_lite import (
    GQS_LITE_QUERIES,
    build_gqs_lite_query,
    diff_expected,
    expected_rows,
)
from autocutting.graph_model import PropertyGraph
from autocutting.oracle import (
    APROracle,
    APRViolation,
    OracleViolation,
    PerformanceOracle,
    PerformanceViolation,
    SubtractiveOracle,
    lookup_apr_partner,
)
from autocutting.partitioner import (
    GraphPartitioner,
    select_partitioner as _select_partitioner_factory,
)
from autocutting.query_builder import CypherQuery, CypherQueryBuilder, SubgraphRange
from autocutting.query_builder import (
    GENERATED_CYPHER_QUERY,
    CypherGenerator,
    resolve_generated_query_type,
)
from autocutting.runtime import QueryExecutor

from .canonicalizer import canonical_diff, canonicalize_row


AdapterFactory = Callable[[], GraphAdapter]


class BugClassification(str, Enum):
    confirmed = "confirmed"
    flaky = "flaky"
    gone = "gone"
    adapter_artifact = "adapter_artifact"
    oracle_internal_error = "oracle_internal_error"


@dataclass(slots=True)
class ReplayOutcome:
    raw_bug_fired: bool
    canonical_bug_fired: bool
    bug_kind: str | None
    error: str | None = None
    canonical_only_in_a: list[Any] = field(default_factory=list)
    canonical_only_in_b: list[Any] = field(default_factory=list)


@dataclass(slots=True)
class TriageReport:
    signature: str
    bug_kind: str
    backend: str
    case: dict[str, Any]
    replays: int
    raw_hits: int
    canonical_hits: int
    classification: BugClassification
    minimal_graph: PropertyGraph | None = None
    minimal_node_count: int | None = None
    notes: list[str] = field(default_factory=list)
    outcomes: list[ReplayOutcome] = field(default_factory=list)


def _select_partitioner(strategy: str, blocks: int, *, num_nodes: int | None = None) -> GraphPartitioner:
    return _select_partitioner_factory(strategy, blocks, num_nodes=num_nodes)


def _build_query(
    builder: CypherQueryBuilder,
    query_type: str,
    subgraph_range: SubgraphRange,
    hint: str | None,
    *,
    max_hops: int | None = None,
    case_extra: Mapping[str, Any] | None = None,
    graph: PropertyGraph | None = None,
) -> CypherQuery:
    if query_type == GENERATED_CYPHER_QUERY:
        if graph is None:
            raise ValueError("cypher_generated requires the case graph.")
        values = dict(case_extra or {})
        seed = int(values.get("cypher_generator_seed", 0) or 0)
        if seed <= 0:
            seed = 1
        shape = values.get("cypher_generator_shape")
        generated = CypherGenerator().generate(
            graph,
            seed=seed,
            shape=str(shape) if shape else None,
            max_hops=max_hops or int(values.get("max_hops", 3) or 3),
            optimizer_hint=hint,
        )
        return generated.query
    if query_type in GQS_LITE_QUERIES:
        return build_gqs_lite_query(
            builder, query_type, subgraph_range, hint, case_extra
        )
    if query_type == "path":
        return builder.build_multi_hop_path_query(subgraph_range, optimizer_hint=hint)
    if query_type == "triangle":
        return builder.build_triangle_pattern_query(subgraph_range, optimizer_hint=hint)
    if query_type == "aggregate":
        return builder.build_aggregate_query(subgraph_range, optimizer_hint=hint)
    if query_type == "var_path":
        return builder.build_variable_path_query(
            subgraph_range,
            optimizer_hint=hint,
            max_hops=max_hops or 8,
        )
    # Extended templates — replay must support them or every new-template
    # bug gets mis-classified as ``gone``.
    if query_type == "label_filter":
        return builder.build_label_filter_query(subgraph_range, optimizer_hint=hint)
    if query_type == "property_filter":
        return builder.build_property_filter_query(subgraph_range, optimizer_hint=hint)
    if query_type == "optional_match":
        return builder.build_optional_match_query(subgraph_range, optimizer_hint=hint)
    if query_type == "undirected_path":
        return builder.build_undirected_path_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 3
        )
    if query_type == "triangle_count":
        return builder.build_triangle_count_query(subgraph_range, optimizer_hint=hint)
    if query_type == "distinct_neighbors":
        return builder.build_distinct_neighbors_query(subgraph_range, optimizer_hint=hint)
    if query_type == "pattern_count":
        return builder.build_pattern_count_query(subgraph_range, optimizer_hint=hint)
    if query_type == "with_order_limit":
        return builder.build_with_order_limit_query(subgraph_range, optimizer_hint=hint)
    if query_type == "negation":
        return builder.build_negation_pattern_query(subgraph_range, optimizer_hint=hint)
    if query_type == "two_hop_pairs":
        return builder.build_two_hop_pairs_query(subgraph_range, optimizer_hint=hint)
    if query_type == "apr_two_hop":
        return builder.build_apr_two_hop_query(subgraph_range, optimizer_hint=hint)
    if query_type == "union_in_out":
        return builder.build_union_in_out_query(subgraph_range, optimizer_hint=hint)
    if query_type == "var_len_zero":
        return builder.build_var_len_zero_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 2
        )
    if query_type == "length_distribution":
        return builder.build_length_distribution_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 3
        )
    if query_type == "degree_histogram":
        return builder.build_degree_histogram_query(subgraph_range, optimizer_hint=hint)
    if query_type == "with_order_limit_rows":
        return builder.build_with_order_limit_rows_query(subgraph_range, optimizer_hint=hint)
    if query_type == "case_classification":
        return builder.build_case_classification_query(subgraph_range, optimizer_hint=hint)
    if query_type == "coalesce_pairs":
        return builder.build_coalesce_pairs_query(subgraph_range, optimizer_hint=hint)
    if query_type == "call_subquery":
        return builder.build_call_subquery_query(subgraph_range, optimizer_hint=hint)
    if query_type == "exists_subquery":
        return builder.build_exists_subquery_query(subgraph_range, optimizer_hint=hint)
    if query_type == "unwind_collect":
        return builder.build_unwind_collect_query(subgraph_range, optimizer_hint=hint)
    if query_type == "pipeline_skip_limit":
        return builder.build_pipeline_skip_limit_query(subgraph_range, optimizer_hint=hint)
    if query_type == "named_path_metrics":
        return builder.build_named_path_metrics_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 3
        )
    if query_type == "pattern_comprehension":
        return builder.build_pattern_comprehension_query(subgraph_range, optimizer_hint=hint)
    if query_type == "list_predicate_path":
        return builder.build_list_predicate_path_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 3
        )
    if query_type == "nested_call_union":
        return builder.build_nested_call_union_query(subgraph_range, optimizer_hint=hint)
    if query_type == "gds_wcc":
        return builder.build_gds_wcc_query(subgraph_range, optimizer_hint=hint)
    if query_type == "gds_pagerank":
        return builder.build_gds_pagerank_query(subgraph_range, optimizer_hint=hint)
    if query_type == "gds_triangle_count":
        return builder.build_gds_triangle_count_query(subgraph_range, optimizer_hint=hint)
    if query_type == "gds_scc":
        return builder.build_gds_scc_query(subgraph_range, optimizer_hint=hint)
    if query_type == "gds_kcore":
        return builder.build_gds_kcore_query(subgraph_range, optimizer_hint=hint)
    if query_type == "gds_harmonic_centrality":
        return builder.build_gds_harmonic_centrality_query(
            subgraph_range, optimizer_hint=hint
        )
    raise ValueError(f"Unknown query type: {query_type!r}")


def _annotate(graph: PropertyGraph) -> int:
    last = -1
    for index, node_id in enumerate(graph.nodes):
        graph.nodes[node_id].properties["subgraph_id"] = index
        last = index
    return last


def _normalize_row(row: Any) -> Any:
    if hasattr(row, "data") and callable(row.data):
        try:
            return row.data()
        except TypeError:
            pass
    if hasattr(row, "keys") and callable(row.keys) and not isinstance(row, dict):
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:
            pass
    return row


class Replayer:
    """Re-execute a case and report whether the bug reproduces.

    Each ``replay()`` call instantiates a fresh adapter via the supplied
    factory (so the database state is the same as during the original run,
    assuming :meth:`GraphAdapter.reset` works correctly).
    """

    def __init__(
        self,
        *,
        adapter_factory: AdapterFactory,
        backend_name: str,
        bug_kind: str,
        differential: bool = False,
        perf_threshold: tuple[float, float] = (2.0, 500.0),
        bug_payload: Mapping[str, Any] | None = None,
    ) -> None:
        self._factory = adapter_factory
        self._backend = backend_name
        self._bug_kind = bug_kind
        self._differential = differential or bug_kind == "differential"
        self._perf_threshold = perf_threshold
        self._bug_payload = dict(bug_payload or {})

    def replay(self, case_payload: dict, graph: PropertyGraph) -> ReplayOutcome:
        graph = graph.copy()
        max_subgraph_id = _annotate(graph)
        partitioner = _select_partitioner(
            case_payload["strategy"],
            int(case_payload.get("blocks", 2)),
            num_nodes=len(graph.nodes),
        )
        partition = partitioner.partition(graph)
        partition.assert_node_disjoint()
        if not partition.blocks:
            return ReplayOutcome(
                raw_bug_fired=False,
                canonical_bug_fired=False,
                bug_kind=None,
                error="empty partition",
            )

        builder = CypherQueryBuilder()
        extra = case_payload.get("extra") or {}
        max_hops = extra.get("max_hops") if isinstance(extra, dict) else None
        cypher = _build_query(
            builder,
            case_payload["query"],
            SubgraphRange(0, max(max_subgraph_id, 0)),
            case_payload.get("hint") or None,
            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
            case_extra=extra,
            graph=graph,
        )

        adapter = self._factory()
        try:
            mutation_payload = self._bug_payload.get("mutation_sequence")
            if mutation_payload:
                from autocutting.fuzz.stateful import (
                    MutationSequence,
                    StatefulQueryExecutor,
                )

                mutation_sequence = MutationSequence.from_payload(mutation_payload)
                execution = StatefulQueryExecutor(adapter).execute(
                    cypher, partition, mutation_sequence
                )
            else:
                executor = QueryExecutor(adapter)
                execution = executor.execute(cypher, partition)
            full_rows = [_normalize_row(row) for row in execution.full.rows]
            block_rows = [
                [_normalize_row(row) for row in execution.blocks[block.block_id].rows]
                for block in partition.blocks
            ]
            block_times = [
                execution.blocks[block.block_id].elapsed_ms
                for block in partition.blocks
            ]
            cutting_pairs = [
                (edge.source, edge.target) for edge in partition.cutting_edges
            ]

            return self._evaluate(
                case_payload=case_payload,
                graph=graph,
                cypher=cypher,
                adapter=adapter,
                full_rows=full_rows,
                block_rows=block_rows,
                block_times=block_times,
                full_ms=execution.full.elapsed_ms,
                cutting_pairs=cutting_pairs,
            )
        except Exception as exc:  # noqa: BLE001
            return ReplayOutcome(
                raw_bug_fired=False,
                canonical_bug_fired=False,
                bug_kind=None,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            try:
                adapter.close()
            except Exception:
                pass

    def _evaluate(
        self,
        *,
        case_payload: dict,
        graph: PropertyGraph,
        cypher: CypherQuery,
        adapter: GraphAdapter,
        full_rows: list[Any],
        block_rows: list[list[Any]],
        block_times: list[float],
        full_ms: float,
        cutting_pairs: list[tuple[str, str]],
    ) -> ReplayOutcome:
        kind = self._bug_kind
        query_type = case_payload["query"]
        extra = case_payload.get("extra") or {}
        logical_query = resolve_generated_query_type(
            str(query_type), extra if isinstance(extra, Mapping) else {}
        )

        if kind == "stateful_smoke":
            return ReplayOutcome(
                raw_bug_fired=True,
                canonical_bug_fired=True,
                bug_kind=kind,
            )

        if kind in {"subtractive_oracle", "stateful_subtractive"}:
            try:
                if len(block_rows) >= 2:
                    SubtractiveOracle().verify_k_way(
                        full_rows, block_rows, cutting_pairs, query_type=logical_query
                    )
                else:
                    SubtractiveOracle().verify(
                        full_rows,
                        block_rows[0],
                        [],
                        cutting_pairs,
                        query_type=logical_query,
                    )
            except OracleViolation as violation:
                # Apply canonicalization to missing/unexpected to see if they
                # collapse to nothing — that would indicate a serialization
                # artifact inside the subtractive oracle's result equality.
                only_a, only_b = canonical_diff(
                    violation.missing_results,
                    violation.unexpected_results,
                    logical_query,
                )
                return ReplayOutcome(
                    raw_bug_fired=True,
                    canonical_bug_fired=bool(only_a or only_b),
                    bug_kind=kind,
                    canonical_only_in_a=only_a,
                    canonical_only_in_b=only_b,
                )
            return ReplayOutcome(
                raw_bug_fired=False, canonical_bug_fired=False, bug_kind=None
            )

        if kind == "performance_oracle":
            try:
                PerformanceOracle(
                    threshold_factor=self._perf_threshold[0],
                    slack_ms=self._perf_threshold[1],
                ).verify(full_ms, block_times)
            except PerformanceViolation:
                return ReplayOutcome(
                    raw_bug_fired=True, canonical_bug_fired=True, bug_kind=kind
                )
            return ReplayOutcome(
                raw_bug_fired=False, canonical_bug_fired=False, bug_kind=None
            )

        if kind == "differential":
            baseline = NetworkXAdapter()
            try:
                runner = DifferentialRunner(
                    {self._backend: adapter, "networkx-baseline": baseline}
                )
                results = runner.run_full_graph(
                    graph, cypher.text, cypher.parameters
                )
                normalized = {
                    name: [_normalize_row(row) for row in rows]
                    for name, rows in results.items()
                }
                raw_disc = runner.diff_results(normalized, query_type=logical_query)
                only_a, only_b = canonical_diff(
                    normalized.get(self._backend, []),
                    normalized.get("networkx-baseline", []),
                    logical_query,
                )
                return ReplayOutcome(
                    raw_bug_fired=bool(raw_disc),
                    canonical_bug_fired=bool(only_a or only_b),
                    bug_kind=kind,
                    canonical_only_in_a=only_a,
                    canonical_only_in_b=only_b,
                )
            finally:
                baseline.close()

        if kind == "apr":
            if query_type == GENERATED_CYPHER_QUERY:
                return ReplayOutcome(
                    raw_bug_fired=False,
                    canonical_bug_fired=False,
                    bug_kind=None,
                    error="generated Cypher has no fixed APR replay partner",
                )
            partner = lookup_apr_partner(logical_query)
            if partner is None:
                return ReplayOutcome(
                    raw_bug_fired=False,
                    canonical_bug_fired=False,
                    bug_kind=None,
                    error=f"no APR partner for query type: {query_type!r}",
                )
            partner_query, canonical_query = partner
            builder = CypherQueryBuilder()
            extra = case_payload.get("extra") or {}
            max_hops = extra.get("max_hops") if isinstance(extra, dict) else None
            partner_cypher = _build_query(
                builder,
                partner_query,
                SubgraphRange(0, max(len(graph.nodes) - 1, 0)),
                case_payload.get("hint") or None,
                max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                case_extra=extra,
                graph=graph,
            )
            partner_result = QueryExecutor(adapter).execute(partner_cypher, partition)
            partner_rows = [_normalize_row(row) for row in partner_result.full.rows]
            try:
                APROracle().verify_pair(
                    full_rows,
                    partner_rows,
                    backend=self._backend,
                    query_a=logical_query,
                    query_b=partner_query,
                    canonical_query_type=canonical_query,
                )
            except APRViolation as violation:
                return ReplayOutcome(
                    raw_bug_fired=True,
                    canonical_bug_fired=True,
                    bug_kind=kind,
                    canonical_only_in_a=list(violation.only_in_a),
                    canonical_only_in_b=list(violation.only_in_b),
                )
            return ReplayOutcome(
                raw_bug_fired=False, canonical_bug_fired=False, bug_kind=None
            )

        if kind == "planner_diff":
            hints_by_backend = self._bug_payload.get("planner_diff")
            hint_info = None
            if isinstance(hints_by_backend, dict):
                maybe_backend = hints_by_backend.get(self._backend)
                if isinstance(maybe_backend, dict):
                    hint_info = maybe_backend
                else:
                    hint_info = next(
                        (v for v in hints_by_backend.values() if isinstance(v, dict)),
                        None,
                    )
            if not hint_info:
                return ReplayOutcome(
                    raw_bug_fired=False,
                    canonical_bug_fired=False,
                    bug_kind=None,
                    error="planner_diff payload has no replayable hints",
                )
            hint_a = str(hint_info.get("hint_a", "") or "")
            hint_b = str(hint_info.get("hint_b", "") or "")
            builder = CypherQueryBuilder()
            extra = case_payload.get("extra") or {}
            max_hops = extra.get("max_hops") if isinstance(extra, dict) else None
            subgraph_range = SubgraphRange(0, max(len(graph.nodes) - 1, 0))
            cypher_a = _build_query(
                builder,
                query_type,
                subgraph_range,
                hint_a or None,
                max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                case_extra=extra,
                graph=graph,
            )
            cypher_b = _build_query(
                builder,
                query_type,
                subgraph_range,
                hint_b or None,
                max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                case_extra=extra,
                graph=graph,
            )
            res_a = QueryExecutor(adapter).execute(cypher_a, partition)
            res_b = QueryExecutor(adapter).execute(cypher_b, partition)
            rows_a = [_normalize_row(row) for row in res_a.full.rows]
            rows_b = [_normalize_row(row) for row in res_b.full.rows]
            try:
                APROracle().verify_pair(
                    rows_a,
                    rows_b,
                    backend=self._backend,
                    query_a=logical_query,
                    query_b=logical_query,
                    canonical_query_type=logical_query,
                )
            except APRViolation as violation:
                return ReplayOutcome(
                    raw_bug_fired=True,
                    canonical_bug_fired=True,
                    bug_kind=kind,
                    canonical_only_in_a=list(violation.only_in_a),
                    canonical_only_in_b=list(violation.only_in_b),
                )
            return ReplayOutcome(
                raw_bug_fired=False, canonical_bug_fired=False, bug_kind=None
            )

        if kind == "partition_oracle":
            from autocutting.differential.partition_oracle import (
                duplicate_for_partition,
                find_wccs,
                subgraph_for_nodes,
                verify_partition,
            )

            eval_graph = graph
            adapter.load_graph(eval_graph)
            replay_full_rows = [
                _normalize_row(row)
                for row in adapter.run_query(cypher.text, cypher.parameters)
            ]
            wccs = [w for w in find_wccs(eval_graph) if len(w) >= 2]
            if len(wccs) < 2 and self._bug_payload.get("synthetic_partition"):
                eval_graph = duplicate_for_partition(graph)
                adapter.load_graph(eval_graph)
                replay_full_rows = [
                    _normalize_row(row)
                    for row in adapter.run_query(cypher.text, cypher.parameters)
                ]
                wccs = [w for w in find_wccs(eval_graph) if len(w) >= 2]
            if len(wccs) < 2:
                return ReplayOutcome(
                    raw_bug_fired=False,
                    canonical_bug_fired=False,
                    bug_kind=None,
                    error="partition_oracle replay has fewer than two WCCs",
                )
            block_rows: list[list[Any]] = []
            for nodes in wccs:
                adapter.load_graph(subgraph_for_nodes(eval_graph, nodes))
                block_rows.append(
                    [
                        _normalize_row(row)
                        for row in adapter.run_query(cypher.text, cypher.parameters)
                    ]
                )
            result = verify_partition(
                template=logical_query,
                backend=self._backend,
                full_rows=replay_full_rows,
                block_rows_per_wcc=block_rows,
                wccs=wccs,
                eps=1e-4,
            )
            return ReplayOutcome(
                raw_bug_fired=result.has_violations,
                canonical_bug_fired=result.has_violations,
                bug_kind=kind if result.has_violations else None,
            )

        if kind == "expected_result_oracle":
            extra = case_payload.get("extra") or {}
            expected = expected_rows(graph, logical_query, extra)
            missing, unexpected = diff_expected(expected, full_rows, logical_query)
            fired = bool(missing or unexpected)
            return ReplayOutcome(
                raw_bug_fired=fired,
                canonical_bug_fired=fired,
                bug_kind=kind if fired else None,
                canonical_only_in_a=missing,
                canonical_only_in_b=unexpected,
            )

        # Exception bugs are not deterministically reproducible per-row; just
        # report whether the pipeline now succeeds.
        if kind == "exception":
            return ReplayOutcome(
                raw_bug_fired=False, canonical_bug_fired=False, bug_kind=None
            )

        return ReplayOutcome(
            raw_bug_fired=False,
            canonical_bug_fired=False,
            bug_kind=None,
            error=f"unknown bug kind: {kind!r}",
        )


def _classify(replays: list[ReplayOutcome]) -> BugClassification:
    raw_hits = sum(1 for r in replays if r.raw_bug_fired)
    canon_hits = sum(1 for r in replays if r.canonical_bug_fired)
    if not replays:
        return BugClassification.gone
    if any(r.error and not r.raw_bug_fired for r in replays) and raw_hits == 0:
        return BugClassification.oracle_internal_error
    if raw_hits == 0:
        return BugClassification.gone
    if raw_hits > 0 and canon_hits == 0:
        return BugClassification.adapter_artifact
    if canon_hits == len(replays):
        return BugClassification.confirmed
    return BugClassification.flaky


def triage_bug(
    *,
    bug_payload: dict,
    bug_kind: str,
    bug_signature: str,
    backend_name: str,
    adapter_factory: AdapterFactory,
    replays: int = 5,
    perf_threshold: tuple[float, float] = (2.0, 500.0),
    shrink: bool = True,
    shrink_max_iters: int = 60,
) -> TriageReport:
    """Replay + (optionally) shrink a previously discovered bug."""
    case_payload: Mapping[str, Any] = bug_payload.get("case", {})
    if not case_payload:
        return TriageReport(
            signature=bug_signature,
            bug_kind=bug_kind,
            backend=backend_name,
            case={},
            replays=0,
            raw_hits=0,
            canonical_hits=0,
            classification=BugClassification.gone,
            notes=["bug payload had no case data"],
        )
    case_payload = dict(case_payload)

    replayer = Replayer(
        adapter_factory=adapter_factory,
        backend_name=backend_name,
        bug_kind=bug_kind,
        differential=bug_kind == "differential",
        perf_threshold=perf_threshold,
        bug_payload=bug_payload,
    )

    base_graph = FuzzRandomizer.regenerate_graph(case_payload)
    outcomes: list[ReplayOutcome] = []
    for _ in range(max(1, replays)):
        outcomes.append(replayer.replay(case_payload, base_graph))

    classification = _classify(outcomes)
    raw_hits = sum(1 for o in outcomes if o.raw_bug_fired)
    canon_hits = sum(1 for o in outcomes if o.canonical_bug_fired)

    notes: list[str] = []
    minimal_graph: PropertyGraph | None = None
    minimal_node_count: int | None = None

    if shrink and classification in {
        BugClassification.confirmed,
        BugClassification.flaky,
    }:
        from .shrinker import Shrinker

        def predicate(candidate_graph: PropertyGraph) -> bool:
            outcome = replayer.replay(case_payload, candidate_graph)
            return outcome.canonical_bug_fired

        shrunk = Shrinker(
            predicate=predicate, max_iters=shrink_max_iters
        ).shrink(base_graph)
        minimal_graph = shrunk.graph
        minimal_node_count = len(shrunk.graph.nodes)
        notes.append(
            f"shrink: {len(base_graph.nodes)} -> {minimal_node_count} nodes "
            f"after {shrunk.iterations} iterations"
        )

    return TriageReport(
        signature=bug_signature,
        bug_kind=bug_kind,
        backend=backend_name,
        case=case_payload,
        replays=len(outcomes),
        raw_hits=raw_hits,
        canonical_hits=canon_hits,
        classification=classification,
        minimal_graph=minimal_graph,
        minimal_node_count=minimal_node_count,
        notes=notes,
        outcomes=outcomes,
    )
