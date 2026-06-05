from autocutting.query_builder import CypherQueryBuilder, SubgraphRange


def test_cypher_generator_is_deterministic_and_diverse() -> None:
    from autocutting.fuzz.randomizer import FuzzRandomizer
    from autocutting.query_builder.cypher_generator import CypherGenerator

    case = FuzzRandomizer(
        master_seed=101,
        seed_size_range=(20, 20),
        block_range=(2, 2),
        queries=("cypher_generated",),
        topologies=("bridge",),
        value_profile="rich",
    ).next_case()
    generator = CypherGenerator()

    query_a = generator.generate(
        case.graph,
        seed=1234,
        shape="two_hop_path",
        max_hops=3,
    )
    query_b = generator.generate(
        case.graph,
        seed=1234,
        shape="two_hop_path",
        max_hops=3,
    )
    generated = {
        generator.generate(case.graph, seed=seed, max_hops=3).query.text
        for seed in range(24)
    }

    assert query_a.query.text == query_b.query.text
    assert query_a.query.parameters == query_b.query.parameters
    assert query_a.oracle_query_type == "two_hop_pairs"
    assert query_a.lossy_safe is True
    assert len(generated) >= 8
    assert all("RETURN" in text for text in generated)


def test_cypher_generator_node_degree_uses_stable_degree_expression() -> None:
    from autocutting.graph_model import PropertyGraph
    from autocutting.query_builder.cypher_generator import CypherGenerator

    graph = PropertyGraph()
    graph.add_node("n0")

    query = CypherGenerator().generate(
        graph,
        seed=5,
        shape="node_degree",
    )

    assert "size((n)--()) AS degree" in query.text
    assert "size((n)-[]-())" not in query.text


def test_build_multi_hop_path_query_omits_subgraph_filter() -> None:
    builder = CypherQueryBuilder()

    query = builder.build_multi_hop_path_query(SubgraphRange(2, 8))

    # Range filter is no longer emitted: each block subgraph is loaded in
    # isolation, so the predicate would be redundant and adds planner risk.
    assert query.parameters == {}
    assert "MATCH path = (start)-[*1..5]->(finish)" in query.text
    assert "subgraph_id" not in query.text
    assert "start.node_id AS start" in query.text
    assert "finish.node_id AS finish" in query.text
    assert "AS path_edges" in query.text


def test_build_triangle_pattern_query_keeps_node_id_total_order() -> None:
    builder = CypherQueryBuilder()

    query = builder.build_triangle_pattern_query(SubgraphRange(1, 3))

    assert query.parameters == {}
    assert "MATCH (a)-[ab]->(b)-[bc]->(c)-[ca]->(a)" in query.text
    assert "subgraph_id" not in query.text
    assert "a.node_id < b.node_id AND b.node_id < c.node_id" in query.text
    assert query.text.strip().endswith("RETURN a, b, c, ab, bc, ca")


def test_build_aggregate_query_uses_optional_match_for_out_degree() -> None:
    builder = CypherQueryBuilder()

    query = builder.build_aggregate_query(SubgraphRange(4, 9, property_name="partition_id"))

    assert query.parameters == {}
    assert query.text.startswith("MATCH (n)")
    # The new template materializes per-node out-degree via OPTIONAL MATCH +
    # WITH so that count(DISTINCT n) is independent of any pattern
    # comprehension inside the RETURN (which used to inflate the count on
    # Neo4j 5.x).
    assert "OPTIONAL MATCH (n)-[r]->(m)" in query.text
    assert "WITH n, count(r) AS out_degree" in query.text
    assert "count(DISTINCT n) AS node_count" in query.text
    assert "sum(out_degree) AS edge_count" in query.text
    assert "avg(out_degree) AS avg_out_degree" in query.text
    assert "max(out_degree) AS max_out_degree" in query.text
    assert "subgraph_id" not in query.text
    assert "partition_id" not in query.text


