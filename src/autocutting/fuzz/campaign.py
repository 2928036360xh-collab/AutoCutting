"""End-to-end fuzzing campaign loop.

The campaign drives the same metamorphic pipeline as ``autocutting detect`` but
in a tight loop, with:

* random graphs / strategies / queries / hints from :class:`FuzzRandomizer`
* a persistent :class:`FuzzCorpus` for execution history and bug deduplication
* a time-bounded or iteration-bounded budget (or unbounded ``forever`` mode)
* graceful Ctrl-C shutdown
* per-iteration sandboxing of backend exceptions so a flaky engine cannot kill
  the campaign
* optional differential testing against an in-process NetworkX baseline

The campaign deliberately does **not** use multiple OS threads for the inner
loop. Graph databases are easier to reason about with a single writer per
campaign; if you want parallelism, run several campaigns with disjoint corpora
against separate database instances.
"""

from __future__ import annotations

import json
import os
import signal
import shutil
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from autocutting.adapters import NetworkXAdapter
from autocutting.adapters.base import GraphAdapter
from autocutting.differential import DifferentialRunner
from autocutting.oracle import (
    OracleViolation,
    PerformanceOracle,
    PerformanceViolation,
    SubtractiveOracle,
)
from autocutting.partitioner import (
    GraphPartitioner,
    select_partitioner as _select_partitioner_factory,
)
from autocutting.query_builder import (
    GENERATED_CYPHER_QUERY,
    CypherGenerator,
    CypherQuery,
    CypherQueryBuilder,
    SubgraphRange,
    resolve_generated_query_type,
)
from autocutting.runtime import QueryExecutor
from autocutting.mutators.seed import AdaptiveSeedMutator

from .corpus import BugRecord, FuzzCorpus
from .gqs_lite import GQS_LITE_QUERIES, build_gqs_lite_query
from .multi_registry import SUBTRACTIVE_REDUCERS
from .randomizer import FuzzCase, FuzzRandomizer


AdapterFactory = Callable[[], GraphAdapter]


@dataclass(slots=True)
class FuzzIterationResult:
    case: FuzzCase
    backend: str
    bug_kind: str | None
    bug_signature: str | None
    new_bug: bool
    error: str | None
    full_rows: int
    block_rows: list[int]
    elapsed_ms_full: float
    elapsed_ms_blocks: list[float]
    suppressed_kind: str | None = None  # set when inline triage filters a bug
    triage_classification: str | None = None


