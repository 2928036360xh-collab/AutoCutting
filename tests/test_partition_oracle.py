"""Unit tests for the partition oracle.

Use small hand-built PropertyGraphs and synthetic per-backend rows so the
tests don't require a live GDS / MAGE server. We only verify the invariant
checkers themselves; live execution is covered by `scripts/smoke_gds.py`.
"""

from __future__ import annotations

from autocutting.differential.partition_oracle import (
    PartitionOracleResult,
    PartitionOracleViolation,
    duplicate_for_partition,
    lookup_partition_oracle_spec,
    find_wccs,
    subgraph_for_nodes,
    verify_partition,
)
from autocutting.graph_model import PropertyGraph


def _make_two_wcc_graph() -> PropertyGraph:
    g = PropertyGraph()
    for nid in ("a", "b", "c", "x", "y"):
        g.add_node(nid)
    g.add_edge("a", "b", "REL")
    g.add_edge("b", "c", "REL")
    g.add_edge("x", "y", "REL")
    return g


def _row(node_id: str, **kwargs):
    return {"node_id": node_id, **kwargs}


def test_find_wccs_two_components():
    g = _make_two_wcc_graph()
    wccs = sorted(find_wccs(g), key=len, reverse=True)
    assert len(wccs) == 2
    assert wccs[0] == {"a", "b", "c"}
    assert wccs[1] == {"x", "y"}


def test_find_wccs_singleton():
    g = PropertyGraph()
    g.add_node("a")
    g.add_node("b")
    wccs = find_wccs(g)
    assert sorted(map(len, wccs)) == [1, 1]


def test_subgraph_for_nodes_filters_edges():
    g = _make_two_wcc_graph()
    sub = subgraph_for_nodes(g, {"a", "b", "c"})
    assert set(sub.nodes) == {"a", "b", "c"}
    assert len(sub.edges) == 2  # only a-b, b-c, NOT x-y


def test_partition_oracle_skips_single_wcc():
    g = PropertyGraph()
    for nid in ("a", "b", "c"):
        g.add_node(nid)
    g.add_edge("a", "b", "REL")
    g.add_edge("b", "c", "REL")
    wccs = [w for w in find_wccs(g) if len(w) >= 2]
    result = verify_partition(
        template="gds_pagerank",
        backend="neo4j",
        full_rows=[_row("a", score=0.1), _row("b", score=0.2), _row("c", score=0.1)],
        block_rows_per_wcc=[],
        wccs=wccs,
    )
    assert result.skipped is True
    assert result.skip_reason == "single_wcc"
    assert not result.has_violations


def test_partition_oracle_pagerank_passes_when_eps_ok():
    g = _make_two_wcc_graph()
    wccs = [w for w in find_wccs(g) if len(w) >= 2]
    wccs.sort(key=lambda s: sorted(s))  # stable order
    full_rows = [
        _row("a", score=0.10), _row("b", score=0.20), _row("c", score=0.10),
        _row("x", score=0.15), _row("y", score=0.15),
    ]
    block_rows = [
        # WCC 0 (sorted: {a,b,c})
        [_row("a", score=0.100001), _row("b", score=0.20), _row("c", score=0.10)],
        # WCC 1 (sorted: {x,y})
        [_row("x", score=0.15), _row("y", score=0.15)],
    ]
    result = verify_partition(
        template="gds_pagerank",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
        eps=1e-3,
    )
    assert result.skipped is False
    assert not result.has_violations, result.violations


def test_partition_oracle_pagerank_flags_violation():
    g = _make_two_wcc_graph()
    wccs = [w for w in find_wccs(g) if len(w) >= 2]
    wccs.sort(key=lambda s: sorted(s))
    full_rows = [
        _row("a", score=0.10), _row("b", score=0.20), _row("c", score=0.10),
        _row("x", score=0.15), _row("y", score=0.15),
    ]
    # Block-side score for "b" is wildly off — this should be flagged.
    block_rows = [
        [_row("a", score=0.10), _row("b", score=0.99), _row("c", score=0.10)],
        [_row("x", score=0.15), _row("y", score=0.15)],
    ]
    result = verify_partition(
        template="gds_pagerank",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
        eps=1e-3,
    )
    assert result.has_violations
    assert any(v.node_id == "b" for v in result.violations)
    bad = next(v for v in result.violations if v.node_id == "b")
    assert bad.invariant == "per_node_eps_violation"
    assert bad.abs_diff is not None and bad.abs_diff > 0.5


