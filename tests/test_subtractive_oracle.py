import pytest

from autocutting.oracle import OracleViolation, SubtractiveOracle


class _FalkorNode:
    def __init__(self, node_id: str) -> None:
        self.properties = {"node_id": node_id}


class _FalkorPath:
    def __init__(self, *node_ids: str) -> None:
        self._nodes = [_FalkorNode(node_id) for node_id in node_ids]

    def nodes(self) -> list[_FalkorNode]:
        return list(self._nodes)


def test_path_oracle_accepts_falkordb_path_objects() -> None:
    oracle = SubtractiveOracle()
    row = {
        "start": _FalkorNode("a"),
        "finish": _FalkorNode("b"),
        "path": _FalkorPath("a", "b"),
    }

    oracle.verify([row], [row], [], [("x", "y")], query_type="path")


def test_verify_accepts_exact_subtractive_decomposition() -> None:
    oracle = SubtractiveOracle()
    full_result = [
        {"pair": ("a", "b"), "path": ["a", "m", "b"]},
        {"pair": ("a", "c"), "path": ["a", "x", "c"]},
        {"pair": ("b", "d"), "path": ["b", "y", "d"]},
    ]
    g1_result = [{"pair": ("a", "c"), "path": ["a", "x", "c"]}]
    g2_result = [{"pair": ("b", "d"), "path": ["b", "y", "d"]}]
    cutting_edges = [("m", "b")]

    oracle.verify(full_result, g1_result, g2_result, cutting_edges, query_type="path")


def test_path_oracle_canonicalizes_kuzu_path_rows() -> None:
    oracle = SubtractiveOracle()
    full_result = [
        {
            "start": {"node_id": "a", "labels": ["N"]},
            "finish": {"node_id": "b", "labels": ["N"]},
            "path": {
                "_nodes": [
                    {"node_id": "a", "labels": ["N"]},
                    {"node_id": "b", "labels": ["N"]},
                ],
                "_rels": [{"edge_type": "REL"}],
            },
        },
        {
            "start": {"node_id": "c", "labels": ["N"]},
            "finish": {"node_id": "d", "labels": ["N"]},
            "path": {
                "_nodes": [
                    {"node_id": "c", "labels": ["N"]},
                    {"node_id": "d", "labels": ["N"]},
                ],
                "_rels": [{"edge_type": "REL"}],
            },
        },
        {
            "start": {"node_id": "a", "labels": ["N"]},
            "finish": {"node_id": "c", "labels": ["N"]},
            "path": {
                "_nodes": [
                    {"node_id": "a", "labels": ["N"]},
                    {"node_id": "c", "labels": ["N"]},
                ],
                "_rels": [{"edge_type": "REL"}],
            },
        },
    ]
    g1_result = [
        {
            "start": "a",
            "finish": "b",
            "path": ["a", "b"],
            "path_edges": [("a", "b")],
        }
    ]
    g2_result = [
        {
            "start": "c",
            "finish": "d",
            "path": ["c", "d"],
            "path_edges": [("c", "d")],
        }
    ]

    oracle.verify(full_result, g1_result, g2_result, [("a", "c")], query_type="path")


def test_verify_raises_with_precise_location_on_mismatch() -> None:
    oracle = SubtractiveOracle()
    full_result = [
        {"pair": ("a", "b"), "path": ["a", "m", "b"]},
        {"pair": ("a", "c"), "path": ["a", "x", "c"]},
        {"pair": ("b", "d"), "path": ["b", "y", "d"]},
    ]
    g1_result = [{"pair": ("a", "c"), "path": ["a", "x", "c"]}]
    wrong_g2_result = [{"pair": ("a", "b"), "path": ["a", "m", "b"]}]
    cutting_edges = [("m", "b")]

    with pytest.raises(OracleViolation) as exc_info:
        oracle.verify(
            full_result,
            g1_result,
            wrong_g2_result,
            cutting_edges,
            query_type="path",
        )

    violation = exc_info.value
    assert violation.query_type == "path"
    assert violation.cutting_edges == [("b", "m")]
    assert violation.missing_results == [
        ("path", "b", "d", (("b", "y"), ("y", "d")))
    ]
    assert violation.unexpected_results == [
        ("path", "a", "b", (("a", "m"), ("m", "b")))
    ]
    assert violation.cut_filtered_results == [
        ("path", "a", "b", (("a", "m"), ("m", "b")))
    ]


# --------------------------------------------------------------------------
# Aggregate-scalar oracle (sound subset only): node_count and edge_count.
# --------------------------------------------------------------------------


