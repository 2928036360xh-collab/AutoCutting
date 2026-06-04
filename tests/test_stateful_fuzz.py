from __future__ import annotations

from autocutting.adapters import NetworkXAdapter
from autocutting.fuzz.stateful import (
    MutationOp,
    MutationSequence,
    StatefulQueryExecutor,
    apply_mutation_sequence_to_graph,
    classify_mutation_error,
    generate_mutation_sequence,
)
from autocutting.graph_model import PropertyGraph
from autocutting.partitioner import select_partitioner
from autocutting.query_builder import CypherQuery
from autocutting.triage.replay import Replayer


def _graph() -> PropertyGraph:
    graph = PropertyGraph()
    for i in range(4):
        graph.add_node(f"n{i}", labels=("Entity",), properties={"score": i})
    graph.add_edge("n0", "n1", "REL")
    graph.add_edge("n1", "n2", "REL")
    graph.add_edge("n2", "n3", "REL")
    return graph


def test_mutation_sequence_is_deterministic_and_serializable() -> None:
    graph = _graph()

    left = generate_mutation_sequence(graph, seed=11, length=6)
    right = generate_mutation_sequence(graph, seed=11, length=6)

    assert left == right
    assert MutationSequence.from_payload(left.to_payload()) == left


def test_property_and_label_mutations_do_not_change_cut_edges() -> None:
    graph = _graph()
    partitioner = select_partitioner("k-way", 2, num_nodes=len(graph.nodes))
    before = partitioner.partition(graph)
    mutation = MutationSequence(
        [
            MutationOp("set_node_property", "n0", key="stateful_score", value=99),
            MutationOp("remove_node_property", "n1", key="score"),
            MutationOp("set_node_label", "n2", label="Mutated"),
            MutationOp("remove_node_label", "n3", label="Entity"),
        ]
    )

    mutated = apply_mutation_sequence_to_graph(graph, mutation)
    after = partitioner.partition(mutated)

    assert [(e.source, e.target) for e in after.cutting_edges] == [
        (e.source, e.target) for e in before.cutting_edges
    ]


def test_stateful_executor_runs_mutated_full_and_blocks() -> None:
    graph = _graph()
    partition = select_partitioner("k-way", 2, num_nodes=len(graph.nodes)).partition(graph)
    mutation = MutationSequence(
        [MutationOp("set_node_property", "n0", key="stateful_score", value=7)]
    )
    query = CypherQuery("MATCH (n) WHERE n.stateful_score = 7 RETURN count(n) AS c")

    report = StatefulQueryExecutor(NetworkXAdapter()).execute(query, partition, mutation)

    assert report.full.rows == [{"c": 1}]
    block_rows = [block.rows for block in report.blocks.values()]
    assert [{"c": 0}] in block_rows
    assert [{"c": 1}] in block_rows


def test_unsupported_mutation_is_classified_as_noise() -> None:
    assert classify_mutation_error("SyntaxError: CREATE INDEX is not supported") == "unsupported_feature"


def test_replay_applies_mutation_sequence_before_query() -> None:
    graph = _graph()
    case_payload = {
        "topology": "chain",
        "seed_size": 4,
        "strategy": "k-way",
        "blocks": 2,
        "query": "aggregate",
        "hint": "",
        "rng_seed": 1,
        "extra": {"nx_seed": 1},
    }
    bug_payload = {
        "case": case_payload,
        "mutation_sequence": MutationSequence(
            [MutationOp("set_node_property", "n0", key="stateful_score", value=7)]
        ).to_payload(),
    }
    replayer = Replayer(
        adapter_factory=NetworkXAdapter,
        backend_name="networkx",
        bug_kind="stateful_smoke",
        bug_payload=bug_payload,
    )

    outcome = replayer.replay(case_payload, graph)

    assert outcome.error is None
    assert outcome.bug_kind == "stateful_smoke"