def test_partition_oracle_triangle_count_integer_strict():
    g = _make_two_wcc_graph()
    wccs = [w for w in find_wccs(g) if len(w) >= 2]
    wccs.sort(key=lambda s: sorted(s))
    full_rows = [
        _row("a", triangleCount=0), _row("b", triangleCount=0), _row("c", triangleCount=0),
        _row("x", triangleCount=0), _row("y", triangleCount=0),
    ]
    # All zeros - no violations.
    block_rows = [
        [_row("a", triangleCount=0), _row("b", triangleCount=0), _row("c", triangleCount=0)],
        [_row("x", triangleCount=0), _row("y", triangleCount=0)],
    ]
    result = verify_partition(
        template="gds_triangle_count",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
    )
    assert not result.has_violations

    # Now flip one block-side count: same node but different integer value
    # => violation. (triangle count is determined by edges within the WCC,
    # so block subgraph must agree exactly.)
    block_rows[0][1] = _row("b", triangleCount=2)
    result = verify_partition(
        template="gds_triangle_count",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
    )
    assert result.has_violations
    bad = next(v for v in result.violations if v.node_id == "b")
    assert bad.invariant == "per_node_integer_mismatch"


def test_partition_oracle_wcc_same_component_implication():
    g = _make_two_wcc_graph()
    wccs = [w for w in find_wccs(g) if len(w) >= 2]
    wccs.sort(key=lambda s: sorted(s))
    # Full graph: two components, label them 0 and 1.
    full_rows = [
        {"node_id": "a", "component": 0},
        {"node_id": "b", "component": 0},
        {"node_id": "c", "component": 0},
        {"node_id": "x", "component": 1},
        {"node_id": "y", "component": 1},
    ]
    # Block-side: each WCC sees a single component. Component IDs differ
    # (Neo4j vs MAGE). The implication still holds: same-comp-in-block →
    # same-comp-in-full.
    block_rows = [
        [{"node_id": "a", "component": 7},
         {"node_id": "b", "component": 7},
         {"node_id": "c", "component": 7}],
        [{"node_id": "x", "component": 99},
         {"node_id": "y", "component": 99}],
    ]
    result = verify_partition(
        template="gds_wcc",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
    )
    assert not result.has_violations

    # Now break the invariant: in the block, "a" and "c" are reported in
    # the same component, but in the full graph they're in different
    # components. (Synthetic but illustrates the check.)
    full_rows_broken = [
        {"node_id": "a", "component": 0},
        {"node_id": "b", "component": 0},
        {"node_id": "c", "component": 88},  # split off
        {"node_id": "x", "component": 1},
        {"node_id": "y", "component": 1},
    ]
    result_broken = verify_partition(
        template="gds_wcc",
        backend="neo4j",
        full_rows=full_rows_broken,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
    )
    assert result_broken.has_violations
    assert any(
        v.invariant == "same_component_implication_violation"
        for v in result_broken.violations
    )


def test_partition_oracle_wcc_flags_missing_full_component_rows():
    wccs = [{"a", "b"}, {"x", "y"}]
    full_rows = [
        {"node_id": "a", "component": 0},
        {"node_id": "b", "component": 0},
    ]
    block_rows = [
        [{"node_id": "a", "component": 7},
         {"node_id": "b", "component": 7}],
        [{"node_id": "x", "component": 99},
         {"node_id": "y", "component": 99}],
    ]

    result = verify_partition(
        template="gds_wcc",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
    )

    assert result.has_violations
    assert any(
        v.invariant == "missing_node_in_result" and v.node_id in {"x", "y"}
        for v in result.violations
    )


def test_partition_oracle_wcc_flags_missing_block_component_rows():
    wccs = [{"a", "b"}, {"x", "y"}]
    full_rows = [
        {"node_id": "a", "component": 0},
        {"node_id": "b", "component": 0},
        {"node_id": "x", "component": 1},
        {"node_id": "y", "component": 1},
    ]
    block_rows = [
        [{"node_id": "a", "component": 7},
         {"node_id": "b", "component": 7}],
        [],
    ]

    result = verify_partition(
        template="gds_wcc",
        backend="neo4j",
        full_rows=full_rows,
        block_rows_per_wcc=block_rows,
        wccs=wccs,
    )

    assert result.has_violations
    assert any(
        v.invariant == "missing_node_in_result" and v.node_id in {"x", "y"}
        for v in result.violations
    )


