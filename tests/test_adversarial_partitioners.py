from __future__ import annotations

from autocutting.graph_model import PropertyGraph
from autocutting.partitioner import (
    AntiBridgePartitioner,
    CommunityPartitioner,
    EdgeBetweennessPartitioner,
    KNOWN_STRATEGIES,
    SpectralBisectionPartitioner,
    select_partitioner,
)


def _build_dumbbell() -> PropertyGraph:
    """Two triangles connected by a single bridge edge n2-n3."""
    graph = PropertyGraph()
    for index in range(6):
        graph.add_node(f"n{index}", labels=("Entity",), properties={})
    triangles = [(0, 1, 2), (3, 4, 5)]
    for a, b, c in triangles:
        graph.add_edge(f"n{a}", f"n{b}", "REL", properties={})
        graph.add_edge(f"n{b}", f"n{c}", "REL", properties={})
        graph.add_edge(f"n{c}", f"n{a}", "REL", properties={})
    graph.add_edge("n2", "n3", "BRIDGE", properties={})
    return graph


def _assert_valid_partition(graph: PropertyGraph, partition) -> None:
    partition.assert_node_disjoint()
    seen = set()
    for block in partition.blocks:
        seen.update(block.node_ids)
    assert seen == set(graph.nodes)


def test_anti_bridge_partitioner_partitions_dumbbell() -> None:
    graph = _build_dumbbell()
    partition = AntiBridgePartitioner().partition(graph)
    _assert_valid_partition(graph, partition)
    assert len(partition.blocks) >= 2
    # at least one cutting edge
    assert partition.cutting_edges


def test_community_partitioner_partitions_dumbbell() -> None:
    graph = _build_dumbbell()
    partition = CommunityPartitioner(seed=0).partition(graph)
    _assert_valid_partition(graph, partition)
    # With two triangles + bridge there should be 2 communities and the
    # bridge should be the cut edge.
    assert len(partition.blocks) >= 2
    cut_set = {(e.source, e.target) for e in partition.cutting_edges}
    assert ("n2", "n3") in cut_set or ("n3", "n2") in cut_set


def test_edge_betweenness_partitioner_partitions_dumbbell() -> None:
    graph = _build_dumbbell()
    partition = EdgeBetweennessPartitioner(divisor=4).partition(graph)
    _assert_valid_partition(graph, partition)
    assert len(partition.blocks) >= 2


def test_spectral_partitioner_partitions_dumbbell() -> None:
    graph = _build_dumbbell()
    partition = SpectralBisectionPartitioner(seed=0).partition(graph)
    _assert_valid_partition(graph, partition)
    assert len(partition.blocks) == 2


def test_factory_known_strategies_includes_new_ones() -> None:
    for s in (
        "sparse",
        "dense",
        "k-way",
        "anti-bridge",
        "community",
        "edge-betweenness",
        "spectral",
    ):
        assert s in KNOWN_STRATEGIES


def test_factory_edge_betweenness_caps_to_spectral_for_large_graphs() -> None:
    # Above the cap, edge-betweenness must silently re-route to spectral
    # to keep per-iteration cost bounded.
    p = select_partitioner("edge-betweenness", 2, num_nodes=200)
    assert isinstance(p, SpectralBisectionPartitioner)
    # Below the cap, the original partitioner is returned.
    p2 = select_partitioner("edge-betweenness", 2, num_nodes=20)
    assert isinstance(p2, EdgeBetweennessPartitioner)
