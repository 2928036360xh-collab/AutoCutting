from __future__ import annotations

import random
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from autocutting.adapters.base import GraphAdapter
from autocutting.fuzz.campaign import _annotate, _build_query, _build_reproduction, _case_summary, _select_partitioner
from autocutting.fuzz.error_classifier import classify_exception
from autocutting.fuzz.multi_registry import SUBTRACTIVE_REDUCERS
from autocutting.fuzz.randomizer import FuzzRandomizer
from autocutting.graph_model import PropertyGraph
from autocutting.oracle import OracleViolation, SubtractiveOracle
from autocutting.partitioner.base import Partition, PartitionBlock
from autocutting.query_builder import (
    CypherQuery,
    CypherQueryBuilder,
    SubgraphRange,
    resolve_generated_query_type,
)
from autocutting.runtime.query_executor import ExecutionResult, PartitionExecutionReport


MUTATION_KINDS: frozenset[str] = frozenset(
    {
        "set_node_property",
        "remove_node_property",
        "set_node_label",
        "remove_node_label",
        "create_index",
        "drop_index",
    }
)


@dataclass(slots=True, frozen=True)
class MutationOp:
    kind: str
    node_id: str | None = None
    key: str | None = None
    value: Any = None
    label: str | None = None
    index_name: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in MUTATION_KINDS:
            raise ValueError(f"unsupported mutation kind: {self.kind!r}")

    def to_payload(self) -> dict[str, Any]:
        payload = {"kind": self.kind}
        for key in ("node_id", "key", "value", "label", "index_name"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "MutationOp":
        return cls(
            str(payload["kind"]),
            node_id=payload.get("node_id"),
            key=payload.get("key"),
            value=payload.get("value"),
            label=payload.get("label"),
            index_name=payload.get("index_name"),
        )


@dataclass(slots=True, frozen=True)
class MutationSequence:
    operations: tuple[MutationOp, ...]

    def __init__(self, operations: Iterable[MutationOp]) -> None:
        object.__setattr__(self, "operations", tuple(operations))

    def __iter__(self):
        return iter(self.operations)

    def __len__(self) -> int:
        return len(self.operations)

    def to_payload(self) -> list[dict[str, Any]]:
        return [op.to_payload() for op in self.operations]

    @classmethod
    def from_payload(cls, payload: Iterable[dict[str, Any]]) -> "MutationSequence":
        return cls(MutationOp.from_payload(op) for op in payload)


def generate_mutation_sequence(
    graph: PropertyGraph,
    *,
    seed: int,
    length: int = 4,
) -> MutationSequence:
    rng = random.Random(seed)
    node_ids = sorted(graph.nodes)
    if not node_ids:
        return MutationSequence([])
    property_keys = sorted(
        {key for node in graph.nodes.values() for key in node.properties}
        | {"stateful_score", "stateful_flag"}
    )
    labels = sorted({label for node in graph.nodes.values() for label in node.labels} | {"Stateful"})
    ops: list[MutationOp] = []
    kinds = (
        "set_node_property",
        "remove_node_property",
        "set_node_label",
        "remove_node_label",
        "create_index",
        "drop_index",
    )
    for index in range(max(0, int(length))):
        kind = rng.choice(kinds)
        node_id = rng.choice(node_ids)
        key = rng.choice(property_keys)
        label = rng.choice(labels)
        if kind == "set_node_property":
            ops.append(MutationOp(kind, node_id, key=key, value=rng.randint(-100, 100)))
        elif kind == "remove_node_property":
            ops.append(MutationOp(kind, node_id, key=key))
        elif kind == "set_node_label":
            ops.append(MutationOp(kind, node_id, label=label))
        elif kind == "remove_node_label":
            ops.append(MutationOp(kind, node_id, label=label))
        elif kind == "create_index":
            ops.append(
                MutationOp(
                    kind,
                    key=key,
                    label=label,
                    index_name=f"ac_stateful_{index}_{_safe_ident(label)}_{_safe_ident(key)}",
                )
            )
        else:
            ops.append(
                MutationOp(
                    kind,
                    key=key,
                    label=label,
                    index_name=f"ac_stateful_{index}_{_safe_ident(label)}_{_safe_ident(key)}",
                )
            )
    return MutationSequence(ops)


def apply_mutation_sequence_to_graph(
    graph: PropertyGraph,
    sequence: MutationSequence,
) -> PropertyGraph:
    mutated = graph.copy()
    for op in sequence:
        if op.kind in {"create_index", "drop_index"}:
            continue
        if op.node_id not in mutated.nodes:
            continue
        node = mutated.nodes[op.node_id]
        if op.kind == "set_node_property" and op.key is not None:
            node.properties[op.key] = op.value
        elif op.kind == "remove_node_property" and op.key is not None:
            node.properties.pop(op.key, None)
        elif op.kind == "set_node_label" and op.label is not None:
            labels = list(node.labels)
            if op.label not in labels:
                labels.append(op.label)
            node.labels = tuple(labels)
        elif op.kind == "remove_node_label" and op.label is not None:
            node.labels = tuple(label for label in node.labels if label != op.label)
    return mutated


def classify_mutation_error(message: str | None) -> str:
    text = (message or "").lower()
    if "not supported" in text or "unsupported" in text:
        return "unsupported_feature"
    return classify_exception(message)


def render_mutation(
    op: MutationOp,
    *,
    backend: str,
) -> tuple[str, dict[str, Any]] | None:
    if backend == "networkx":
        return None
    if backend == "kuzu" and op.kind in {"create_index", "drop_index"}:
        raise UnsupportedMutation(f"{backend} index mutation rendering is not supported")
    if op.kind == "set_node_property":
        return (
            f"MATCH (n {{node_id: $node_id}}) SET n.{_quote_ident(op.key)} = $value",
            {"node_id": op.node_id, "value": op.value},
        )
    if op.kind == "remove_node_property":
        return (
            f"MATCH (n {{node_id: $node_id}}) REMOVE n.{_quote_ident(op.key)}",
            {"node_id": op.node_id},
        )
    if op.kind == "set_node_label":
        return (
            f"MATCH (n {{node_id: $node_id}}) SET n:{_quote_label(op.label)}",
            {"node_id": op.node_id},
        )
    if op.kind == "remove_node_label":
        return (
            f"MATCH (n {{node_id: $node_id}}) REMOVE n:{_quote_label(op.label)}",
            {"node_id": op.node_id},
        )
    if op.kind == "create_index":
        name = _quote_ident(op.index_name or f"ac_stateful_{_safe_ident(op.key or 'prop')}")
        return (
            f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{_quote_label(op.label or 'Entity')}) "
            f"ON (n.{_quote_ident(op.key or 'node_id')})",
            {},
        )
    if op.kind == "drop_index":
        name = _quote_ident(op.index_name or f"ac_stateful_{_safe_ident(op.key or 'prop')}")
        return (f"DROP INDEX {name} IF EXISTS", {})
    return None


