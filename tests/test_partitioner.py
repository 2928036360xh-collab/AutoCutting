from __future__ import annotations

from autocutting.graph_model import PropertyGraph
from autocutting.partitioner import (
    DenseHubPartitioner,
    MultiBlockPartitioner,
    SparseBridgePartitioner,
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


def test_sparse_bridge_partitioner_cuts_only_bridge() -> None:
    graph = _build_dumbbell()
    partition = SparseBridgePartitioner().partition(graph)

    partition.assert_node_disjoint()
    assert partition.covers_all_nodes()
    assert len(partition.blocks) == 2
    assert len(partition.cutting_edges) == 1
    cut = partition.cutting_edges[0]
    assert {cut.source, cut.target} == {"n2", "n3"}


def test_dense_hub_partitioner_isolates_hub() -> None:
    graph = PropertyGraph()
    for index in range(5):
        graph.add_node(f"n{index}", labels=("Entity",), properties={})
    # n0 is the hub with edges to all others
    for index in range(1, 5):
        graph.add_edge("n0", f"n{index}", "REL", properties={})

    partition = DenseHubPartitioner(hub_quantile=0.2).partition(graph)
    partition.assert_node_disjoint()
    assert partition.covers_all_nodes()
    assert len(partition.cutting_edges) == 4


def test_multi_block_partitioner_emits_k_blocks() -> None:
    graph = PropertyGraph()
    for index in range(8):
        graph.add_node(f"n{index}", labels=("Entity",), properties={})
    # ladder edges
    for index in range(7):
        graph.add_edge(f"n{index}", f"n{index + 1}", "REL", properties={})

    partition = MultiBlockPartitioner(k=4).partition(graph)
    partition.assert_node_disjoint()
    assert partition.covers_all_nodes()
    assert partition.k == 4
    # Cutting edges should be a subset of the original edges and never empty
    assert partition.cutting_edges
