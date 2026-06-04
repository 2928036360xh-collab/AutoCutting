from __future__ import annotations

import pytest

from autocutting.oracle.performance import PerformanceOracle, PerformanceViolation


def test_performance_oracle_flags_full_graph_regression() -> None:
    oracle = PerformanceOracle(threshold_factor=2.0, slack_ms=100.0)

    with pytest.raises(PerformanceViolation):
        oracle.verify(full_elapsed_ms=1000.0, block_elapsed_ms=[100.0, 120.0])


def test_performance_oracle_does_not_flag_slower_subgraph() -> None:
    oracle = PerformanceOracle(threshold_factor=2.0, slack_ms=100.0)

    oracle.verify(full_elapsed_ms=120.0, block_elapsed_ms=[1000.0])