class UnsupportedMutation(RuntimeError):
    pass


class StatefulQueryExecutor:
    """Run a query after applying the same safe mutation sequence to full/blocks."""

    def __init__(self, adapter: GraphAdapter) -> None:
        self._adapter = adapter

    def execute(
        self,
        query: CypherQuery,
        partition: Partition,
        mutation_sequence: MutationSequence,
    ) -> PartitionExecutionReport:
        full_graph = self._graph_for_execution(partition.full_graph, mutation_sequence)
        full_rows = self._run_against(full_graph, query, mutation_sequence)
        report = PartitionExecutionReport(full=full_rows, blocks={})
        for block in partition.blocks:
            mutated_block = self._graph_for_execution(block.subgraph, mutation_sequence)
            block_partition = Partition(
                full_graph=mutated_block,
                blocks=[
                    PartitionBlock(
                        block_id=block.block_id,
                        subgraph=mutated_block,
                        node_ids=block.node_ids,
                    )
                ],
                cutting_edges=[],
            )
            block_result = self._run_against(
                block_partition.full_graph, query, mutation_sequence
            )
            report.blocks[block.block_id] = block_result
        return report

    def _graph_for_execution(
        self,
        graph: PropertyGraph,
        sequence: MutationSequence,
    ) -> PropertyGraph:
        if self._adapter.backend_name == "networkx":
            return apply_mutation_sequence_to_graph(graph, sequence)
        return graph

    def _run_against(
        self,
        graph: PropertyGraph,
        query: CypherQuery,
        sequence: MutationSequence,
    ) -> ExecutionResult:
        self._adapter.connect()
        self._adapter.load_graph(graph)
        if self._adapter.backend_name != "networkx":
            for op in sequence:
                rendered = render_mutation(op, backend=self._adapter.backend_name)
                if rendered is None:
                    continue
                text, params = rendered
                self._adapter.run_query(text, params)
        start = time.perf_counter()
        rows = self._adapter.run_query(query.text, query.parameters)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return ExecutionResult(
            rows=list(rows),
            elapsed_ms=elapsed_ms,
            backend=self._adapter.backend_name,
        )


