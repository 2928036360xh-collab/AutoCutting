from autocutting.fuzz import FuzzRandomizer
from autocutting.graph_generator import SeedGraphGenerator
from autocutting.mutators.iso import NodeRelabelMutator


def test_mutation_preserves_graph_shape() -> None:
    generator = SeedGraphGenerator()
    original = generator.generate()

    mutator = NodeRelabelMutator(prefix="case")
    mutated = mutator.mutate(original)

    assert len(mutated.nodes) == len(original.nodes)
    assert len(mutated.edges) == len(original.edges)
    assert mutated.node_id_provenance is not None
    assert set(node.labels for node in mutated.nodes.values()) == set(
        node.labels for node in original.nodes.values()
    )
    assert set(mutated.node_id_provenance.original_to_mutated) == set(original.nodes)
    assert set(mutated.node_id_provenance.original_to_mutated.values()) == set(mutated.nodes)
    assert len(set(mutated.node_id_provenance.original_to_mutated.values())) == len(
        original.nodes
    )

    reverse_map = mutated.node_id_provenance.mutated_to_original
    restored_edges = {
        (
            reverse_map[edge.source],
            reverse_map[edge.target],
            edge.edge_type,
            tuple(sorted(edge.properties.items())),
        )
        for edge in mutated.edges
    }
    original_edges = {
        (
            edge.source,
            edge.target,
            edge.edge_type,
            tuple(sorted(edge.properties.items())),
        )
        for edge in original.edges
    }

    assert restored_edges == original_edges

def test_randomizer_classic_profile_preserves_dense_node_properties() -> None:
    randomizer = FuzzRandomizer(
        master_seed=11,
        seed_size_range=(12, 12),
        block_range=(2, 2),
        queries=("triangle",),
        topologies=("chain",),
    )

    case = randomizer.next_case()

    assert all(5 <= len(node.properties) <= 10 for node in case.graph.nodes.values())


def test_randomizer_small_case_rate_overrides_large_seed_range() -> None:
    randomizer = FuzzRandomizer(
        master_seed=12,
        seed_size_range=(100, 120),
        block_range=(2, 5),
        queries=("triangle",),
        topologies=("chain",),
        small_case_rate=1.0,
    )

    sizes = [randomizer.next_case().seed_size for _ in range(20)]

    assert all(3 <= size <= 12 for size in sizes)


def test_randomizer_rich_profile_adds_sparse_and_boundary_values() -> None:
    randomizer = FuzzRandomizer(
        master_seed=13,
        seed_size_range=(20, 20),
        block_range=(2, 2),
        queries=("triangle",),
        topologies=("chain",),
        value_profile="rich",
    )
    values = []
    property_counts = []
    for _ in range(25):
        case = randomizer.next_case()
        for node in case.graph.nodes.values():
            property_counts.append(len(node.properties))
            values.extend(node.properties.values())

    int_boundaries = {-1, 0, 1, (2 ** 31) - 1, -(2 ** 31), (2 ** 53) - 1}
    float_boundaries = {0.0, 1e-9, 1e9}

    assert any(count < 5 for count in property_counts)
    assert any(value is None for value in values)
    assert any(isinstance(value, str) and value == "" for value in values)
    assert any(
        isinstance(value, int) and not isinstance(value, bool) and value in int_boundaries
        for value in values
    )
    assert any(isinstance(value, float) and value in float_boundaries for value in values)