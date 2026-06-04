"""Plan-equivalence variant generator (Phase 3-a).

Each rewrite rule takes a Cypher query string and returns a list of
semantically-equivalent variants (possibly empty when the rule does not
apply). Equivalence is over bag results on the SAME backend / SAME graph.

Rules:
  R1  match_where_to_pattern    MATCH (x) WHERE x.p = v  ==  MATCH (x {p:v})
  R2  optional_isnull_to_notexists
        MATCH (a) OPTIONAL MATCH (a)-[]->(b) WITH a,b WHERE b IS NULL RETURN ...
        ==  MATCH (a) WHERE NOT EXISTS { MATCH (a)-[]->() } RETURN ...
  R3  count_star_to_count_prop  COUNT(*) over a single bound var v with PK
        prop `node_id` (never null) == COUNT(v.node_id).
  R4  distinct_idempotent       RETURN DISTINCT x  ==  RETURN DISTINCT DISTINCT
        x (added via WITH DISTINCT pre-stage).
  R5  and_commutative           WHERE A AND B  ==  WHERE B AND A.
  R6  union_all_associative     Q1 UNION ALL Q2 [UNION ALL Q3 ...]  ==
        any permutation joined by UNION ALL (bag-union is commutative and
        associative).
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Variant:
    """One semantically-equivalent rewrite of a base query."""

    rule: str
    query: str


# --- R1 -------------------------------------------------------------------

# MATCH (x) WHERE x.prop = <literal-or-param> RETURN ...
# - <literal-or-param> matches: 'string', "string", integer, $param.
# - The pattern's node has no inline properties or labels.
_R1_RE = re.compile(
    r"""
    MATCH\s+\(\s*(?P<var>[A-Za-z_]\w*)\s*\)        # MATCH (x)
    (?P<between>(?:\s+|\s*\n\s*))                  # whitespace
    WHERE\s+(?P=var)\.(?P<prop>[A-Za-z_]\w*)\s*    # WHERE x.prop
    =\s*                                            # =
    (?P<val>'[^']*'|"[^"]*"|\$[A-Za-z_]\w*|-?\d+(?:\.\d+)?)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def rewrite_match_where_to_pattern(query: str) -> list[Variant]:
    m = _R1_RE.search(query)
    if not m:
        return []
    var, prop, val = m.group("var"), m.group("prop"), m.group("val")
    inline = f"MATCH ({var} {{{prop}: {val}}})"
    new = query[: m.start()] + inline + query[m.end() :]
    return [Variant(rule="match_where_to_pattern", query=new)]


# --- R2 -------------------------------------------------------------------

# MATCH (a) OPTIONAL MATCH (a)-[]->(b) WITH a, b WHERE b IS NULL
# Rewrite tail to: MATCH (a) WHERE NOT EXISTS { MATCH (a)-[]->() }
_R2_RE = re.compile(
    r"""
    MATCH\s+\((?P<a>[A-Za-z_]\w*)\)\s+
    OPTIONAL\s+MATCH\s+\((?P=a)\)\s*-\s*\[\s*\]\s*->\s*\(\s*(?P<b>[A-Za-z_]\w*)\s*\)\s+
    WITH\s+(?P=a)\s*,\s*(?P=b)\s+
    WHERE\s+(?P=b)\s+IS\s+NULL
    """,
    re.IGNORECASE | re.VERBOSE,
)


def rewrite_optional_isnull_to_notexists(query: str) -> list[Variant]:
    m = _R2_RE.search(query)
    if not m:
        return []
    a = m.group("a")
    replacement = (
        f"MATCH ({a}) WHERE NOT EXISTS {{ MATCH ({a})-[]->() }}"
    )
    new = query[: m.start()] + replacement + query[m.end() :]
    return [Variant(rule="optional_isnull_to_notexists", query=new)]


# --- R3 -------------------------------------------------------------------

# count(*) -> count(v.node_id) where v is the (unique) bound match variable
# whose primary key `node_id` is NOT NULL by graph contract.
_R3_COUNT_STAR_RE = re.compile(r"\bcount\s*\(\s*\*\s*\)", re.IGNORECASE)
_R3_MATCH_VAR_RE = re.compile(
    r"MATCH\s+\(\s*([A-Za-z_]\w*)\s*\)", re.IGNORECASE
)


def rewrite_count_star_to_count_prop(query: str) -> list[Variant]:
    if not _R3_COUNT_STAR_RE.search(query):
        return []
    vars_seen = _R3_MATCH_VAR_RE.findall(query)
    if len(vars_seen) != 1:
        # Multiple bound vars -> ambiguous which one carries non-null PK;
        # skip rather than fabricate a wrong rewrite.
        return []
    v = vars_seen[0]
    new = _R3_COUNT_STAR_RE.sub(f"count({v}.node_id)", query, count=1)
    if new == query:
        return []
    return [Variant(rule="count_star_to_count_prop", query=new)]