def test_partition_oracle_result_exposes_spec_metadata():
    spec = lookup_partition_oracle_spec("gds_pagerank")
    assert spec is not None
    assert spec.cutting_mode == "lossless"
    assert spec.value_key == "score"

    result = verify_partition(
        template="gds_pagerank",
        backend="neo4j",
        full_rows=[_row("a", score=1.0), _row("b", score=1.0)],
        block_rows_per_wcc=[[_row("a", score=1.0)], [_row("b", score=1.0)]],
        wccs=[{"a"}, {"b"}],
    )

    assert result.spec == spec
    assert result.spec.to_payload()["compare"] == "eps_equal"


def test_unregistered_template_skipped():
    g = _make_two_wcc_graph()
    wccs = [w for w in find_wccs(g) if len(w) >= 2]
    result = verify_partition(
        template="path",  # not a partition-oracle template
        backend="neo4j",
        full_rows=[],
        block_rows_per_wcc=[],
        wccs=wccs,
    )
    assert result.skipped is True
    assert result.skip_reason == "template_not_registered"


def test_duplicate_for_partition_makes_two_wccs():
    g = PropertyGraph()
    for nid in ("n0", "n1", "n2"):
        g.add_node(nid, labels=("Person",), properties={"name": nid})
    g.add_edge("n0", "n1", "KNOWS", properties={"w": 1})
    g.add_edge("n1", "n2", "KNOWS")
    dup = duplicate_for_partition(g)
    # 2x nodes, 2x edges, two distinct WCCs.
    assert len(dup.nodes) == 6
    assert len(dup.edges) == 4
    wccs = sorted(find_wccs(dup), key=lambda s: sorted(s)[0])
    assert len(wccs) == 2
    assert {"n0", "n1", "n2"} in wccs
    assert {"n0_dup", "n1_dup", "n2_dup"} in wccs
    # Properties are preserved on the duplicate half.
    assert dup.nodes["n0_dup"].properties == {"name": "n0"}
    assert dup.nodes["n0_dup"].labels == ("Person",)
    # Edge properties survive too.
    dup_edges = [e for e in dup.edges if e.source == "n0_dup"]
    assert dup_edges and dup_edges[0].properties == {"w": 1}



# ===========================================================================
# Lossy partition oracle tests
# ===========================================================================

from autocutting.differential.partition_oracle import (  # noqa: E402
    LOSSY_PARTITION_ORACLE_SPECS,
    lookup_lossy_partition_oracle_spec,
    verify_partition_lossy,
)


def _path_row(edges):
    return {"path_edges": list(edges)}


def _tri_row(a, b, c):
    return {"a": a, "b": b, "c": c}


def _two_hop_row(s, mid, t):
    return {"s": s, "mid": mid, "t": t}


def _bowtie_row(center, a1, b1, a2, b2):
    return {"center": center, "a1": a1, "b1": b1, "a2": a2, "b2": b2}


def _scalar_row(value, key="edge_count"):
    return {key: value}


# --- lossy spec metadata --------------------------------------------------

def test_lossy_spec_registry_complete():
    """Every spec in the plan's P1 first batch is registered and proven."""
    expected = {"path", "var_path", "triangle", "two_hop_pairs",
                "apr_two_hop", "edge_count", "bowtie_count"}
    assert expected.issubset(set(LOSSY_PARTITION_ORACLE_SPECS))
    for tpl, spec in LOSSY_PARTITION_ORACLE_SPECS.items():
        assert spec.cutting_mode == "lossy", tpl
        assert spec.proof_note.strip(), f"missing proof for {tpl}"
        assert spec.result_shape in {
            "rowset", "scalar_count", "per_node_value",
            "component_map", "per_pair_value", "pair_set",
            "anchor_partner_set",
        }, tpl
        # Payload exposes the new fields.
        pl = spec.to_payload()
        assert "result_shape" in pl and "cut_impact" in pl and "proof_note" in pl


def test_lossy_oracle_refuses_spec_without_proof():
    from autocutting.differential.partition_oracle import PartitionOracleSpec
    bad = PartitionOracleSpec(
        template="bogus", invariant="lossy_rowset_bag_union",
        cutting_mode="lossy", result_shape="rowset",
        combine="bag_union", compare="equal",
        cut_impact="filter_cut_crossing_paths", proof_note="",
    )
    result = verify_partition_lossy(
        template="bogus", backend="neo4j",
        full_rows=[], block_rows_per_block=[[], []], cut_edges=[],
        spec=bad,
    )
    assert result.skipped
    assert result.skip_reason == "spec_missing_proof_note"


def test_lossy_oracle_unregistered_template_skipped():
    result = verify_partition_lossy(
        template="nope", backend="neo4j",
        full_rows=[], block_rows_per_block=[[], []], cut_edges=[],
    )
    assert result.skipped
    assert result.skip_reason == "template_not_registered_lossy"