@dataclass(slots=True)
class CampaignReport:
    iterations: int = 0
    bug_iterations: int = 0
    new_bugs: int = 0
    duplicate_bugs: int = 0
    errors: int = 0
    elapsed_seconds: float = 0.0
    bug_signatures: list[str] = field(default_factory=list)
    suppressed_false_positives: int = 0
    suppressed_flaky: int = 0
    triage_errors: int = 0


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
    graph: Any | None = None,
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
        return builder.build_multi_hop_path_query(
            subgraph_range,
            optimizer_hint=hint,
            max_hops=max_hops or 5,
        )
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
    if query_type == "edge_count":
        return builder.build_edge_count_query(subgraph_range, optimizer_hint=hint)
    if query_type == "bowtie_count":
        return builder.build_bowtie_motif_query(subgraph_range, optimizer_hint=hint)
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
    if query_type == "shortest_path_len":
        return builder.build_shortest_path_len_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 6
        )
    if query_type == "reachable_pairs":
        return builder.build_reachable_pairs_query(
            subgraph_range, optimizer_hint=hint, max_hops=max_hops or 6
        )
    if query_type == "node_degree":
        return builder.build_node_degree_query(subgraph_range, optimizer_hint=hint)
    if query_type == "optional_partner":
        return builder.build_optional_partner_query(subgraph_range, optimizer_hint=hint)
    if query_type == "path_multiplicity":
        return builder.build_path_multiplicity_query(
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
        return builder.build_gds_harmonic_centrality_query(subgraph_range, optimizer_hint=hint)
    raise ValueError(f"Unknown query type: {query_type!r}")


def _annotate(graph: Any) -> int:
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


def _is_process_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _cleanup_stale_instance_dirs(base_path: str | Path) -> int:
    """Remove leftover embedded-DB instance dirs from dead fuzzer processes."""

    base = Path(base_path)
    parent = base.parent if str(base.parent) else Path(".")
    prefix = f"{base.name}_inst_"
    current_pid = os.getpid()
    removed = 0
    for candidate in parent.glob(f"{prefix}*"):
        if not candidate.name.startswith(prefix):
            continue
        suffix = candidate.name[len(prefix) :]
        pid_text = suffix.split("_", 1)[0]
        try:
            owner_pid = int(pid_text)
        except ValueError:
            continue
        if owner_pid == current_pid or _is_process_running(owner_pid):
            continue
        try:
            if candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
            elif candidate.exists():
                candidate.unlink()
            removed += 1
        except OSError:
            continue
    return removed


class FuzzCampaign:
    def __init__(
        self,
        *,
        adapter_factories: dict[str, AdapterFactory],
        corpus: FuzzCorpus,
        randomizer: FuzzRandomizer | None = None,
        differential: bool = False,
        perf_threshold: tuple[float, float] = (2.0, 500.0),
        bug_dump_dir: str | Path | None = None,
        on_progress: Callable[[FuzzIterationResult, CampaignReport], None] | None = None,
        inline_triage: bool = False,
        triage_replays: int = 2,
        triage_keep_flaky: bool = False,
    ) -> None:
        if not adapter_factories:
            raise ValueError("FuzzCampaign needs at least one backend factory.")
        self._factories = dict(adapter_factories)
        self._corpus = corpus
        self._randomizer = randomizer or FuzzRandomizer()
        self._differential = differential
        self._perf_threshold = perf_threshold
        self._bug_dump_dir = Path(bug_dump_dir) if bug_dump_dir else None
        if self._bug_dump_dir is not None:
            self._bug_dump_dir.mkdir(parents=True, exist_ok=True)
        self._on_progress = on_progress
        self._stop = False
        self._adaptive = AdaptiveSeedMutator()
        self._inline_triage = inline_triage
        self._triage_replays = max(1, triage_replays)
        self._triage_keep_flaky = triage_keep_flaky

    def request_stop(self, *_: object) -> None:
        self._stop = True

    def run(
        self,
        *,
        max_iterations: int | None = None,
        max_seconds: float | None = None,
    ) -> CampaignReport:
        if max_iterations is None and max_seconds is None:
            # Default: a 10-minute soak so the user can always Ctrl-C earlier.
            max_seconds = 600.0

        previous_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self.request_stop)
        report = CampaignReport()
        start = time.time()
        try:
            while not self._stop:
                if max_iterations is not None and report.iterations >= max_iterations:
                    break
                if max_seconds is not None and (time.time() - start) >= max_seconds:
                    break
                case = self._randomizer.next_case()
                for backend_name in self._factories:
                    if self._stop:
                        break
                    iteration = self._run_one(case, backend_name)
                    report.iterations += 1
                    if iteration.error is not None:
                        report.errors += 1
                    if iteration.bug_kind is not None:
                        report.bug_iterations += 1
                        if iteration.new_bug:
                            report.new_bugs += 1
                            assert iteration.bug_signature is not None
                            report.bug_signatures.append(iteration.bug_signature)
                        else:
                            report.duplicate_bugs += 1
                    if iteration.suppressed_kind is not None:
                        if iteration.triage_classification == "adapter_artifact":
                            report.suppressed_false_positives += 1
                        elif iteration.triage_classification == "flaky":
                            report.suppressed_flaky += 1
                        elif iteration.triage_classification == "oracle_internal_error":
                            report.triage_errors += 1
                    if self._on_progress is not None:
                        self._on_progress(iteration, report)
        finally:
            signal.signal(signal.SIGINT, previous_handler)
            report.elapsed_seconds = time.time() - start
        return report

    def _run_one(self, case: FuzzCase, backend_name: str) -> FuzzIterationResult:
        adapter: GraphAdapter | None = None
        try:
            adapter = self._factories[backend_name]()
            return self._execute_pipeline(case, backend_name, adapter)
        except Exception as exc:  # noqa: BLE001
            tb = traceback.format_exc(limit=8)
            error_payload = {
                "exception": type(exc).__name__,
                "message": str(exc),
                "traceback": tb,
                "case": _case_summary(case),
                "backend": backend_name,
            }
            signature = FuzzCorpus.signature_for(
                bug_kind="exception",
                payload=[backend_name, type(exc).__name__, str(exc)[:200]],
            )
            new_bug = self._corpus.upsert_bug(
                BugRecord(
                    signature=signature,
                    bug_kind="exception",
                    backend=backend_name,
                    strategy=case.strategy,
                    query_type=case.query,
                    case_id=case.case_id,
                    payload=error_payload,
                )
            )
            self._corpus.record_execution(
                case_id=f"{case.case_id}@{backend_name}",
                backend=backend_name,
                strategy=case.strategy,
                query_type=case.query,
                blocks=case.blocks,
                seed_size=case.seed_size,
                topology=case.topology,
                hint=case.hint,
                bug_kind="exception",
                bug_signature=signature,
            )
            self._maybe_dump(signature, error_payload)
            return FuzzIterationResult(
                case=case,
                backend=backend_name,
                bug_kind="exception",
                bug_signature=signature,
                new_bug=new_bug,
                error=f"{type(exc).__name__}: {exc}",
                full_rows=0,
                block_rows=[],
                elapsed_ms_full=0.0,
                elapsed_ms_blocks=[],
            )
        finally:
            if adapter is not None:
                try:
                    adapter.close()
                except Exception:
                    pass

    def _execute_pipeline(
        self,
        case: FuzzCase,
        backend_name: str,
        adapter: GraphAdapter,
    ) -> FuzzIterationResult:
        graph = case.graph.copy()
        max_subgraph_id = _annotate(graph)
        partition = _select_partitioner(
            case.strategy, case.blocks, num_nodes=len(graph.nodes)
        ).partition(graph)
        partition.assert_node_disjoint()

        builder = CypherQueryBuilder()
        subgraph_range = SubgraphRange(0, max(max_subgraph_id, 0))
        max_hops = case.extra.get("max_hops") if isinstance(case.extra, dict) else None
        cypher = _build_query(
            builder,
            case.query,
            subgraph_range,
            case.hint or None,
            max_hops=int(max_hops) if isinstance(max_hops, int) else None,
            case_extra=case.extra,
            graph=graph,
        )
        logical_query = resolve_generated_query_type(case.query, case.extra)

        executor = QueryExecutor(adapter)
        execution = executor.execute(cypher, partition)

        full_rows = [_normalize_row(row) for row in execution.full.rows]
        block_rows = [
            [_normalize_row(row) for row in execution.blocks[block.block_id].rows]
            for block in partition.blocks
        ]
        block_times = [
            execution.blocks[block.block_id].elapsed_ms for block in partition.blocks
        ]
        cutting_pairs = [(edge.source, edge.target) for edge in partition.cutting_edges]

        bug_kind: str | None = None
        bug_payload: dict[str, Any] | None = None

        try:
            if logical_query in SUBTRACTIVE_REDUCERS and len(block_rows) >= 2:
                SubtractiveOracle().verify_k_way(
                    full_rows, block_rows, cutting_pairs, query_type=logical_query
                )
            elif logical_query in SUBTRACTIVE_REDUCERS and block_rows:
                SubtractiveOracle().verify(
                    full_rows, block_rows[0], [], cutting_pairs, query_type=logical_query
                )
        except OracleViolation as violation:
            bug_kind = "subtractive_oracle"
            bug_payload = {
                "missing": [str(item) for item in violation.missing_results],
                "unexpected": [str(item) for item in violation.unexpected_results],
                "cutting_edges": [list(edge) for edge in violation.cutting_edges],
                "case": _case_summary(case),
                "backend": backend_name,
                "reproduction": _build_reproduction(graph, cypher, partition),
            }

        if bug_kind is None:
            perf_factor, perf_slack = self._perf_threshold
            try:
                PerformanceOracle(
                    threshold_factor=perf_factor, slack_ms=perf_slack
                ).verify(execution.full.elapsed_ms, block_times)
            except PerformanceViolation as violation:
                bug_kind = "performance_oracle"
                bug_payload = {
                    "message": str(violation),
                    "full_ms": execution.full.elapsed_ms,
                    "block_ms": block_times,
                    "case": _case_summary(case),
                    "backend": backend_name,
                    "reproduction": _build_reproduction(graph, cypher, partition),
                }

        if (
            bug_kind is None
            and self._differential
            and backend_name != "networkx"
            and case.query != GENERATED_CYPHER_QUERY
        ):
            baseline = NetworkXAdapter()
            try:
                runner = DifferentialRunner(
                    {backend_name: adapter, "networkx-baseline": baseline}
                )
                results = runner.run_full_graph(
                    graph, cypher.text, cypher.parameters
                )
                normalized = {
                    name: [_normalize_row(row) for row in rows]
                    for name, rows in results.items()
                }
                discrepancies = runner.diff_results(normalized, query_type=logical_query)
                if discrepancies:
                    bug_kind = "differential"
                    bug_payload = {
                        # Names that make the SUT vs baseline distinction explicit
                        # so the bug-dir does not look like the bug "belongs to"
                        # whichever backend was set as `backend_a`.
                        "suspected_sut": backend_name,
                        "baseline": "networkx-baseline",
                        "comparison": f"{backend_name} vs networkx-baseline",
                        "discrepancies": [
                            {
                                "backend_a": d.backend_a,
                                "backend_b": d.backend_b,
                                "only_in_a": [str(x) for x in d.only_in_a],
                                "only_in_b": [str(x) for x in d.only_in_b],
                            }
                            for d in discrepancies
                        ],
                        "case": _case_summary(case),
                        "reproduction": _build_reproduction(graph, cypher, partition),
                    }
            finally:
                baseline.close()

        # Adaptive feedback regardless of bug-or-not so the queue keeps growing.
        self._adaptive.register_observation(
            cutting_strategy=case.strategy,
            optimizer_hint=case.hint or "default",
            cutting_parameters={
                "blocks": len(partition.blocks),
                "seed_size": case.seed_size,
            },
            new_feature_signatures=[
                f"sig:{edge.source}->{edge.target}"
                for edge in partition.cutting_edges
            ]
            or [f"sig:none:{case.topology}"],
        )

        new_bug = False
        signature: str | None = None
        triage_classification: str | None = None
        suppressed_kind: str | None = None
        if bug_kind is not None and bug_payload is not None:
            # Optional inline triage: only persist bugs that survive replay.
            # This makes the on-disk bug-dir an "almost-only-TP" set so the
            # user doesn't need a separate triage pass.
            if self._inline_triage and bug_kind != "exception":
                triage_classification = self._inline_triage_classify(
                    case=case, backend_name=backend_name, bug_kind=bug_kind
                )
                bug_payload["inline_triage"] = {
                    "classification": triage_classification,
                    "replays": self._triage_replays,
                }
                drop_classes = {"adapter_artifact", "gone", "oracle_internal_error"}
                if not self._triage_keep_flaky:
                    drop_classes.add("flaky")
                if triage_classification in drop_classes:
                    suppressed_kind = bug_kind
                    bug_kind = None  # do not persist or count as bug
                    bug_payload = None
            # confirmed classifications keep going through dump;
            # oracle_internal_error is dropped because it represents a
            # harness-side limitation (e.g. subtractive oracle cannot model
            # cross-partition paths for var_path queries) rather than a real
            # SUT defect, and would otherwise flood the bug-dir.

        if bug_kind is not None and bug_payload is not None:
            signature = FuzzCorpus.signature_for(
                bug_kind=bug_kind,
                payload=[
                    backend_name,
                    case.strategy,
                    case.query,
                    sorted(bug_payload.get("missing", [])) if bug_kind == "subtractive_oracle" else None,
                    sorted(bug_payload.get("unexpected", [])) if bug_kind == "subtractive_oracle" else None,
                    bug_payload.get("message") if bug_kind == "performance_oracle" else None,
                    [
                        (d["backend_a"], d["backend_b"], sorted(d["only_in_a"]), sorted(d["only_in_b"]))
                        for d in bug_payload.get("discrepancies", [])
                    ]
                    if bug_kind == "differential"
                    else None,
                ],
            )
            # For differential bugs, record the comparison rather than just the SUT
            # so downstream consumers know both sides at a glance.
            record_backend = (
                f"{backend_name}-vs-networkx-baseline"
                if bug_kind == "differential"
                else backend_name
            )
            new_bug = self._corpus.upsert_bug(
                BugRecord(
                    signature=signature,
                    bug_kind=bug_kind,
                    backend=record_backend,
                    strategy=case.strategy,
                    query_type=case.query,
                    case_id=case.case_id,
                    payload=bug_payload,
                )
            )
            self._maybe_dump(signature, bug_payload)

        self._corpus.record_execution(
            case_id=f"{case.case_id}@{backend_name}",
            backend=backend_name,
            strategy=case.strategy,
            query_type=case.query,
            blocks=len(partition.blocks),
            seed_size=case.seed_size,
            topology=case.topology,
            hint=case.hint,
            bug_kind=bug_kind,
            bug_signature=signature,
        )

        return FuzzIterationResult(
            case=case,
            backend=backend_name,
            bug_kind=bug_kind,
            bug_signature=signature,
            new_bug=new_bug,
            error=None,
            full_rows=len(full_rows),
            block_rows=[len(rows) for rows in block_rows],
            elapsed_ms_full=execution.full.elapsed_ms,
            elapsed_ms_blocks=block_times,
            suppressed_kind=suppressed_kind,
            triage_classification=triage_classification,
        )

    def _inline_triage_classify(
        self, *, case: FuzzCase, backend_name: str, bug_kind: str
    ) -> str:
        """Replay the bug N times with a fresh adapter and return the class.

        Returns one of: confirmed | flaky | gone | adapter_artifact |
        oracle_internal_error. Errors during triage degrade to
        ``oracle_internal_error`` so a broken triage never silently drops
        bugs.
        """
        try:
            from autocutting.triage.replay import (  # local import: cycle safety
                BugClassification,
                Replayer,
                _classify,
            )
        except Exception:
            return "oracle_internal_error"
        try:
            replayer = Replayer(
                adapter_factory=self._factories[backend_name],
                backend_name=backend_name,
                bug_kind=bug_kind,
                differential=bug_kind == "differential",
                perf_threshold=self._perf_threshold,
            )
            case_payload = _case_summary(case)
            outcomes = [
                replayer.replay(case_payload, case.graph.copy())
                for _ in range(self._triage_replays)
            ]
            return _classify(outcomes).value
        except Exception:
            return "oracle_internal_error"

    def _maybe_dump(self, signature: str, payload: dict[str, Any]) -> None:
        if self._bug_dump_dir is None:
            return
        target = self._bug_dump_dir / f"{signature}.json"
        if target.exists():
            return
        target.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )


def _case_summary(case: FuzzCase) -> dict[str, Any]:
    return {
        "case_id": case.case_id,
        "topology": case.topology,
        "seed_size": case.seed_size,
        "strategy": case.strategy,
        "blocks": case.blocks,
        "query": case.query,
        "hint": case.hint,
        "rng_seed": case.rng_seed,
        "extra": case.extra,
    }


def _safe_var(node_id: str) -> str:
    return "v_" + "".join(ch if ch.isalnum() else "_" for ch in node_id)


def _graph_to_cypher_create(graph: Any) -> str:
    """Emit a single CREATE statement that rebuilds the exact graph."""
    parts: list[str] = []
    for node in graph.nodes.values():
        labels = "".join(f":{label}" for label in node.labels)
        props_items = [
            f"node_id: {json.dumps(node.node_id)}",
            *[
                f"{key}: {json.dumps(value, default=str)}"
                for key, value in node.properties.items()
            ],
        ]
        parts.append(
            f"({_safe_var(node.node_id)}{labels} {{{', '.join(props_items)}}})"
        )
    for edge in graph.edges:
        edge_props = ""
        if edge.properties:
            kv = ", ".join(
                f"{k}: {json.dumps(v, default=str)}" for k, v in edge.properties.items()
            )
            edge_props = f" {{{kv}}}"
        parts.append(
            f"({_safe_var(edge.source)})-[:{edge.edge_type}{edge_props}]->({_safe_var(edge.target)})"
        )
    return "CREATE " + ",\n       ".join(parts) if parts else "// empty graph"


