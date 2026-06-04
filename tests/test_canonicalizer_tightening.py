"""Regression tests for the canonicalizer tightening (Phase C.5)."""

from __future__ import annotations

from collections import Counter

from autocutting.differential.runner import DifferentialRunner
from autocutting.triage.canonicalizer import (
    ORDER_SENSITIVE_TEMPLATES,
    canonicalize_row,
)


class _StubAdapter:
    """Minimal adapter stand-in; diff_results never invokes its methods."""

    def load_graph(self, graph):  # pragma: no cover - never called
        raise NotImplementedError

    def run_query(self, query, parameters=None):  # pragma: no cover
        raise NotImplementedError

    def close(self):  # pragma: no cover
        pass


def test_pagerank_drift_5e4_is_distinguished():
    # 5e-4 used to be hidden by round(score, 3); after rounding to 5
    # decimals these two rows must canonicalize differently.
    a = {"node_id": "n0", "score": 0.10000}
    b = {"node_id": "n0", "score": 0.10050}  # drift = 5e-4
    assert canonicalize_row(a, "gds_pagerank") != canonicalize_row(b, "gds_pagerank")
    # But sub-1e-5 noise still collapses (no FP from float fuzz).
    c = {"node_id": "n0", "score": 0.100001}
    d = {"node_id": "n0", "score": 0.100002}
    assert canonicalize_row(c, "gds_pagerank") == canonicalize_row(d, "gds_pagerank")


def test_order_sensitive_set_lists_known_templates():
    # Sanity: the order-sensitive set is the contract the diff layer
    # checks; make sure refactors don't accidentally drop a template.
    # Only templates with ORDER BY that return rows belong here —
    # ``with_order_limit`` returns a scalar count and
    # ``named_path_metrics`` has no ORDER BY (was a regression source
    # for false-positive differentials when iterated across backends).
    expected = {
        "pipeline_skip_limit",
        "with_order_limit_rows",
    }
    assert expected.issubset(ORDER_SENSITIVE_TEMPLATES)
    assert "with_order_limit" not in ORDER_SENSITIVE_TEMPLATES
    assert "named_path_metrics" not in ORDER_SENSITIVE_TEMPLATES


def test_order_sensitive_template_diff_detects_reordering():
    # Two backends emitting the same multiset in different order: for
    # an order-sensitive template the diff must flag a discrepancy.
    runner = DifferentialRunner(adapters={"x": _StubAdapter()})
    rows_a = [{"id": "n0"}, {"id": "n1"}, {"id": "n2"}]
    rows_b = [{"id": "n2"}, {"id": "n1"}, {"id": "n0"}]
    discr = runner.diff_results(
        {"x": rows_a, "y": rows_b},
        query_type="with_order_limit_rows",
    )
    assert len(discr) == 1, "reordering should surface as a discrepancy"


def test_non_order_sensitive_template_ignores_reordering():
    # Same multiset, different order on a non-order-sensitive template:
    # must NOT diff.
    runner = DifferentialRunner(adapters={"x": _StubAdapter()})
    rows_a = [{"id": "n0"}, {"id": "n1"}]
    rows_b = [{"id": "n1"}, {"id": "n0"}]
    discr = runner.diff_results(
        {"x": rows_a, "y": rows_b},
        query_type="distinct_neighbors",
    )
    assert discr == []


def test_aggregate_boundary_float_noise_collapses():
    runner = DifferentialRunner(adapters={"x": _StubAdapter()})
    rows_a = [{"node_count": 128, "edge_count": 127, "avg_out_degree": 0.992187}]
    rows_b = [{"node_count": 128, "edge_count": 127.0, "avg_out_degree": 0.992188}]

    assert runner.diff_results(
        {"neo4j": rows_a, "kuzu": rows_b},
        query_type="aggregate",
    ) == []
