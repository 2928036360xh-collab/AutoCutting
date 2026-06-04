from autocutting.mutators.seed import AdaptiveSeedMutator, StrategyHintKey


def test_priority_queue_orders_by_new_feature_signature_count() -> None:
    mutator = AdaptiveSeedMutator()

    mutator.register_observation(
        "sparse-cut",
        "USING INDEX n:User(id)",
        {"cut_ratio": 0.25},
        ["sig-a", "sig-b"],
    )
    mutator.register_observation(
        "balanced-cut",
        "USING JOIN ON n",
        {"cut_ratio": 0.4},
        ["sig-c", "sig-d", "sig-e", "sig-f"],
    )

    highest = mutator.pop_next()
    second = mutator.pop_next()

    assert (highest.cutting_strategy, highest.optimizer_hint) == (
        "balanced-cut",
        "USING JOIN ON n",
    )
    assert highest.priority == 4
    assert (second.cutting_strategy, second.optimizer_hint) == (
        "sparse-cut",
        "USING INDEX n:User(id)",
    )
    assert second.priority == 2


def test_priority_updates_use_cumulative_unique_feature_signatures() -> None:
    mutator = AdaptiveSeedMutator()

    mutator.register_observation(
        "density-cut",
        "CYPHER runtime=pipelined",
        {"cut_ratio": 0.3},
        ["sig-a", "sig-b"],
    )
    mutator.register_observation(
        "density-cut",
        "CYPHER runtime=pipelined",
        {"cut_ratio": 0.32},
        ["sig-b", "sig-c", "sig-d"],
    )

    candidate = mutator.pop_next()

    assert candidate.cutting_parameters == {"cut_ratio": 0.32}
    assert candidate.priority == 4
    assert candidate.feature_signatures == ("sig-a", "sig-b", "sig-c", "sig-d")


def test_more_than_three_new_operators_spawn_ten_perturbed_variants() -> None:
    mutator = AdaptiveSeedMutator(perturbation_ratio=0.2, variant_count=10)

    variants = mutator.register_observation(
        "sparse-cut",
        "USING SCAN n:Entity",
        {"cut_ratio": 0.5, "budget": 10},
        ["sig-a", "sig-b", "sig-c"],
        operator_pairs=[
            ("ProduceResults", "Filter"),
            ("Filter", "Expand(All)"),
            ("Expand(All)", "NodeByLabelScan"),
        ],
    )

    assert len(variants) == 10
    assert {variant.variant_id for variant in variants} == set(range(1, 11))
    assert all(
        variant.parent_combination == StrategyHintKey("sparse-cut", "USING SCAN n:Entity")
        for variant in variants
    )
    assert all(variant.priority == 3 for variant in variants)
    assert all(0.4 <= variant.cutting_parameters["cut_ratio"] <= 0.6 for variant in variants)
    assert all(8 <= variant.cutting_parameters["budget"] <= 12 for variant in variants)


def test_candidate_carries_sampling_preferences() -> None:
    mutator = AdaptiveSeedMutator()

    mutator.register_observation(
        "community",
        "CYPHER planner=idp",
        {"blocks": 4},
        ["sig-a", "sig-b"],
        seed_size_bucket="13-50",
        query_family="path",
        topology="chain",
    )

    candidate = mutator.pop_next()

    assert candidate.seed_size_bucket == "13-50"
    assert candidate.query_family == "path"
    assert candidate.topology == "chain"