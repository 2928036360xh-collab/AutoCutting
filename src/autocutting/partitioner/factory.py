"""Single source of truth for strategy-name → partitioner instantiation.

Historically `_select_partitioner` was duplicated across 4 modules
(CLI, fuzz/campaign.py, fuzz/multi_campaign.py via campaign import, and
triage/replay.py). Adding a new strategy in only one place silently
broke triage replay (the missing arm raised ValueError, which the
classifier interpreted as ``gone``, suppressing every legitimate finding
under the new strategy). This module is the single point of dispatch.

Strategies:
    sparse           — cut at bridges (low cut count, narrow surface).
    dense            — isolate top-quantile hubs.
    degree-high/low  — isolate high/low degree nodes.
    clustering-high/low — isolate high/low clustering-coefficient nodes.
    node-betweenness-high/low — isolate high/low node-betweenness nodes.
    edge-betweenness-high/low — cut high/low edge-betweenness edges.
    k-way            — recursive Kernighan-Lin bisection into k blocks.
    anti-bridge      — cut INSIDE the largest biconnected component.
    community        — Louvain communities, cut every inter-community edge.
    edge-betweenness — Girvan-Newman highway cut (capped at n<=60).
    spectral         — Fiedler-vector sign bisection.

For ``edge-betweenness`` the factory consults the graph size when known
(``num_nodes`` argument) and silently falls through to ``spectral`` when
the graph would be too expensive (n > 60).
"""

from __future__ import annotations

from .anti_bridge import AntiBridgePartitioner
from .base import GraphPartitioner
from .community import CommunityPartitioner
from .dense_hub import DenseHubPartitioner
from .edge_betweenness import EdgeBetweennessPartitioner
from .feature_polarity import FeaturePolarityPartitioner
from .multi_block import MultiBlockPartitioner
from .spectral import SpectralBisectionPartitioner
from .sparse_bridge import SparseBridgePartitioner


_EDGE_BETWEENNESS_NODE_CAP = 60
# Spectral bisection involves a sparse Fiedler-vector eigensolve which is
# O(n^2) for ARPACK on dense subgraphs. Beyond ~800 nodes it dominates
# per-iteration latency; fall back to Louvain communities (linear-ish)
# above that.
_SPECTRAL_NODE_CAP = 800


KNOWN_STRATEGIES: tuple[str, ...] = (
    "sparse",
    "dense",
    "degree-high",
    "degree-low",
    "clustering-high",
    "clustering-low",
    "node-betweenness-high",
    "node-betweenness-low",
    "edge-betweenness-high",
    "edge-betweenness-low",
    "k-way",
    "anti-bridge",
    "community",
    "edge-betweenness",
    "spectral",
)


def select_partitioner(
    strategy: str,
    blocks: int,
    *,
    num_nodes: int | None = None,
) -> GraphPartitioner:
    """Return an instantiated partitioner for ``strategy``.

    ``blocks`` is forwarded to k-way only. ``num_nodes`` is consulted for
    edge-betweenness to enforce the n<=60 cap and for spectral to enforce
    the n<=800 cap.
    """
    name = strategy
    if name == "edge-betweenness" and num_nodes is not None and num_nodes > _EDGE_BETWEENNESS_NODE_CAP:
        name = "spectral"
    if name == "spectral" and num_nodes is not None and num_nodes > _SPECTRAL_NODE_CAP:
        name = "community"
    if name == "sparse":
        return SparseBridgePartitioner()
    if name == "dense":
        return DenseHubPartitioner(hub_quantile=0.2)
    if name in _FEATURE_POLARITY_STRATEGIES:
        feature, polarity = _FEATURE_POLARITY_STRATEGIES[name]
        return FeaturePolarityPartitioner(feature, polarity)
    if name == "k-way":
        return MultiBlockPartitioner(k=blocks)
    if name == "anti-bridge":
        return AntiBridgePartitioner()
    if name == "community":
        return CommunityPartitioner()
    if name == "edge-betweenness":
        return EdgeBetweennessPartitioner()
    if name == "spectral":
        return SpectralBisectionPartitioner()
    raise ValueError(f"Unknown strategy: {strategy!r}")


_FEATURE_POLARITY_STRATEGIES: dict[str, tuple[str, str]] = {
    "degree-high": ("degree", "high"),
    "degree-low": ("degree", "low"),
    "clustering-high": ("clustering", "high"),
    "clustering-low": ("clustering", "low"),
    "node-betweenness-high": ("node-betweenness", "high"),
    "node-betweenness-low": ("node-betweenness", "low"),
    "edge-betweenness-high": ("edge-betweenness", "high"),
    "edge-betweenness-low": ("edge-betweenness", "low"),
}