def test_build_variable_path_query_emits_hop_range_only() -> None:
    builder = CypherQueryBuilder()

    query = builder.build_variable_path_query(SubgraphRange(0, 5), max_hops=12)

    assert query.parameters == {}
    assert "MATCH path = (start)-[*1..12]->(finish)" in query.text
    assert "subgraph_id" not in query.text
    assert "start.node_id AS start" in query.text
    assert "finish.node_id AS finish" in query.text
    assert "AS path_edges" in query.text


def test_build_variable_path_query_rejects_invalid_hop_range() -> None:
    import pytest
    builder = CypherQueryBuilder()
    with pytest.raises(ValueError):
        builder.build_variable_path_query(SubgraphRange(0, 5), min_hops=0)
    with pytest.raises(ValueError):
        builder.build_variable_path_query(SubgraphRange(0, 5), min_hops=4, max_hops=2)


def test_optimizer_hint_is_prefixed_when_provided() -> None:
    builder = CypherQueryBuilder()

    hinted = builder.build_aggregate_query(optimizer_hint="CYPHER runtime=slotted")
    plain = builder.build_aggregate_query(optimizer_hint="")

    assert hinted.text.startswith("CYPHER runtime=slotted\n")
    assert plain.text.startswith("MATCH (n)")


def test_build_call_subquery_query_returns_partner_count() -> None:
    cypher = CypherQueryBuilder().build_call_subquery_query(SubgraphRange(0, 5))
    text = cypher.text
    assert "CALL" in text and "RETURN n.node_id AS id" in text and "AS partner_id" in text


def test_build_exists_subquery_query_uses_exists_braces() -> None:
    cypher = CypherQueryBuilder().build_exists_subquery_query(SubgraphRange(0, 5))
    assert "EXISTS {" in cypher.text and "RETURN" in cypher.text


def test_build_unwind_collect_query_returns_pairs() -> None:
    cypher = CypherQueryBuilder().build_unwind_collect_query(SubgraphRange(0, 5))
    assert "collect(" in cypher.text and "UNWIND" in cypher.text and "RETURN" in cypher.text


def test_build_pipeline_skip_limit_query_emits_order_skip_limit() -> None:
    cypher = CypherQueryBuilder().build_pipeline_skip_limit_query(SubgraphRange(0, 5), skip=3, limit=7)
    assert "ORDER BY" in cypher.text and "SKIP 3" in cypher.text and "LIMIT 7" in cypher.text


def test_build_named_path_metrics_query_emits_length_and_size() -> None:
    cypher = CypherQueryBuilder().build_named_path_metrics_query(SubgraphRange(0, 5), max_hops=2)
    assert "length(p)" in cypher.text and "size(nodes(p))" in cypher.text and "*1..2" in cypher.text



def test_build_pattern_comprehension_query_emits_unwind_pairs() -> None:
    cypher = CypherQueryBuilder().build_pattern_comprehension_query(SubgraphRange(0, 5))
    assert "[(n)-[]->(m)" in cypher.text
    assert "UNWIND partner_ids AS partner_id" in cypher.text
    assert cypher.text.strip().endswith("RETURN n.node_id AS id, partner_id")


def test_build_list_predicate_path_query_emits_path_predicates() -> None:
    cypher = CypherQueryBuilder().build_list_predicate_path_query(SubgraphRange(0, 5), max_hops=2)
    assert "MATCH p = (a)-[*1..2]->(b)" in cypher.text
    assert "all(x IN nodes(p)" in cypher.text
    assert "single(x IN nodes(p)" in cypher.text


def test_build_nested_call_union_query_emits_union_inside_call() -> None:
    cypher = CypherQueryBuilder().build_nested_call_union_query(SubgraphRange(0, 5))
    assert "CALL {" in cypher.text
    assert "UNION ALL" in cypher.text
    assert "WHERE partner_id IS NOT NULL" in cypher.text
