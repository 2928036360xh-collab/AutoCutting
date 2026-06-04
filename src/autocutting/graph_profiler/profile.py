from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class GraphProfile:
    num_nodes: int = 0
    num_edges: int = 0
    degree_histogram: dict[int, int] = field(default_factory=dict)
    clustering_coefficients: dict[str, float] = field(default_factory=dict)
    average_clustering: float = 0.0
    hub_nodes: list[str] = field(default_factory=list)
    hub_degree_threshold: int = 0
    bridge_edges: list[tuple[str, str]] = field(default_factory=list)
