"""Small-sample discovery for GSlicer-style partition oracle specs.

The production campaign still records bugs only from hand-vetted specs. This
module is the lower-risk half of the paper's Algorithm 1: run candidate
invariants on trusted small samples, keep only candidates that pass a threshold,
and report the discovered specs for curation or later registration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


_NODE_KEYS = ("node_id", "id", "name")
_RESERVED_VALUE_KEYS = frozenset((*_NODE_KEYS, "component"))
_RELATIONS = (
    "bag_union_equal",
    "scalar_sum_equal",
    "scalar_sum_plus_cut_edges",
    "subset",
    "superset",
    "per_node_equal",
    "per_node_monotone_ge",
    "per_node_monotone_le",
    "same_component_implication",
)
_NOISE_CLASSES = {
    "backend_unavailable",
    "parser_error",
    "unsupported_feature",
    "resource_limit",
    "timeout",
}


@dataclass(slots=True, frozen=True)
class PartitionDiscoverySample:
    full_rows: list[Any]
    block_rows_per_wcc: list[list[Any]]
    wccs: list[set[str]]
    template: str | None = None
    backend: str | None = None
    cutting_mode: str = "lossless"


@dataclass(slots=True, frozen=True)
class DiscoveredPartitionSpec:
    invariant: str
    value_key: str | None = None
    cutting_mode: str = "lossless"
    combine: str = "wcc_block_restriction"
    compare: str = "equal"
    confirmations: int = 0
    samples: int = 0
    failures: int = 0
    eps: float | None = None
    source: str = "discovered"

    def to_payload(self) -> dict[str, Any]:
        return {
            "invariant": self.invariant,
            "value_key": self.value_key,
            "cutting_mode": self.cutting_mode,
            "combine": self.combine,
            "compare": self.compare,
            "confirmations": self.confirmations,
            "samples": self.samples,
            "failures": self.failures,
            "eps": self.eps,
            "source": self.source,
        }


@dataclass(slots=True, frozen=True)
class RelationCandidateOutcome:
    template: str
    relation: str
    backend: str
    passed: bool
    inferred_result_shape: str
    value_key: str | None = None
    cut_edges_used: bool = False
    failure_example: dict[str, Any] | None = None


@dataclass(slots=True)
class RelationCandidateStats:
    template: str
    relation: str
    backend: str
    value_key: str | None
    inferred_result_shape: str
    cut_edges_used: bool
    samples_total: int = 0
    samples_passed: int = 0
    samples_failed: int = 0
    failure_examples: list[dict[str, Any]] | None = None

    def observe(
        self,
        outcome: RelationCandidateOutcome,
        *,
        max_failure_examples: int,
    ) -> None:
        self.samples_total += 1
        if outcome.passed:
            self.samples_passed += 1
            return
        self.samples_failed += 1
        if outcome.failure_example is None:
            return
        if self.failure_examples is None:
            self.failure_examples = []
        if len(self.failure_examples) < max_failure_examples:
            self.failure_examples.append(outcome.failure_example)

    def to_payload(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "relation": self.relation,
            "backend": self.backend,
            "value_key": self.value_key,
            "samples_total": self.samples_total,
            "samples_passed": self.samples_passed,
            "samples_failed": self.samples_failed,
            "failure_examples": list(self.failure_examples or []),
            "inferred_result_shape": self.inferred_result_shape,
            "cut_edges_used": self.cut_edges_used,
        }


@dataclass(slots=True, frozen=True)
class _CandidateOutcome:
    invariant: str
    value_key: str | None
    cutting_mode: str
    combine: str
    compare: str
    eps: float | None
    passed: bool


@dataclass(slots=True)
class _CandidateStats:
    invariant: str
    value_key: str | None
    cutting_mode: str
    combine: str
    compare: str
    eps: float | None
    confirmations: int = 0
    samples: int = 0
    failures: int = 0

    def observe(self, passed: bool) -> None:
        self.samples += 1
        if passed:
            self.confirmations += 1
        else:
            self.failures += 1

    def to_spec(self) -> DiscoveredPartitionSpec:
        return DiscoveredPartitionSpec(
            invariant=self.invariant,
            value_key=self.value_key,
            cutting_mode=self.cutting_mode,
            combine=self.combine,
            compare=self.compare,
            confirmations=self.confirmations,
            samples=self.samples,
            failures=self.failures,
            eps=self.eps,
        )


class OracleDiscoveryRunner:
    """Mine reviewable full-vs-block relation candidates on random samples."""

    def __init__(
        self,
        *,
        adapter_factory: Any,
        backend: str,
        queries: Iterable[str],
        strategies: Iterable[str],
        samples: int,
        master_seed: int,
        seed_min: int,
        seed_max: int,
        out: str | Path,
        block_range: tuple[int, int] = (2, 3),
        max_failure_examples: int = 3,
    ) -> None:
        if samples < 1:
            raise ValueError("samples must be >= 1")
        if seed_min < 3 or seed_max < seed_min:
            raise ValueError("seed range must satisfy 3 <= min <= max")
        self._adapter_factory = adapter_factory
        self._backend = backend
        self._queries = tuple(q.strip() for q in queries if q and q.strip())
        self._strategies = tuple(s.strip() for s in strategies if s and s.strip())
        if not self._queries:
            raise ValueError("queries must be non-empty")
        if not self._strategies:
            raise ValueError("strategies must be non-empty")
        self._samples = int(samples)
        self._out = Path(out)
        self._max_failure_examples = max(0, int(max_failure_examples))
        from autocutting.fuzz.randomizer import FuzzRandomizer

        self._randomizer = FuzzRandomizer(
            master_seed=master_seed,
            seed_size_range=(seed_min, seed_max),
            block_range=block_range,
            strategies=self._strategies,
            queries=self._queries,
            small_case_rate=0.0,
        )

    def run(self) -> dict[str, Any]:
        from autocutting.fuzz.campaign import _annotate, _build_query, _select_partitioner
        from autocutting.fuzz.error_classifier import classify_exception
        from autocutting.query_builder import (
            CypherQueryBuilder,
            SubgraphRange,
            resolve_generated_query_type,
        )
        from autocutting.runtime import QueryExecutor

        builder = CypherQueryBuilder()
        stats: dict[
            tuple[str, str, str, str | None, str, bool],
            RelationCandidateStats,
        ] = {}
        errors: list[dict[str, Any]] = []
        evaluated = 0

        for _ in range(self._samples):
            case = self._randomizer.next_case()
            adapter: Any | None = None
            try:
                adapter = self._adapter_factory()
                graph = case.graph.copy()
                max_subgraph_id = _annotate(graph)
                partition = _select_partitioner(
                    case.strategy,
                    case.blocks,
                    num_nodes=len(graph.nodes),
                ).partition(graph)
                partition.assert_node_disjoint()
                extra = case.extra if isinstance(case.extra, dict) else {}
                max_hops = extra.get("max_hops")
                cypher = _build_query(
                    builder,
                    case.query,
                    SubgraphRange(0, max(max_subgraph_id, 0)),
                    case.hint or None,
                    max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                    case_extra=extra,
                    graph=graph,
                )
                logical_query = resolve_generated_query_type(case.query, extra)
                execution = QueryExecutor(adapter).execute_many(
                    {"primary": cypher},
                    partition,
                    block_query_keys={"primary"},
                )["primary"]
                block_rows = [
                    execution.blocks[block.block_id].rows
                    for block in partition.blocks
                    if block.block_id in execution.blocks
                ]
                outcomes = evaluate_relation_candidates(
                    template=logical_query,
                    backend=self._backend,
                    full_rows=execution.full.rows,
                    block_rows_per_block=block_rows,
                    cut_edges=partition.cutting_edges,
                    block_node_ids=[set(block.node_ids) for block in partition.blocks],
                    max_failure_examples=self._max_failure_examples,
                )
                for outcome in outcomes:
                    key = (
                        outcome.template,
                        outcome.relation,
                        outcome.backend,
                        outcome.value_key,
                        outcome.inferred_result_shape,
                        outcome.cut_edges_used,
                    )
                    if key not in stats:
                        stats[key] = RelationCandidateStats(
                            template=outcome.template,
                            relation=outcome.relation,
                            backend=outcome.backend,
                            value_key=outcome.value_key,
                            inferred_result_shape=outcome.inferred_result_shape,
                            cut_edges_used=outcome.cut_edges_used,
                            failure_examples=[],
                        )
                    stats[key].observe(
                        outcome,
                        max_failure_examples=self._max_failure_examples,
                    )
                evaluated += 1
            except Exception as exc:  # noqa: BLE001
                classification = classify_exception(f"{type(exc).__name__}: {exc}")
                errors.append(
                    {
                        "case_id": case.case_id,
                        "template": case.query,
                        "logical_query": (
                            resolve_generated_query_type(case.query, case.extra)
                            if isinstance(case.extra, dict)
                            else case.query
                        ),
                        "strategy": case.strategy,
                        "backend": self._backend,
                        "classification": classification,
                        "message": f"{type(exc).__name__}: {exc}",
                        "oracle_failure": classification not in _NOISE_CLASSES,
                    }
                )
            finally:
                if adapter is not None:
                    try:
                        adapter.close()
                    except Exception:
                        pass

        payload = {
            "backend": self._backend,
            "queries": list(self._queries),
            "strategies": list(self._strategies),
            "relations": list(_RELATIONS),
            "samples_attempted": self._samples,
            "samples_evaluated": evaluated,
            "candidates": [
                stat.to_payload()
                for stat in sorted(
                    stats.values(),
                    key=lambda s: (
                        s.template,
                        s.relation,
                        s.value_key or "",
                        s.cut_edges_used,
                    ),
                )
            ],
            "errors": errors,
        }
        self._out.parent.mkdir(parents=True, exist_ok=True)
        self._out.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        return payload


def evaluate_relation_candidates(
    *,
    template: str,
    backend: str,
    full_rows: list[Any],
    block_rows_per_block: list[list[Any]],
    cut_edges: Any,
    block_node_ids: list[set[str]] | None = None,
    max_failure_examples: int = 3,
) -> list[RelationCandidateOutcome]:
    """Evaluate the fixed relation grid for one full/block execution sample."""
    full = [_row_to_dict(row) for row in full_rows]
    blocks = [[_row_to_dict(row) for row in rows] for rows in block_rows_per_block]
    flat_blocks = [row for rows in blocks for row in rows]
    result_shape = _infer_result_shape(full, flat_blocks)
    cut_count = _cut_edge_count(cut_edges)
    node_ids = block_node_ids or []
    outcomes: list[RelationCandidateOutcome] = []

    def add(
        relation: str,
        passed: bool,
        *,
        value_key: str | None = None,
        shape: str | None = None,
        cut_edges_used: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        outcomes.append(
            RelationCandidateOutcome(
                template=template,
                relation=relation,
                backend=backend,
                value_key=value_key,
                passed=passed,
                inferred_result_shape=shape or result_shape,
                cut_edges_used=cut_edges_used,
                failure_example=(
                    None
                    if passed or max_failure_examples <= 0
                    else _failure_example(full, blocks, cut_edges, details)
                ),
            )
        )

    full_counter = _row_counter(full)
    block_counter = _row_counter(flat_blocks)
    add(
        "bag_union_equal",
        full_counter == block_counter,
        details={
            "full_count": sum(full_counter.values()),
            "block_count": sum(block_counter.values()),
        },
    )
    add(
        "subset",
        _counter_subset(block_counter, full_counter),
        details={"orientation": "bag_union_blocks_subset_full"},
    )
    add(
        "superset",
        _counter_subset(full_counter, block_counter),
        details={"orientation": "bag_union_blocks_superset_full"},
    )

    for value_key in _scalar_keys(full, blocks):
        full_value = _scalar_value(full, value_key)
        block_sum = sum(_scalar_value(rows, value_key) for rows in blocks)
        add(
            "scalar_sum_equal",
            full_value == block_sum,
            value_key=value_key,
            shape="scalar",
            details={"full_value": full_value, "block_sum": block_sum},
        )
        add(
            "scalar_sum_plus_cut_edges",
            full_value == block_sum + cut_count,
            value_key=value_key,
            shape="scalar",
            cut_edges_used=True,
            details={
                "full_value": full_value,
                "block_sum": block_sum,
                "cut_edge_count": cut_count,
            },
        )

    for value_key in _per_node_value_keys(full, blocks):
        full_index = _index_rows(full)
        passed_equal = True
        passed_ge = True
        passed_le = True
        compared = 0
        for nodes, rows in zip(node_ids, blocks):
            block_index = _index_rows(rows)
            for node_id in nodes:
                if (
                    node_id not in full_index
                    or node_id not in block_index
                    or value_key not in full_index[node_id]
                    or value_key not in block_index[node_id]
                ):
                    passed_equal = passed_ge = passed_le = False
                    continue
                full_value = full_index[node_id][value_key]
                block_value = block_index[node_id][value_key]
                compared += 1
                passed_equal = passed_equal and _jsonable(full_value) == _jsonable(block_value)
                ge_ok, le_ok = _numeric_monotone(full_value, block_value)
                passed_ge = passed_ge and ge_ok
                passed_le = passed_le and le_ok
        if compared:
            add("per_node_equal", passed_equal, value_key=value_key, shape="per_node")
            add("per_node_monotone_ge", passed_ge, value_key=value_key, shape="per_node")
            add("per_node_monotone_le", passed_le, value_key=value_key, shape="per_node")

    component = _same_component_relation(full, blocks, node_ids)
    if component is not None:
        add(
            "same_component_implication",
            component,
            value_key="component",
            shape="component_map",
            details={"orientation": "block_implies_full"},
        )
    return outcomes


def discover_partition_specs(
    samples: Iterable[PartitionDiscoverySample],
    *,
    min_confirmations: int = 3,
    eps: float = 1e-4,
    max_failures: int = 0,
) -> list[DiscoveredPartitionSpec]:
    """Return candidate specs that repeatedly hold on partition samples.

    The candidates intentionally stay simple and composable: node-domain
    equality, row-count sum equality, per-node value equality, and component
    implication. That mirrors the paper's low-cardinality candidate grid while
    keeping this helper independent of any live database adapter.
    """
    if min_confirmations < 1:
        raise ValueError("min_confirmations must be >= 1")
    if max_failures < 0:
        raise ValueError("max_failures must be >= 0")

    stats: dict[tuple[str, str | None, str, str, str, float | None], _CandidateStats] = {}
    for sample in samples:
        for outcome in _candidate_outcomes(sample, eps=eps):
            key = (
                outcome.invariant,
                outcome.value_key,
                outcome.cutting_mode,
                outcome.combine,
                outcome.compare,
                outcome.eps,
            )
            if key not in stats:
                stats[key] = _CandidateStats(
                    invariant=outcome.invariant,
                    value_key=outcome.value_key,
                    cutting_mode=outcome.cutting_mode,
                    combine=outcome.combine,
                    compare=outcome.compare,
                    eps=outcome.eps,
                )
            stats[key].observe(outcome.passed)

    discovered = [
        stat.to_spec()
        for stat in stats.values()
        if stat.confirmations >= min_confirmations and stat.failures <= max_failures
    ]
    return sorted(discovered, key=lambda spec: (spec.invariant, spec.value_key or ""))


def _candidate_outcomes(
    sample: PartitionDiscoverySample,
    *,
    eps: float,
) -> list[_CandidateOutcome]:
    expected_nodes = set().union(*sample.wccs) if sample.wccs else set()
    if not expected_nodes:
        return []

    outcomes: list[_CandidateOutcome] = []
    full_counts = _node_counts(sample.full_rows, expected_nodes)
    block_counts = _block_node_counts(sample.block_rows_per_wcc, sample.wccs)
    if full_counts or block_counts:
        outcomes.append(
            _CandidateOutcome(
                invariant="node_domain_equal",
                value_key=None,
                cutting_mode=sample.cutting_mode,
                combine="union_block_node_domains",
                compare="equal",
                eps=None,
                passed=(set(full_counts) == expected_nodes and set(block_counts) == expected_nodes),
            )
        )
        outcomes.append(
            _CandidateOutcome(
                invariant="row_count_sum_equal",
                value_key=None,
                cutting_mode=sample.cutting_mode,
                combine="sum_block_row_counts",
                compare="equal",
                eps=None,
                passed=(sum(full_counts.values()) == sum(block_counts.values())),
            )
        )

    outcomes.extend(_per_node_value_outcomes(sample, expected_nodes, eps=eps))
    component = _same_component_implication_outcome(sample)
    if component is not None:
        outcomes.append(component)
    return outcomes


def _row_to_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return row
    if hasattr(row, "data") and callable(row.data):
        try:
            return dict(row.data())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(row, "_asdict"):
        try:
            return dict(row._asdict())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(row, "keys"):
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _node_id_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in _NODE_KEYS:
            if key in value:
                return str(value[key])
    return str(value)


def _row_node_id(row: dict[str, Any]) -> str | None:
    for key in _NODE_KEYS:
        if key in row:
            return _node_id_of(row[key])
    return None


def _index_rows(rows: list[Any]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        data = _row_to_dict(row)
        node_id = _row_node_id(data)
        if node_id is not None:
            indexed[node_id] = data
    return indexed


def _node_counts(rows: list[Any], expected_nodes: set[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        node_id = _row_node_id(_row_to_dict(row))
        if node_id in expected_nodes:
            counts[node_id] = counts.get(node_id, 0) + 1
    return counts


def _block_node_counts(block_rows: list[list[Any]], wccs: list[set[str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for nodes, rows in zip(wccs, block_rows):
        for node_id, count in _node_counts(rows, nodes).items():
            counts[node_id] = counts.get(node_id, 0) + count
    return counts


def _per_node_value_outcomes(
    sample: PartitionDiscoverySample,
    expected_nodes: set[str],
    *,
    eps: float,
) -> list[_CandidateOutcome]:
    all_rows = list(sample.full_rows)
    for rows in sample.block_rows_per_wcc:
        all_rows.extend(rows)
    keys = sorted({
        key
        for row in all_rows
        for key in _row_to_dict(row)
        if key not in _RESERVED_VALUE_KEYS
    })
    full_index = _index_rows(sample.full_rows)
    outcomes: list[_CandidateOutcome] = []
    for value_key in keys:
        pairs: list[tuple[Any, Any]] = []
        missing = False
        for nodes, block_rows in zip(sample.wccs, sample.block_rows_per_wcc):
            block_index = _index_rows(block_rows)
            for node_id in nodes:
                full_row = full_index.get(node_id)
                block_row = block_index.get(node_id)
                if (
                    full_row is None
                    or block_row is None
                    or value_key not in full_row
                    or value_key not in block_row
                ):
                    missing = True
                    break
                pairs.append((full_row[value_key], block_row[value_key]))
            if missing:
                break
        if not pairs:
            continue
        compare = _compare_kind(pairs)
        passed = not missing and all(_values_equal(a, b, compare=compare, eps=eps) for a, b in pairs)
        outcomes.append(
            _CandidateOutcome(
                invariant="per_node_value_equal",
                value_key=value_key,
                cutting_mode=sample.cutting_mode,
                combine="wcc_block_restriction",
                compare=compare,
                eps=eps if compare == "eps_equal" else None,
                passed=passed,
            )
        )
    return outcomes


def _compare_kind(pairs: list[tuple[Any, Any]]) -> str:
    if all(_is_integer(a) and _is_integer(b) for a, b in pairs):
        return "exact_integer"
    if all(_is_number(a) and _is_number(b) for a, b in pairs):
        return "eps_equal"
    return "equal"


def _values_equal(a: Any, b: Any, *, compare: str, eps: float) -> bool:
    if compare == "exact_integer":
        return int(a) == int(b)
    if compare == "eps_equal":
        try:
            return abs(float(a) - float(b)) <= eps
        except (TypeError, ValueError):
            return False
    return a == b


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _component_partition(rows: list[Any]) -> dict[str, frozenset[str]]:
    groups: dict[Any, list[str]] = {}
    for row in rows:
        data = _row_to_dict(row)
        node_id = _row_node_id(data)
        if node_id is None or "component" not in data:
            continue
        groups.setdefault(data["component"], []).append(node_id)
    partition: dict[str, frozenset[str]] = {}
    for members in groups.values():
        member_set = frozenset(members)
        for member in members:
            partition[member] = member_set
    return partition


def _same_component_implication_outcome(
    sample: PartitionDiscoverySample,
) -> _CandidateOutcome | None:
    full_partition = _component_partition(sample.full_rows)
    block_partitions = [_component_partition(rows) for rows in sample.block_rows_per_wcc]
    if not full_partition and not any(block_partitions):
        return None

    passed = True
    for nodes, block_partition in zip(sample.wccs, block_partitions):
        for node_id in nodes:
            block_group = block_partition.get(node_id)
            full_group = full_partition.get(node_id)
            if block_group is None or full_group is None:
                passed = False
                break
            if any(other != node_id and other not in full_group for other in block_group):
                passed = False
                break
        if not passed:
            break

    return _CandidateOutcome(
        invariant="same_component_implication",
        value_key="component",
        cutting_mode=sample.cutting_mode,
        combine="same_component_in_block_implies_same_component_in_full",
        compare="implication",
        eps=None,
        passed=passed,
    )


def _infer_result_shape(full_rows: list[dict[str, Any]], block_rows: list[dict[str, Any]]) -> str:
    rows = full_rows + block_rows
    if not rows:
        return "empty"
    if all(len(row) == 1 and all(_is_number(value) for value in row.values()) for row in rows):
        return "scalar"
    if all(_row_node_id(row) is not None for row in rows):
        if any("component" in row for row in rows):
            return "component_map"
        return "per_node"
    return "rowset"


def _row_counter(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        key = json.dumps(_jsonable(row), sort_keys=True, default=str)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _counter_subset(left: dict[str, int], right: dict[str, int]) -> bool:
    return all(count <= right.get(key, 0) for key, count in left.items())


def _scalar_keys(
    full_rows: list[dict[str, Any]],
    block_rows: list[list[dict[str, Any]]],
) -> list[str]:
    if len(full_rows) != 1 or any(len(rows) != 1 for rows in block_rows):
        return []
    keys = set(full_rows[0])
    for rows in block_rows:
        keys &= set(rows[0])
    return sorted(
        key
        for key in keys
        if _is_number(full_rows[0][key])
        and all(_is_number(rows[0][key]) for rows in block_rows)
    )


def _scalar_value(rows: list[dict[str, Any]], key: str) -> int | float:
    if not rows:
        return 0
    value = rows[0].get(key, 0)
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return value
    return 0


def _per_node_value_keys(
    full_rows: list[dict[str, Any]],
    block_rows: list[list[dict[str, Any]]],
) -> list[str]:
    all_rows = list(full_rows)
    for rows in block_rows:
        all_rows.extend(rows)
    if not all_rows or not all(_row_node_id(row) is not None for row in all_rows):
        return []
    return sorted(
        {
            key
            for row in all_rows
            for key in row
            if key not in _RESERVED_VALUE_KEYS
        }
    )


def _numeric_monotone(full_value: Any, block_value: Any) -> tuple[bool, bool]:
    if not _is_number(full_value) or not _is_number(block_value):
        return False, False
    return float(full_value) >= float(block_value), float(full_value) <= float(block_value)


def _same_component_relation(
    full_rows: list[dict[str, Any]],
    block_rows: list[list[dict[str, Any]]],
    block_node_ids: list[set[str]],
) -> bool | None:
    full_partition = _component_partition(full_rows)
    block_partitions = [_component_partition(rows) for rows in block_rows]
    if not full_partition and not any(block_partitions):
        return None
    for nodes, block_partition in zip(block_node_ids, block_partitions):
        for node_id in nodes:
            block_group = block_partition.get(node_id)
            full_group = full_partition.get(node_id)
            if block_group is None or full_group is None:
                return False
            if any(other != node_id and other not in full_group for other in block_group):
                return False
    return True


def _cut_edge_count(cut_edges: Any) -> int:
    if not cut_edges:
        return 0
    try:
        return len(cut_edges)
    except TypeError:
        return sum(1 for _ in cut_edges)


def _failure_example(
    full_rows: list[dict[str, Any]],
    block_rows: list[list[dict[str, Any]]],
    cut_edges: Any,
    details: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "full_rows": [_jsonable(row) for row in full_rows[:5]],
        "block_rows_per_block": [
            [_jsonable(row) for row in rows[:5]]
            for rows in block_rows[:3]
        ],
        "cut_edges": _serialize_cut_edges(cut_edges)[:10],
        "details": _jsonable(details or {}),
    }


def _serialize_cut_edges(cut_edges: Any) -> list[Any]:
    out: list[Any] = []
    if not cut_edges:
        return out
    for edge in cut_edges:
        if hasattr(edge, "source") and hasattr(edge, "target"):
            out.append(
                {
                    "source": str(edge.source),
                    "target": str(edge.target),
                    "type": getattr(edge, "edge_type", None),
                }
            )
        elif isinstance(edge, dict):
            out.append(_jsonable(edge))
        elif isinstance(edge, (tuple, list)):
            out.append([_jsonable(value) for value in edge])
        else:
            out.append(str(edge))
    return out


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(val) for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, set):
        return sorted(_jsonable(item) for item in value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "node_id"):
        return str(value.node_id)
    return str(value)