def test_lossy_oracle_single_block_skipped():
    result = verify_partition_lossy(
        template="edge_count", backend="neo4j",
        full_rows=[_scalar_row(3)], block_rows_per_block=[[_scalar_row(3)]],
        cut_edges=[],
    )
    assert result.skipped
    assert result.skip_reason == "single_block"


# --- edge_count -----------------------------------------------------------

def test_lossy_edge_count_positive():
    # Graph: 3 intra-block edges in block 0, 2 in block 1, 1 cut edge.
    result = verify_partition_lossy(
        template="edge_count", backend="neo4j",
        full_rows=[_scalar_row(6)],
        block_rows_per_block=[[_scalar_row(3)], [_scalar_row(2)]],
        cut_edges=[("a", "x")],
    )
    assert not result.skipped
    assert not result.has_violations


def test_lossy_edge_count_violation():
    # Full reports 9 but blocks+cut only justify 6.
    result = verify_partition_lossy(
        template="edge_count", backend="neo4j",
        full_rows=[_scalar_row(9)],
        block_rows_per_block=[[_scalar_row(3)], [_scalar_row(2)]],
        cut_edges=[("a", "x")],
    )
    assert result.has_violations
    v = result.violations[0]
    assert v.invariant == "lossy_scalar_sum_plus_cut_violation"
    assert v.full_value == 9 and v.block_value == 6


def test_lossy_edge_count_cut_crossing_accounted():
    # Verify that varying cut count changes the expected sum.
    base_blocks = [[_scalar_row(3)], [_scalar_row(2)]]
    # 5 + 0 cut == 5 ; 5 + 3 cut == 8
    ok = verify_partition_lossy(
        template="edge_count", backend="neo4j",
        full_rows=[_scalar_row(8)],
        block_rows_per_block=base_blocks,
        cut_edges=[("a", "x"), ("b", "y"), ("c", "z")],
    )
    assert not ok.has_violations
    fail = verify_partition_lossy(
        template="edge_count", backend="neo4j",
        full_rows=[_scalar_row(5)],
        block_rows_per_block=base_blocks,
        cut_edges=[("a", "x"), ("b", "y"), ("c", "z")],
    )
    assert fail.has_violations


def test_lossy_edge_count_parallel_cut_edges_count_with_multiplicity():
    """Three parallel edges between the same endpoint pair must count as 3.

    Regression: previously ``_normalize_cut_edges`` collapsed them into a
    single ``frozenset({src, tgt})`` and ``add_cut_edge_count`` reported
    only 1 cut, falsely violating the invariant on parallel-edge graphs.
    """
    full = [_scalar_row(3)]
    blocks = [[_scalar_row(0)], [_scalar_row(0)]]
    parallel = [
        ("n0", "n1"),
        ("n0", "n1"),
        ("n0", "n1"),
    ]
    result = verify_partition_lossy(
        template="edge_count", backend="memgraph",
        full_rows=full,
        block_rows_per_block=blocks,
        cut_edges=parallel,
    )
    assert not result.has_violations, result.violations


# --- path ----------------------------------------------------------------

def test_lossy_path_positive():
    # Block 0 path a-b-c (intra), block 1 path x-y (intra). Full sees both.
    full = [
        _path_row([("a", "b"), ("b", "c")]),
        _path_row([("x", "y")]),
    ]
    blocks = [
        [_path_row([("a", "b"), ("b", "c")])],
        [_path_row([("x", "y")])],
    ]
    result = verify_partition_lossy(
        template="path", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_path_violation():
    # Full omits a row that a block produced — bag union mismatch.
    full = [_path_row([("a", "b"), ("b", "c")])]
    blocks = [
        [_path_row([("a", "b"), ("b", "c")])],
        [_path_row([("x", "y")])],
    ]
    result = verify_partition_lossy(
        template="path", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert result.has_violations
    assert any(
        v.invariant == "lossy_rowset_bag_union_violation"
        for v in result.violations
    )


def test_lossy_path_cut_crossing_filtered():
    # Full has an extra row that uses a cut edge (c, x). After filtering
    # cut-crossing rows from the full result it must match block bag union.
    full = [
        _path_row([("a", "b"), ("b", "c")]),
        _path_row([("a", "b"), ("b", "c"), ("c", "x"), ("x", "y")]),  # cut
        _path_row([("x", "y")]),
    ]
    blocks = [
        [_path_row([("a", "b"), ("b", "c")])],
        [_path_row([("x", "y")])],
    ]
    result = verify_partition_lossy(
        template="path", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("c", "x")],
    )
    assert not result.has_violations, result.violations


# --- var_path (same proof family; one spot-check) -------------------------

def test_lossy_var_path_cut_crossing_filtered():
    full = [
        _path_row([("a", "b")]),
        _path_row([("a", "b"), ("b", "x")]),  # uses cut
    ]
    blocks = [[_path_row([("a", "b")])], []]
    result = verify_partition_lossy(
        template="var_path", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "x")],
    )
    assert not result.has_violations


