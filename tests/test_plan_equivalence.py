"""Unit tests for Phase 3-a plan-equivalence oracle.

Each rewrite rule has >=3 tests:
  * positive: a query the rule MUST rewrite, and the rewrite is valid Cypher.
  * negative-no-apply: a query the rule must leave alone (returns []).
  * structural: rewrite preserves enough of the original to be obviously
    semantically equivalent (no var renames, no clause reordering beyond
    the rule's contract).

The verify_plan_equivalence harness is exercised with a fake executor that
returns canned row-sets per query, so we can assert positive (equal bags)
and negative (mismatch -> violation) cases without a live backend.
"""
from __future__ import annotations

import math

import pytest

from autocutting.oracle import (
    PlanEquivalenceResult,
    Variant,
    canonical_bag,
    canonical_row,
    generate_variants,
    verify_plan_equivalence,
)
from autocutting.oracle.variant_generator import (
    rewrite_and_commutative,
    rewrite_count_star_to_count_prop,
    rewrite_distinct_idempotent,
    rewrite_match_where_to_pattern,
    rewrite_optional_isnull_to_notexists,
    rewrite_union_all_associative,
)


# --- R1 match_where_to_pattern --------------------------------------------

def test_r1_positive_string_literal():
    q = "MATCH (a) WHERE a.node_id = 'n5' RETURN a"
    out = rewrite_match_where_to_pattern(q)
    assert len(out) == 1
    assert "MATCH (a {node_id: 'n5'})" in out[0].query
    assert "WHERE" not in out[0].query


def test_r1_positive_integer_literal_and_param():
    q1 = "MATCH (n) WHERE n.k = 42 RETURN n.k"
    q2 = "MATCH (n) WHERE n.k = $val RETURN n.k"
    assert "{k: 42}" in rewrite_match_where_to_pattern(q1)[0].query
    assert "{k: $val}" in rewrite_match_where_to_pattern(q2)[0].query


def test_r1_negative_no_equality_no_apply():
    q = "MATCH (a)-[]->(b) WHERE a.k > 5 RETURN a, b"
    assert rewrite_match_where_to_pattern(q) == []


def test_r1_negative_pattern_already_has_props():
    # Rule looks for bare `MATCH (a)` then WHERE; if pattern already has
    # an inline filter, the WHERE form does not appear -> no rewrite.
    q = "MATCH (a {label:'X'}) RETURN a"
    assert rewrite_match_where_to_pattern(q) == []


# --- R2 optional_isnull_to_notexists --------------------------------------

def test_r2_positive_basic():
    q = (
        "MATCH (a) OPTIONAL MATCH (a)-[]->(b) WITH a, b WHERE b IS NULL "
        "RETURN a.node_id AS leaf"
    )
    out = rewrite_optional_isnull_to_notexists(q)
    assert len(out) == 1
    new = out[0].query
    assert "OPTIONAL MATCH" not in new
    assert "NOT EXISTS" in new
    assert "RETURN a.node_id AS leaf" in new


def test_r2_negative_missing_isnull():
    q = (
        "MATCH (a) OPTIONAL MATCH (a)-[]->(b) WITH a, b "
        "RETURN a.node_id, b.node_id"
    )
    assert rewrite_optional_isnull_to_notexists(q) == []


def test_r2_negative_no_optional_match():
    q = "MATCH (a)-[]->(b) WHERE b IS NULL RETURN a"
    assert rewrite_optional_isnull_to_notexists(q) == []


def test_r2_idempotent_under_repeated_apply():
    q = (
        "MATCH (a) OPTIONAL MATCH (a)-[]->(b) WITH a, b WHERE b IS NULL "
        "RETURN a"
    )
    once = rewrite_optional_isnull_to_notexists(q)[0].query
    assert rewrite_optional_isnull_to_notexists(once) == []  # rule does not loop


# --- R3 count_star_to_count_prop ------------------------------------------

def test_r3_positive_single_var():
    q = "MATCH (n) RETURN count(*) AS c"
    out = rewrite_count_star_to_count_prop(q)
    assert len(out) == 1
    assert "count(n.node_id)" in out[0].query
    assert "count(*)" not in out[0].query


def test_r3_positive_case_insensitive():
    q = "MATCH (x) RETURN COUNT(*)"
    out = rewrite_count_star_to_count_prop(q)
    assert len(out) == 1
    assert "count(x.node_id)" in out[0].query


def test_r3_negative_no_count_star():
    q = "MATCH (n) RETURN count(n.node_id)"
    assert rewrite_count_star_to_count_prop(q) == []


def test_r3_negative_ambiguous_two_vars():
    # Two bound match vars -> picking either would be a guess; skip.
    q = "MATCH (a) MATCH (b) RETURN count(*) AS c"
    assert rewrite_count_star_to_count_prop(q) == []


# --- R4 distinct_idempotent -----------------------------------------------

def test_r4_positive_simple_projection():
    q = "MATCH (n) RETURN DISTINCT n.node_id"
    out = rewrite_distinct_idempotent(q)
    assert len(out) == 1
    new = out[0].query
    assert "WITH DISTINCT n" in new
    assert new.count("RETURN DISTINCT n.node_id") == 1


def test_r4_positive_multi_column_projection():
    q = "MATCH (a)-[]->(b) RETURN DISTINCT a.node_id, b.node_id"
    out = rewrite_distinct_idempotent(q)
    assert len(out) == 1
    assert "WITH DISTINCT a, b" in out[0].query
    assert "RETURN DISTINCT a.node_id, b.node_id" in out[0].query


