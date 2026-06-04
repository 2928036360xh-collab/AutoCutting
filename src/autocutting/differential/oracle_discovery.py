"""Small-sample discovery for GSlicer-style partition oracle specs.

The production campaign still records bugs only from hand-vetted specs. This
module is the lower-risk half of the paper's Algorithm 1: run candidate
invariants on trusted small samples, keep only candidates that pass a threshold,
and report the discovered specs for curation or later registration.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


_NODE_KEYS = ("node_id", "id", "name")
_RESERVED_VALUE_KEYS = frozenset((*_NODE_KEYS, "component"))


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