# --- triangle -------------------------------------------------------------

def test_lossy_triangle_positive():
    full = [_tri_row("a", "b", "c"), _tri_row("x", "y", "z")]
    blocks = [[_tri_row("a", "b", "c")], [_tri_row("x", "y", "z")]]
    result = verify_partition_lossy(
        template="triangle", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_triangle_violation():
    # Block emits a triangle that full does not — bag mismatch.
    full = [_tri_row("a", "b", "c")]
    blocks = [[_tri_row("a", "b", "c")], [_tri_row("x", "y", "z")]]
    result = verify_partition_lossy(
        template="triangle", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert result.has_violations


def test_lossy_triangle_cut_crossing_filtered():
    # Triangle (a, b, x) uses cut edge {b, x}; it should be removed from
    # the full bag before comparing with block union.
    full = [
        _tri_row("a", "b", "c"),
        _tri_row("a", "b", "x"),       # uses cut edge {b,x}
        _tri_row("x", "y", "z"),
    ]
    blocks = [
        [_tri_row("a", "b", "c")],
        [_tri_row("x", "y", "z")],
    ]
    result = verify_partition_lossy(
        template="triangle", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "x")],
    )
    assert not result.has_violations, result.violations


# --- two_hop_pairs --------------------------------------------------------

def test_lossy_two_hop_positive():
    full = [_two_hop_row("a", "b", "c"), _two_hop_row("x", "y", "z")]
    blocks = [
        [_two_hop_row("a", "b", "c")],
        [_two_hop_row("x", "y", "z")],
    ]
    result = verify_partition_lossy(
        template="two_hop_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_two_hop_violation():
    full = [_two_hop_row("a", "b", "c")]
    blocks = [
        [_two_hop_row("a", "b", "c")],
        [_two_hop_row("x", "y", "z")],
    ]
    result = verify_partition_lossy(
        template="two_hop_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert result.has_violations


def test_lossy_two_hop_cut_crossing_filtered():
    full = [
        _two_hop_row("a", "b", "c"),
        _two_hop_row("a", "b", "x"),     # second hop b->x is cut
        _two_hop_row("x", "y", "z"),
    ]
    blocks = [
        [_two_hop_row("a", "b", "c")],
        [_two_hop_row("x", "y", "z")],
    ]
    result = verify_partition_lossy(
        template="two_hop_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "x")],
    )
    assert not result.has_violations, result.violations


def test_lossy_apr_two_hop_uses_same_invariant():
    spec = lookup_lossy_partition_oracle_spec("apr_two_hop")
    assert spec is not None
    assert spec.invariant == "lossy_rowset_bag_union"
    assert spec.cut_impact == "filter_cut_crossing_two_hops"


# --- bowtie_count --------------------------------------------------------

def test_lossy_bowtie_positive():
    full = [_bowtie_row("c", "a1", "b1", "a2", "b2")]
    blocks = [[_bowtie_row("c", "a1", "b1", "a2", "b2")], []]
    result = verify_partition_lossy(
        template="bowtie_count", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_bowtie_violation():
    full = []
    blocks = [[_bowtie_row("c", "a1", "b1", "a2", "b2")], []]
    result = verify_partition_lossy(
        template="bowtie_count", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert result.has_violations


def test_lossy_bowtie_cut_crossing_filtered():
    # Bowtie centred at c uses edge (a1, b1). If (a1, b1) is a cut edge,
    # full will see the motif but it must be filtered before bag compare.
    full = [
        _bowtie_row("c", "a1", "b1", "a2", "b2"),  # cut-crossing via {a1,b1}
    ]
    blocks = [[], []]
    result = verify_partition_lossy(
        template="bowtie_count", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("a1", "b1")],
    )
    assert not result.has_violations


# --- existing lossless spec still exposes new fields ----------------------

def test_lossless_spec_payload_has_new_fields():
    spec = lookup_partition_oracle_spec("gds_pagerank")
    assert spec is not None
    pl = spec.to_payload()
    assert pl["result_shape"] == "per_node_value"
    assert pl["cut_impact"] == "none"
    assert pl["proof_note"] == ""


# --- shortest_path_len (Phase 2-1) ----------------------------------------

def _spl_row(s, t, length):
    return {"s": s, "t": t, "length": length}


def test_lossy_shortest_path_len_positive():
    """Full distance equals block distance when no cut shortcut exists."""
    full = [_spl_row("a", "b", 1), _spl_row("c", "d", 2)]
    blocks = [
        [_spl_row("a", "b", 1)],
        [_spl_row("c", "d", 2)],
    ]
    result = verify_partition_lossy(
        template="shortest_path_len", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "c")],
    )
    assert not result.has_violations


def test_lossy_shortest_path_len_full_shortcut_via_cut_edge_ok():
    """Full distance smaller than block distance is allowed (cut shortcut)."""
    # block_1 = {a,b,c} with a-b-c so a..c = 2 in block; full graph has cut
    # edge a-c making a..c = 1.
    full = [_spl_row("a", "c", 1), _spl_row("a", "b", 1), _spl_row("b", "c", 1)]
    blocks = [
        [_spl_row("a", "b", 1), _spl_row("b", "c", 1), _spl_row("a", "c", 2)],
        [],
    ]
    result = verify_partition_lossy(
        template="shortest_path_len", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("a", "c")],
    )
    assert not result.has_violations


