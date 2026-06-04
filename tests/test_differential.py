from __future__ import annotations

from autocutting.adapters import NetworkXAdapter
from autocutting.differential import DifferentialRunner
from autocutting.graph_generator import SeedGraphGenerator


def test_differential_runner_no_discrepancy_on_identical_backends() -> None:
    runner = DifferentialRunner(
        {"a": NetworkXAdapter(), "b": NetworkXAdapter()}
    )
    graph = SeedGraphGenerator().generate()
    results = runner.run_full_graph(graph, "nodes")
    assert runner.diff_results(results) == []


def test_differential_runner_detects_difference() -> None:
    runner = DifferentialRunner(
        {"a": NetworkXAdapter(), "b": NetworkXAdapter()}
    )
    fake_results = {
        "a": [{"id": 1}, {"id": 2}],
        "b": [{"id": 1}, {"id": 3}],
    }
    discrepancies = runner.diff_results(fake_results)
    assert len(discrepancies) == 1
    only_a = discrepancies[0].only_in_a
    only_b = discrepancies[0].only_in_b
    assert only_a and only_b