def _build_reproduction(graph: Any, cypher: Any, partition: Any) -> dict[str, Any]:
    """Self-contained reproduction recipe for a bug.

    Embeds: (1) Cypher CREATE for the exact graph used, (2) the query text
    plus parameters, (3) per-block node assignment and cutting edges from
    the partitioner. With this block alone a human (or another oracle) can
    reproduce the buggy execution without re-running the fuzzer.
    """
    blocks_summary = []
    for block in partition.blocks:
        blocks_summary.append(
            {
                "block_id": block.block_id,
                "node_ids": list(block.node_ids),
                "node_count": len(block.node_ids),
            }
        )
    return {
        "create_cypher": _graph_to_cypher_create(graph),
        "query_cypher": cypher.text,
        "query_parameters": dict(cypher.parameters),
        "graph_summary": {
            "node_count": len(graph.nodes),
            "edge_count": len(list(graph.edges)),
        },
        "partition": {
            "block_count": len(partition.blocks),
            "blocks": blocks_summary,
            "cutting_edges": [
                {"source": e.source, "target": e.target, "type": e.edge_type}
                for e in partition.cutting_edges
            ],
        },
    }


def make_default_factories(
    backends: Sequence[str],
    *,
    bolt_uri: str | None = None,
    bolt_user: str | None = None,
    bolt_password: str | None = None,
    memgraph_uri: str | None = None,
    memgraph_user: str | None = None,
    memgraph_password: str | None = None,
    kuzu_path: str | None = None,
    falkor_host: str | None = None,
    falkor_port: int | None = None,
    falkor_graph: str | None = None,
    falkor_password: str | None = None,
    neug_path: str | None = None,
    ladybug_path: str | None = None,
) -> dict[str, AdapterFactory]:
    """Convenience helper used by both the CLI and integration tests."""

    factories: dict[str, AdapterFactory] = {}
    for backend in backends:
        if backend == "networkx":
            factories[backend] = NetworkXAdapter
        elif backend == "neo4j":
            from autocutting.adapters import Neo4jAdapter

            uri = bolt_uri or "bolt://localhost:7687"
            user = bolt_user or "neo4j"
            password = bolt_password or "neo4j"
            factories[backend] = lambda u=uri, us=user, pw=password: Neo4jAdapter(
                uri=u, username=us, password=pw
            )
        elif backend == "memgraph":
            from autocutting.adapters import MemgraphAdapter

            # Memgraph MUST use its own bolt endpoint, distinct from Neo4j;
            # falling back to bolt_uri silently makes the "memgraph" backend
            # connect to Neo4j and corrupts every cross-engine differential.
            uri = memgraph_uri or "bolt://localhost:7688"
            user = memgraph_user if memgraph_user is not None else ""
            password = memgraph_password if memgraph_password is not None else ""
            factories[backend] = lambda u=uri, us=user, pw=password: MemgraphAdapter(
                uri=u, username=us, password=pw
            )
        elif backend == "kuzu":
            from autocutting.adapters import KuzuAdapter
            import itertools as _it

            base = kuzu_path or "./.kuzu_db"
            _counter = _it.count()
            _cleanup_stale_instance_dirs(base)

            class _EphemeralKuzuAdapter(KuzuAdapter):
                """Wipes its own database directory on close.

                The fuzz harness creates a fresh adapter per iteration and
                immediately calls ``close()`` after the run, so this keeps
                disk usage bounded while still isolating engine state across
                iterations (which Kuzu otherwise corrupts via catalog churn).
                """

                def close(self) -> None:  # type: ignore[override]
                    super().close()
                    shutil.rmtree(self._database_path, ignore_errors=True)

            def _kuzu_factory(base_path: str = base) -> KuzuAdapter:
                idx = next(_counter)
                instance_path = f"{base_path}_inst_{os.getpid()}_{idx}"
                shutil.rmtree(instance_path, ignore_errors=True)
                return _EphemeralKuzuAdapter(instance_path)

            factories[backend] = _kuzu_factory
        elif backend == "falkordb":
            from autocutting.adapters import FalkorDBAdapter

            host = falkor_host or "localhost"
            port = int(falkor_port or 6379)
            graph = falkor_graph or "autocut"
            pw = falkor_password
            factories[backend] = lambda h=host, p=port, g=graph, w=pw: FalkorDBAdapter(
                host=h, port=p, graph_name=g, password=w
            )
        elif backend == "neug":
            from autocutting.adapters import NeuGAdapter

            path = neug_path or "./.neug_db"
            factories[backend] = lambda p=path: NeuGAdapter(p)
        elif backend == "ladybug":
            from autocutting.adapters import LadybugAdapter

            path = ladybug_path or "./.ladybug_db"
            factories[backend] = lambda p=path: LadybugAdapter(p)
        else:
            raise ValueError(f"Unknown backend: {backend!r}")
    return factories