def test_r4_negative_no_distinct():
    q = "MATCH (n) RETURN n.node_id"
    assert rewrite_distinct_idempotent(q) == []


# --- R5 and_commutative ---------------------------------------------------

def test_r5_positive_basic():
    q = "MATCH (n) WHERE n.a = 1 AND n.b = 2 RETURN n.node_id"
    out = rewrite_and_commutative(q)
    assert len(out) == 1
    new = out[0].query
    assert "WHERE n.b = 2 AND n.a = 1" in new
    assert "RETURN n.node_id" in new


def test_r5_negative_no_and():
    q = "MATCH (n) WHERE n.a = 1 RETURN n"
    assert rewrite_and_commutative(q) == []


def test_r5_negative_contains_or():
    # OR in either operand makes naive split unsound -> skip.
    q = "MATCH (n) WHERE n.a = 1 OR n.b = 2 AND n.c = 3 RETURN n"
    assert rewrite_and_commutative(q) == []


# --- R6 union_all_associative ---------------------------------------------

def test_r6_positive_two_branches():
    q = "MATCH (a) RETURN a.node_id UNION ALL MATCH (b) RETURN b.node_id"
    out = rewrite_union_all_associative(q)
    assert len(out) == 1
    new = out[0].query
    assert new.startswith("MATCH (b)")
    assert "UNION ALL" in new


def test_r6_positive_three_branches():
    q = (
        "MATCH (a) RETURN a.node_id AS id UNION ALL "
        "MATCH (b) RETURN b.node_id AS id UNION ALL "
        "MATCH (c) RETURN c.node_id AS id"
    )
    out = rewrite_union_all_associative(q)
    assert len(out) == 1
    # Reversed order -> 'MATCH (c)' first.
    assert out[0].query.startswith("MATCH (c)")


def test_r6_negative_single_query():
    q = "MATCH (a) RETURN a.node_id"
    assert rewrite_union_all_associative(q) == []


def test_r6_negative_union_distinct_not_targeted():
    q = "MATCH (a) RETURN a.node_id UNION MATCH (b) RETURN b.node_id"
    # UNION (DISTINCT) is not bag-union; rule deliberately matches only
    # `UNION ALL`. Should not rewrite.
    assert rewrite_union_all_associative(q) == []


# --- generate_variants aggregator -----------------------------------------

def test_generate_variants_combines_applicable_rules():
    q = "MATCH (n) WHERE n.a = 1 AND n.b = 2 RETURN DISTINCT n.node_id"
    variants = generate_variants(q)
    rules = {v.rule for v in variants}
    # At least AND commute + DISTINCT idempotent should apply.
    assert "and_commutative" in rules
    assert "distinct_idempotent" in rules


def test_generate_variants_deduplicates():
    q = "MATCH (n) RETURN n.node_id"
    # None of the rules apply -> empty variant list.
    assert generate_variants(q) == []


# --- canonical_row / canonical_bag ----------------------------------------

def test_canonical_row_dict_order_insensitive():
    a = {"x": 1, "y": "n"}
    b = {"y": "n", "x": 1}
    assert canonical_row(a) == canonical_row(b)


def test_canonical_row_nan_collapses_to_none():
    a = {"v": float("nan")}
    b = {"v": None}
    assert canonical_row(a) == canonical_row(b)


def test_canonical_bag_counts_multiplicity():
    rows = [{"x": 1}, {"x": 1}, {"x": 2}]
    bag = canonical_bag(rows)
    assert bag[canonical_row({"x": 1})] == 2
    assert bag[canonical_row({"x": 2})] == 1


# --- verify_plan_equivalence harness --------------------------------------

def test_verify_plan_equivalence_no_variants_no_violation():
    res = verify_plan_equivalence(
        backend="fake",
        base_query="MATCH (n) RETURN n.node_id",
        execute=lambda q: [{"node_id": "x"}],
    )
    assert isinstance(res, PlanEquivalenceResult)
    assert not res.has_violations


def test_verify_plan_equivalence_equal_bags_no_violation():
    base = "MATCH (n) WHERE n.a = 1 AND n.b = 2 RETURN n.node_id"

    def execute(q: str):
        # All variants of the AND-commutative query return the same bag.
        return [{"node_id": "x"}, {"node_id": "y"}]

    res = verify_plan_equivalence(backend="fake", base_query=base, execute=execute)
    assert not res.has_violations


def test_verify_plan_equivalence_mismatch_flagged():
    base = "MATCH (n) WHERE n.a = 1 AND n.b = 2 RETURN n.node_id"
    rows = {
        base: [{"node_id": "x"}, {"node_id": "y"}],
    }

    def execute(q: str):
        # Variant returns a different bag -> oracle must report.
        if q == base:
            return rows[base]
        return [{"node_id": "x"}]  # missing 'y'

    res = verify_plan_equivalence(backend="kuzu", base_query=base, execute=execute)
    assert res.has_violations
    rules = {v.rule for v in res.violations}
    # Both AND-commute and MATCH-WHERE-to-pattern apply to this query;
    # both variants return the short bag -> both must flag.
    assert "and_commutative" in rules
    for v in res.violations:
        assert v.backend == "kuzu"
        assert v.base_bag_len == 2
        assert v.variant_bag_len == 1