def test_lossy_shortest_path_len_violation_full_longer_than_block():
    """Full distance > block distance is impossible — must flag violation."""
    full = [_spl_row("a", "b", 3)]
    blocks = [
        [_spl_row("a", "b", 1)],
        [],
    ]
    result = verify_partition_lossy(
        template="shortest_path_len", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    v = result.violations[0]
    assert v.invariant == "lossy_per_pair_monotone_le_violation"
    assert v.full_value == 3 and v.block_value == 1


def test_lossy_shortest_path_len_missing_pair_in_full_flags():
    """Pair witnessed by block but absent from full result is a violation."""
    full = []
    blocks = [[_spl_row("a", "b", 1)], []]
    result = verify_partition_lossy(
        template="shortest_path_len", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    assert result.violations[0].invariant == "missing_pair_in_full"


def test_lossy_shortest_path_len_undirected_canonicalisation():
    """Block emits (b,a) while full emits (a,b); both must map to the same pair."""
    full = [_spl_row("a", "b", 2)]
    blocks = [[_spl_row("b", "a", 2)], []]
    result = verify_partition_lossy(
        template="shortest_path_len", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert not result.has_violations


# --- reachable_pairs (Phase 2-2) ------------------------------------------

def _rp_row(s, t):
    return {"s": s, "t": t}


def test_lossy_reachable_pairs_positive():
    """Block pairs are subset of full pairs — no violation."""
    full = [_rp_row("a", "b"), _rp_row("c", "d"), _rp_row("a", "c")]
    blocks = [
        [_rp_row("a", "b")],
        [_rp_row("c", "d")],
    ]
    result = verify_partition_lossy(
        template="reachable_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "c")],
    )
    assert not result.has_violations


def test_lossy_reachable_pairs_full_superset_via_cut_edge_ok():
    """Full has extra pairs introduced by cut edges; that is sound."""
    full = [_rp_row("a", "b"), _rp_row("b", "c"), _rp_row("a", "c"),
            _rp_row("c", "d"), _rp_row("b", "d"), _rp_row("a", "d")]
    blocks = [
        [_rp_row("a", "b"), _rp_row("b", "c"), _rp_row("a", "c")],
        [_rp_row("c", "d")],
    ]
    result = verify_partition_lossy(
        template="reachable_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("c", "d")],
    )
    assert not result.has_violations


def test_lossy_reachable_pairs_violation_block_pair_missing_in_full():
    """Pair returned by a block but absent from full is impossible."""
    full = [_rp_row("a", "b")]
    blocks = [
        [_rp_row("a", "b"), _rp_row("c", "d")],
        [],
    ]
    result = verify_partition_lossy(
        template="reachable_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    invs = {v.invariant for v in result.violations}
    assert "lossy_pair_subset_violation" in invs
    bad = next(v for v in result.violations
               if v.invariant == "lossy_pair_subset_violation")
    assert bad.extra["s"] == "c" and bad.extra["t"] == "d"


def test_lossy_reachable_pairs_undirected_canonicalisation():
    """Block emits (b,a) while full emits (a,b); both must canonicalise."""
    full = [_rp_row("a", "b")]
    blocks = [[_rp_row("b", "a")], []]
    result = verify_partition_lossy(
        template="reachable_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_reachable_pairs_dedupes_within_block():
    """Duplicate rows in a block must not produce duplicate violations."""
    full = [_rp_row("a", "b")]
    blocks = [
        [_rp_row("c", "d"), _rp_row("c", "d"), _rp_row("d", "c")],
        [],
    ]
    result = verify_partition_lossy(
        template="reachable_pairs", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    # Three rows, one pair (canonical c<d), one violation.
    bad = [v for v in result.violations
           if v.invariant == "lossy_pair_subset_violation"]
    assert len(bad) == 1
    assert bad[0].extra["s"] == "c" and bad[0].extra["t"] == "d"


# --- node_degree (Phase 2-3 aggregate_monotone) -----------------------------

def _nd_row(nid, d):
    return {"node_id": nid, "degree": d}


def test_lossy_node_degree_positive():
    """Block degree equals full degree when no cut edge touches v."""
    full = [_nd_row("a", 2), _nd_row("b", 2), _nd_row("c", 2), _nd_row("d", 2)]
    blocks = [
        [_nd_row("a", 2), _nd_row("b", 2)],
        [_nd_row("c", 2), _nd_row("d", 2)],
    ]
    result = verify_partition_lossy(
        template="node_degree", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_node_degree_full_higher_due_to_cut_edge_ok():
    """Cut edges raise full_degree above block_degree — sound."""
    # b is in block 0 with neighbour a; cut edge (b,c) raises b's full degree
    # to 2 while block_degree(b)=1.
    full = [_nd_row("a", 1), _nd_row("b", 2), _nd_row("c", 2), _nd_row("d", 1)]
    blocks = [
        [_nd_row("a", 1), _nd_row("b", 1)],
        [_nd_row("c", 1), _nd_row("d", 1)],
    ]
    result = verify_partition_lossy(
        template="node_degree", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "c")],
    )
    assert not result.has_violations


def test_lossy_node_degree_violation_block_higher_than_full():
    """block_degree > full_degree is impossible — must flag violation."""
    full = [_nd_row("a", 1), _nd_row("b", 1)]
    blocks = [
        [_nd_row("a", 3)],
        [_nd_row("b", 1)],
    ]
    result = verify_partition_lossy(
        template="node_degree", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    v = next(x for x in result.violations
             if x.invariant == "lossy_per_node_monotone_ge_violation")
    assert v.node_id == "a" and v.full_value == 1 and v.block_value == 3


def test_lossy_node_degree_missing_node_in_full_flags():
    """Node in a block but absent from full result is a violation."""
    full = [_nd_row("a", 1)]
    blocks = [
        [_nd_row("a", 1)],
        [_nd_row("z", 1)],
    ]
    result = verify_partition_lossy(
        template="node_degree", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    invs = {v.invariant for v in result.violations}
    assert "missing_node_in_result" in invs


def test_lossy_node_degree_spec_registered_with_proof():
    spec = LOSSY_PARTITION_ORACLE_SPECS["node_degree"]
    assert spec.invariant == "lossy_per_node_monotone_ge"
    assert spec.value_key == "degree"
    assert spec.compare == "ge"
    assert spec.result_shape == "per_node_value"
    assert spec.proof_note.strip()


# --- optional_partner (Phase 2-4 null_padding_optional) --------------------

def _op_row(anchor, partner):
    return {"anchor": anchor, "partner": partner}


def test_lossy_optional_partner_positive_block_subset_of_full():
    full = [_op_row("a", "b"), _op_row("a", "c"), _op_row("b", "c"),
            _op_row("c", None), _op_row("d", None)]
    blocks = [
        [_op_row("a", "b"), _op_row("b", None), _op_row("c", None)],
        [_op_row("d", None)],
    ]
    result = verify_partition_lossy(
        template="optional_partner", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("b", "c"), ("a", "c")],
    )
    assert not result.has_violations


def test_lossy_optional_partner_null_in_block_real_in_full_ok():
    """NULL in block while full has a real partner is sound (cut edge)."""
    full = [_op_row("a", "b")]
    blocks = [
        [_op_row("a", None)],
        [_op_row("b", None)],
    ]
    result = verify_partition_lossy(
        template="optional_partner", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("a", "b")],
    )
    assert not result.has_violations


def test_lossy_optional_partner_block_partner_missing_from_full_flags():
    """Block returns a partner that does not exist in full — impossible."""
    full = [_op_row("a", None), _op_row("b", None)]
    blocks = [
        [_op_row("a", "b")],
        [_op_row("b", None)],
    ]
    result = verify_partition_lossy(
        template="optional_partner", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    v = next(x for x in result.violations
             if x.invariant == "lossy_partner_subset_violation")
    assert v.node_id == "a" and v.extra["partner"] == "b"


def test_lossy_optional_partner_anchor_missing_in_full_flags():
    """Anchor entirely absent from full means full_set is empty; any block
    partner is a violation."""
    full = [_op_row("a", "b")]
    blocks = [[_op_row("z", "a")], [_op_row("a", "b")]]
    result = verify_partition_lossy(
        template="optional_partner", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert result.has_violations
    assert any(v.invariant == "lossy_partner_subset_violation"
               and v.node_id == "z" for v in result.violations)


def test_lossy_optional_partner_spec_registered_with_proof():
    spec = LOSSY_PARTITION_ORACLE_SPECS["optional_partner"]
    assert spec.invariant == "lossy_partner_subset"
    assert spec.compare == "subset"
    assert spec.result_shape == "anchor_partner_set"
    assert spec.proof_note.strip()


def test_lossy_optional_partner_string_nan_partner_treated_as_null():
    """Regression: Kuzu serialises unmatched OPTIONAL MATCH partner as the
    string ``"nan"``. The verifier must treat that as NULL (no partner)
    instead of asserting ``"nan"`` ⊆ full partners. Was the root cause of
    Phase 2-4 sig 9fe5c532 false positive."""
    full = [_op_row("n0", "n1"), _op_row("n1", None)]
    blocks = [
        [_op_row("n0", "n1"), _op_row("n1", "nan")],  # "nan" must be NULL
    ]
    result = verify_partition_lossy(
        template="optional_partner", backend="kuzu",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_optional_partner_float_nan_partner_treated_as_null():
    """Regression: pyarrow/pandas float('nan') partner must be treated as
    NULL too (some adapters bypass stringification)."""
    full = [_op_row("a", "b")]
    blocks = [
        [_op_row("a", float("nan"))],
        [_op_row("b", None)],
        [_op_row("c", "None")],   # capitalised string "None"
        [_op_row("d", "NULL")],   # string "NULL"
    ]
    result = verify_partition_lossy(
        template="optional_partner", backend="kuzu",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("a", "b")],
    )
    assert not result.has_violations


# --- path_multiplicity (Phase 2-5) ----------------------------------------

def _pm_row(s, t, c):
    return {"s": s, "t": t, "path_count": c}


def test_lossy_path_multiplicity_block_equal_full_ok():
    full = [_pm_row("a", "b", 3), _pm_row("a", "c", 2)]
    blocks = [
        [_pm_row("a", "b", 3), _pm_row("a", "c", 2)],
        [_pm_row("d", "e", 1)],
    ]
    full = full + [_pm_row("d", "e", 1)]
    result = verify_partition_lossy(
        template="path_multiplicity", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert not result.has_violations


def test_lossy_path_multiplicity_block_less_than_full_ok():
    """Cut edges add paths to full -> full>block is fine."""
    full = [_pm_row("a", "b", 5)]
    blocks = [[_pm_row("a", "b", 2)], [_pm_row("c", "d", 1)]]
    full = full + [_pm_row("c", "d", 1)]
    result = verify_partition_lossy(
        template="path_multiplicity", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks,
        cut_edges=[("x", "y")],
    )
    assert not result.has_violations


def test_lossy_path_multiplicity_block_greater_than_full_flagged():
    full = [_pm_row("a", "b", 1)]
    blocks = [[_pm_row("a", "b", 4)], [_pm_row("c", "d", 0)]]
    full = full + [_pm_row("c", "d", 0)]
    result = verify_partition_lossy(
        template="path_multiplicity", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert result.has_violations
    v = result.violations[0]
    assert v.invariant == "lossy_per_pair_monotone_ge_violation"
    assert v.full_value == 1 and v.block_value == 4


def test_lossy_path_multiplicity_pair_missing_in_full_flagged():
    full = [_pm_row("a", "b", 2)]
    blocks = [[_pm_row("x", "y", 1)], [_pm_row("a", "b", 1)]]
    result = verify_partition_lossy(
        template="path_multiplicity", backend="neo4j",
        full_rows=full, block_rows_per_block=blocks, cut_edges=[],
    )
    assert result.has_violations
    assert any(v.invariant == "missing_pair_in_full" for v in result.violations)


def test_lossy_path_multiplicity_spec_registered():
    spec = LOSSY_PARTITION_ORACLE_SPECS["path_multiplicity"]
    assert spec.invariant == "lossy_per_pair_monotone_ge"
    assert spec.value_key == "path_count"
    assert spec.result_shape == "per_pair_value"
    assert spec.compare == "ge"