class StatefulFuzzCampaign:
    def __init__(
        self,
        *,
        adapter_factories: dict[str, Any],
        queries: Iterable[str],
        strategies: Iterable[str],
        iterations: int,
        master_seed: int,
        seed_min: int,
        seed_max: int,
        out: str | Path,
    ) -> None:
        if not adapter_factories:
            raise ValueError("stateful fuzz needs at least one backend")
        self._factories = dict(adapter_factories)
        self._iterations = max(0, int(iterations))
        self._out = Path(out)
        self._bug_dir = self._out / "bugs"
        self._noise_dir = self._out / "noise"
        self._randomizer = FuzzRandomizer(
            master_seed=master_seed,
            seed_size_range=(seed_min, seed_max),
            block_range=(2, 3),
            strategies=tuple(strategies),
            queries=tuple(queries),
            small_case_rate=0.0,
        )

    def run(self) -> dict[str, int]:
        self._bug_dir.mkdir(parents=True, exist_ok=True)
        self._noise_dir.mkdir(parents=True, exist_ok=True)
        builder = CypherQueryBuilder()
        report = {"iterations": 0, "executed": 0, "noise": 0, "bugs": 0}
        for _ in range(self._iterations):
            case = self._randomizer.next_case()
            graph = case.graph.copy()
            max_subgraph_id = _annotate(graph)
            partition = _select_partitioner(
                case.strategy, case.blocks, num_nodes=len(graph.nodes)
            ).partition(graph)
            partition.assert_node_disjoint()
            extra = case.extra if isinstance(case.extra, dict) else {}
            max_hops = extra.get("max_hops")
            mutation_sequence = generate_mutation_sequence(
                graph, seed=case.rng_seed ^ 0x53544154, length=4
            )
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
            reproduction = _build_reproduction(graph, cypher, partition)
            reproduction["mutation_sequence"] = mutation_sequence.to_payload()
            base_payload = {
                "comparison": "stateful-partition",
                "case": _case_summary(case),
                "mutation_sequence": mutation_sequence.to_payload(),
                "reproduction": reproduction,
            }
            report["iterations"] += 1
            for backend, factory in self._factories.items():
                adapter = factory()
                try:
                    execution = StatefulQueryExecutor(adapter).execute(
                        cypher, partition, mutation_sequence
                    )
                    full_rows = [row for row in execution.full.rows]
                    block_rows = [
                        execution.blocks[block.block_id].rows
                        for block in partition.blocks
                        if block.block_id in execution.blocks
                    ]
                    report["executed"] += 1
                    violation_payload = self._verify_stateful_oracle(
                        logical_query,
                        full_rows,
                        block_rows,
                        [(edge.source, edge.target) for edge in partition.cutting_edges],
                    )
                    if violation_payload is not None:
                        payload = {
                            **base_payload,
                            "backend": backend,
                            "oracle_mode": "stateful_subtractive",
                            "stateful_violation": violation_payload,
                        }
                        self._dump(self._bug_dir, f"{case.case_id}-{backend}.json", payload)
                        report["bugs"] += 1
                except Exception as exc:  # noqa: BLE001
                    classification = classify_mutation_error(f"{type(exc).__name__}: {exc}")
                    payload = {
                        **base_payload,
                        "backend": backend,
                        "exception": "stateful_backend_failure",
                        "classification": classification,
                        "message": f"{type(exc).__name__}: {exc}",
                    }
                    self._dump(self._noise_dir, f"{case.case_id}-{backend}.json", payload)
                    report["noise"] += 1
                finally:
                    try:
                        adapter.close()
                    except Exception:
                        pass
        return report

    def _verify_stateful_oracle(
        self,
        query_type: str,
        full_rows: list[Any],
        block_rows: list[list[Any]],
        cutting_pairs: list[tuple[str, str]],
    ) -> dict[str, Any] | None:
        if query_type not in SUBTRACTIVE_REDUCERS:
            return None
        try:
            if len(block_rows) >= 2:
                SubtractiveOracle().verify_k_way(
                    full_rows,
                    block_rows,
                    cutting_pairs,
                    query_type=query_type,
                )
            elif block_rows:
                SubtractiveOracle().verify(
                    full_rows,
                    block_rows[0],
                    [],
                    cutting_pairs,
                    query_type=query_type,
                )
        except OracleViolation as exc:
            return {
                "query_type": exc.query_type,
                "missing_results": [str(item) for item in exc.missing_results],
                "unexpected_results": [str(item) for item in exc.unexpected_results],
                "cutting_edges": [list(edge) for edge in exc.cutting_edges],
            }
        return None

    @staticmethod
    def _dump(directory: Path, name: str, payload: dict[str, Any]) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )


def _safe_ident(value: str | None) -> str:
    text = str(value or "x")
    cleaned = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in text)
    return cleaned or "x"


def _quote_ident(value: str | None) -> str:
    return "`" + str(value or "x").replace("`", "``") + "`"


def _quote_label(value: str | None) -> str:
    return _quote_ident(value)
