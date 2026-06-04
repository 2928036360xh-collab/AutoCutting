from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class PerformanceViolation(Exception):
    full_elapsed_ms: float
    block_elapsed_ms: list[float]
    threshold_factor: float
    slack_ms: float

    def __post_init__(self) -> None:
        Exception.__init__(
            self,
            (
                "Performance regression: "
                f"t(G)={self.full_elapsed_ms:.2f}ms vs "
                f"max(t(Gi))={max(self.block_elapsed_ms, default=0.0):.2f}ms "
                f"(factor={self.threshold_factor}, slack_ms={self.slack_ms})"
            ),
        )


@dataclass(slots=True)
class PerformanceOracle:
    """GSlicer-style performance check: full-graph time should not be far worse
    than the slowest sub-graph time."""

    threshold_factor: float = 2.0
    slack_ms: float = 500.0

    def verify(
        self,
        full_elapsed_ms: float,
        block_elapsed_ms: list[float],
    ) -> None:
        if not block_elapsed_ms:
            return
        slowest_block = max(block_elapsed_ms)
        budget = max(slowest_block + self.slack_ms, slowest_block * self.threshold_factor)
        if budget < full_elapsed_ms:
            raise PerformanceViolation(
                full_elapsed_ms=full_elapsed_ms,
                block_elapsed_ms=list(block_elapsed_ms),
                threshold_factor=self.threshold_factor,
                slack_ms=self.slack_ms,
            )
