from __future__ import annotations

import json

from autocutting.adapters import NetworkXAdapter
from autocutting.differential.oracle_discovery import (
    OracleDiscoveryRunner,
    PartitionDiscoverySample,
    evaluate_relation_candidates,
    discover_partition_specs,
)


def _row(node_id: str, **kwargs):
    return {"node_id": node_id, **kwargs}


def _triangle_sample(delta: int = 0) -> PartitionDiscoverySample:
    return PartitionDiscoverySample(
        full_rows=[
            _row(f"a{delta}", triangleCount=1),
            _row(f"b{delta}", triangleCount=1),
            _row(f"x{delta}", triangleCount=0),
            _row(f"y{delta}", triangleCount=0),
        ],
        block_rows_per_wcc=[
            [_row(f"a{delta}", triangleCount=1), _row(f"b{delta}", triangleCount=1)],
            [_row(f"x{delta}", triangleCount=0), _row(f"y{delta}", triangleCount=0)],
        ],
        wccs=[{f"a{delta}", f"b{delta}"}, {f"x{delta}", f"y{delta}"}],
        template="gds_triangle_count",
        backend="neo4j",
    )


def test_discover_partition_specs_finds_repeated_lossless_specs():
    specs = discover_partition_specs(
        [_triangle_sample(0), _triangle_sample(1)],
        min_confirmations=2,
    )
    by_key = {(spec.invariant, spec.value_key): spec for spec in specs}

    assert ("node_domain_equal", None) in by_key
    assert ("row_count_sum_equal", None) in by_key
    triangle = by_key[("per_node_value_equal", "triangleCount")]
    assert triangle.compare == "exact_integer"
    assert triangle.confirmations == 2
    assert triangle.failures == 0


def test_discover_partition_specs_rejects_failing_value_candidate():
    sample = PartitionDiscoverySample(
        full_rows=[_row("a", score=0.1), _row("b", score=0.2)],
        block_rows_per_wcc=[[_row("a", score=0.1)], [_row("b", score=0.9)]],
        wccs=[{"a"}, {"b"}],
        template="gds_pagerank",
        backend="neo4j",
    )

    specs = discover_partition_specs([sample], min_confirmations=1)
    assert ("per_node_value_equal", "score") not in {
        (spec.invariant, spec.value_key) for spec in specs
    }
    assert ("node_domain_equal", None) in {
        (spec.invariant, spec.value_key) for spec in specs
    }


def test_discover_partition_specs_finds_component_implication():
    sample = PartitionDiscoverySample(
        full_rows=[
            _row("a", component=0),
            _row("b", component=0),
            _row("x", component=1),
            _row("y", component=1),
        ],
        block_rows_per_wcc=[
            [_row("a", component=7), _row("b", component=7)],
            [_row("x", component=99), _row("y", component=99)],
        ],
        wccs=[{"a", "b"}, {"x", "y"}],
    )

    specs = discover_partition_specs([sample], min_confirmations=1)
    component = next(
        spec for spec in specs if spec.invariant == "same_component_implication"
    )
    assert component.compare == "implication"
    assert component.value_key == "component"


def test_discover_partition_specs_enforces_confirmation_threshold():
    assert discover_partition_specs([_triangle_sample()], min_confirmations=2) == []


def test_evaluate_relation_candidates_records_failure_examples():
    outcomes = evaluate_relation_candidates(
        template="aggregate",
        backend="networkx",
        full_rows=[{"edge_count": 3}],
        block_rows_per_block=[[{"edge_count": 1}], [{"edge_count": 1}]],
        cut_edges=[],
        block_node_ids=[{"a"}, {"b"}],
        max_failure_examples=1,
    )

    scalar_sum = next(o for o in outcomes if o.relation == "scalar_sum_equal")

    assert scalar_sum.inferred_result_shape == "scalar"
    assert scalar_sum.passed is False
    assert scalar_sum.failure_example is not None
    assert scalar_sum.failure_example["full_rows"] == [{"edge_count": 3}]


def test_oracle_discovery_runner_writes_reviewable_candidates(tmp_path):
    out = tmp_path / "discovered_oracles.json"
    runner = OracleDiscoveryRunner(
        adapter_factory=NetworkXAdapter,
        backend="networkx",
        queries=("aggregate",),
        strategies=("k-way",),
        samples=3,
        master_seed=7,
        seed_min=6,
        seed_max=8,
        out=out,
    )

    report = runner.run()
    payload = json.loads(out.read_text(encoding="utf-8"))

    assert report["backend"] == "networkx"
    assert payload["backend"] == "networkx"
    assert payload["samples_attempted"] == 3
    assert any(
        c["template"] == "aggregate"
        and c["relation"] == "scalar_sum_plus_cut_edges"
        and c["samples_failed"] == 0
        for c in payload["candidates"]
    )
    assert payload["errors"] == []
