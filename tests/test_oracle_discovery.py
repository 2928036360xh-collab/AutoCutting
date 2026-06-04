from __future__ import annotations

from autocutting.differential.oracle_discovery import (
    PartitionDiscoverySample,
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