def test_aggregate_oracle_accepts_sum_decomposable_node_and_edge_counts() -> None:
    oracle = SubtractiveOracle()
    # G has 6 nodes, 5 internal edges, 2 cut edges (|E|=2).
    full = [{"node_count": 6, "edge_count": 7,
             "avg_out_degree": 1.16, "max_out_degree": 3}]
    g1 = [{"node_count": 3, "edge_count": 2,
           "avg_out_degree": 0.66, "max_out_degree": 2}]
    g2 = [{"node_count": 3, "edge_count": 3,
           "avg_out_degree": 1.0,  "max_out_degree": 3}]
    cutting = [("n0", "n3"), ("n1", "n4")]

    oracle.verify(full, g1, g2, cutting, query_type="aggregate")


def test_aggregate_oracle_flags_node_count_mismatch() -> None:
    oracle = SubtractiveOracle()
    full = [{"node_count": 10, "edge_count": 5}]
    g1 = [{"node_count": 4, "edge_count": 2}]
    g2 = [{"node_count": 4, "edge_count": 3}]  # 4+4 != 10
    with pytest.raises(OracleViolation) as exc_info:
        oracle.verify(full, g1, g2, [], query_type="aggregate")
    assert exc_info.value.query_type == "aggregate"
    assert exc_info.value.missing_results[0]["field"] == "node_count"


def test_aggregate_oracle_flags_edge_count_when_cut_compensation_wrong() -> None:
    oracle = SubtractiveOracle()
    # If |E|=2, expect sum_blocks(edge_count) + 2 == full.edge_count.
    full = [{"node_count": 6, "edge_count": 7}]
    g1 = [{"node_count": 3, "edge_count": 2}]
    g2 = [{"node_count": 3, "edge_count": 2}]  # 2+2+2 = 6 != 7
    cutting = [("n0", "n3"), ("n1", "n4")]
    with pytest.raises(OracleViolation) as exc_info:
        oracle.verify(full, g1, g2, cutting, query_type="aggregate")
    assert exc_info.value.missing_results[0]["field"] == "edge_count"


def test_aggregate_oracle_ignores_avg_and_max_fields() -> None:
    """avg/max have no sound (oplus, preceq, F); oracle MUST NOT flag them."""
    oracle = SubtractiveOracle()
    full = [{"node_count": 4, "edge_count": 4,
             "avg_out_degree": 99.0, "max_out_degree": 1234}]
    g1 = [{"node_count": 2, "edge_count": 2,
           "avg_out_degree": 0.0, "max_out_degree": 0}]
    g2 = [{"node_count": 2, "edge_count": 2,
           "avg_out_degree": 0.0, "max_out_degree": 0}]
    # Despite huge avg/max disagreement, no violation should be raised.
    oracle.verify(full, g1, g2, [], query_type="aggregate")


def test_aggregate_oracle_k_way_dispatches_to_scalar_path() -> None:
    oracle = SubtractiveOracle()
    full = [{"node_count": 9, "edge_count": 6}]
    blocks = [
        [{"node_count": 3, "edge_count": 2}],
        [{"node_count": 3, "edge_count": 2}],
        [{"node_count": 3, "edge_count": 1}],
    ]  # sum edges = 5, |E|=1 -> 5+1=6 OK
    cutting = [("n0", "n7")]
    oracle.verify_k_way(full, blocks, cutting, query_type="aggregate")


# --------------------------------------------------------------------------
# Triangle cut-edge detection: cut-crossing triangles must be filtered.
# --------------------------------------------------------------------------


def test_triangle_oracle_filters_cut_crossing_triangle_from_full() -> None:
    oracle = SubtractiveOracle()
    # One triangle (n0,n1,n2) lives inside G^(1); a second triangle
    # (n2,n3,n4) crosses the cut via edge (n2,n3) and so must NOT appear in
    # any block result.
    full = [
        {"a": "n0", "b": "n1", "c": "n2", "ab": "x", "bc": "x", "ca": "x"},
        {"a": "n2", "b": "n3", "c": "n4", "ab": "x", "bc": "x", "ca": "x"},
    ]
    g1 = [
        {"a": "n0", "b": "n1", "c": "n2", "ab": "x", "bc": "x", "ca": "x"},
    ]
    g2: list = []
    cutting = [("n2", "n3")]
    oracle.verify(full, g1, g2, cutting, query_type="triangle")


def test_triangle_oracle_raises_when_internal_triangle_is_missing() -> None:
    oracle = SubtractiveOracle()
    full = [
        {"a": "n0", "b": "n1", "c": "n2", "ab": "x", "bc": "x", "ca": "x"},
    ]
    # Block dropped the internal triangle => violation.
    with pytest.raises(OracleViolation):
        oracle.verify(full, [], [], [], query_type="triangle")