# --- R4 -------------------------------------------------------------------

# RETURN DISTINCT <proj>  ==  WITH DISTINCT <proj> RETURN DISTINCT <proj>
_R4_RE = re.compile(
    r"""RETURN\s+DISTINCT\s+(?P<proj>[^\n;]+?)\s*$""",
    re.IGNORECASE | re.VERBOSE,
)


_R4_BOUND_VAR_RE = re.compile(r"\(\s*([A-Za-z_]\w*)\s*(?:[:{]|\))")


def rewrite_distinct_idempotent(query: str) -> list[Variant]:
    m = _R4_RE.search(query.strip())
    if not m:
        return []
    proj = m.group("proj").strip().rstrip(";")
    body = query.strip()
    if body.endswith(";"):
        body = body[:-1]
    head = body[: m.start()].rstrip()
    # Pre-stage WITH DISTINCT over BOUND NODE VARIABLES (which never need
    # `AS` aliases) so the rewrite is valid Cypher across Neo4j / Memgraph
    # / Kuzu / FalkorDB. Property-expression aliasing rules diverge between
    # engines; bound-var form is universally accepted.
    vars_seen: list[str] = []
    seen: set[str] = set()
    for v in _R4_BOUND_VAR_RE.findall(head):
        if v.upper() in {"AS", "AND", "OR", "NOT", "IS", "NULL", "IN", "DISTINCT"}:
            continue
        if v not in seen:
            seen.add(v)
            vars_seen.append(v)
    if not vars_seen:
        return []
    new = f"{head} WITH DISTINCT " + ", ".join(vars_seen) + f" RETURN DISTINCT {proj}"
    return [Variant(rule="distinct_idempotent", query=new)]


# --- R5 -------------------------------------------------------------------

# WHERE A AND B  ==  WHERE B AND A  (commute on top-level AND, single clause).
_R5_RE = re.compile(
    r"""WHERE\s+(?P<lhs>.+?)\s+AND\s+(?P<rhs>.+?)(?=\s+RETURN\b|\s+WITH\b|\s+ORDER\b|\s*$)""",
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)


def _balanced(expr: str) -> bool:
    depth = 0
    for ch in expr:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def rewrite_and_commutative(query: str) -> list[Variant]:
    m = _R5_RE.search(query)
    if not m:
        return []
    lhs, rhs = m.group("lhs").strip(), m.group("rhs").strip()
    # Guard against nested OR which would change semantics if mis-split.
    if not (_balanced(lhs) and _balanced(rhs)):
        return []
    if re.search(r"\bOR\b", lhs, re.IGNORECASE) or re.search(
        r"\bOR\b", rhs, re.IGNORECASE
    ):
        return []
    new = query[: m.start()] + f"WHERE {rhs} AND {lhs}" + query[m.end() :]
    if new == query:
        return []
    return [Variant(rule="and_commutative", query=new)]


# --- R6 -------------------------------------------------------------------

# Split top-level UNION ALL and re-emit in a different order. Bag-union is
# both commutative and associative, so any permutation must yield the same
# bag of rows. For >=2 parts we emit the reverse permutation, which is
# distinct from the original whenever len(parts) >= 2.
_R6_SPLIT_RE = re.compile(r"\s+UNION\s+ALL\s+", re.IGNORECASE)


def rewrite_union_all_associative(query: str) -> list[Variant]:
    parts = _R6_SPLIT_RE.split(query)
    if len(parts) < 2:
        return []
    reversed_parts = list(reversed(parts))
    if reversed_parts == parts:
        return []
    new = " UNION ALL ".join(p.strip() for p in reversed_parts)
    return [Variant(rule="union_all_associative", query=new)]


# --- registry --------------------------------------------------------------

RULES = (
    rewrite_match_where_to_pattern,
    rewrite_optional_isnull_to_notexists,
    rewrite_count_star_to_count_prop,
    rewrite_distinct_idempotent,
    rewrite_and_commutative,
    rewrite_union_all_associative,
)


def generate_variants(query: str) -> list[Variant]:
    """Apply all rewrite rules; return the union of produced variants."""
    out: list[Variant] = []
    seen: set[str] = {query.strip()}
    for rule in RULES:
        for v in rule(query):
            key = v.query.strip()
            if key in seen:
                continue
            seen.add(key)
            out.append(v)
    return out
