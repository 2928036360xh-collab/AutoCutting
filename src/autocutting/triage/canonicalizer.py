"""Cross-backend canonicalization of query result rows.

Different backends serialize the same logical answer in different ways:

* Neo4j returns nodes as objects/dicts, paths as ``[node, rel, node, ...]``
  sequences, and relationships as either type strings or dicts.
* The in-process NetworkX adapter returns flat tuples / plain lists.
* py2neo Records expose ``.data()``.

For metamorphic / differential testing we don't care about *shape*; we only
care about the *logical content* of each row (start id, end id, ordered list
of node ids along the path, scalar aggregates, ...). This module produces a
canonical, hashable key for every row keyed on ``query_type``.

The canonical form is intentionally lossy: if two rows differ only in
serialization, they collapse to the same key; if they differ in any logically
observable way, they stay distinct.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping


# Templates whose answer is ordered: their rows are produced under
# `WITH ... ORDER BY ... LIMIT` semantics so two backends emitting the
# same multiset of rows in different orders is itself a bug. The diff
# layer reads this set and switches from multiset comparison to ordered
# tuple comparison on these templates only.
#
# Only templates that actually expose a row order to the client belong
# here: they must (a) have an ``ORDER BY`` clause and (b) return the
# ordered rows themselves (not a scalar like ``count(...)``). Templates
# that lack ORDER BY produce an unspecified order — declaring them
# order-sensitive turns every backend that happens to scan the graph
# in a different physical order into a "bug", which is a false positive.
ORDER_SENSITIVE_TEMPLATES: frozenset[str] = frozenset({
    "pipeline_skip_limit",      # ORDER BY s, t SKIP/LIMIT, returns rows
    "with_order_limit_rows",    # ORDER BY n.node_id LIMIT, returns ids
})


def canonicalize_row(row: Any, query_type: str) -> tuple:
    """Return a hashable canonical key for ``row`` under ``query_type``."""
    qt = (query_type or "").lower()
    if qt in {"path", "paths", "shortest_path", "reachability", "var_path",
              "undirected_path"}:
        return _canonical_path(row)
    if qt in {"triangle"}:
        return _canonical_triangle(row)
    if qt in {
        "aggregate",
        # Scalar / vector aggregates introduced by the extended template
        # set: they all return a single (or few) rows of (key -> scalar)
        # pairs and are compared structurally by sorted key + rounded
        # float value.
        "label_filter",
        "property_filter",
        "optional_match",
        "triangle_count",
        "pattern_count",
        "with_order_limit",
        "negation",
        # GDsmith / GraphGenie group-by aggregates: each row is a
        # ``(group_key, count)`` pair so the per-row aggregate canonical
        # form (sorted keys + rounded floats) is the right comparator.
        "length_distribution",
        "degree_histogram",
        "case_classification",
    }:
        return _canonical_aggregate(row)
    if qt in {"distinct_neighbors"}:
        # Row-set of {neighbour_id: <id>} — collapse to a sorted-id key.
        return _canonical_distinct_id(row, "neighbour_id")
    if qt == "with_order_limit_rows":
        return _canonical_distinct_id(row, "id")
    if qt == "exists_subquery":
        return _canonical_distinct_id(row, "id")
    if qt in {"two_hop_pairs", "apr_two_hop", "union_in_out", "var_len_zero",
              "unwind_collect", "pipeline_skip_limit", "list_predicate_path"}:
        return _canonical_pair(row, "s", "t")
    if qt in {"coalesce_pairs", "pattern_comprehension", "nested_call_union"}:
        return _canonical_pair(row, "id", "partner_id")
    if qt == "call_subquery":
        # ``id, partner_id`` (partner_id is the integer out-degree, not a
        # node id, but the pair canonicalizer treats it as opaque).
        return _canonical_pair(row, "id", "partner_id")
    if qt == "named_path_metrics":
        # 4-column row (s, t, L, N). Canonicalize as (pair, L, N).
        fields = _row_to_mapping(row)
        return (
            "path_metrics",
            _node_identifier(fields.get("s")),
            _node_identifier(fields.get("t")),
            fields.get("L"),
            fields.get("N"),
        )
    if qt == "gds_wcc":
        # Per-node component label. The integer ID itself is implementation
        # defined (Neo4j GDS uses internal node ids; MAGE uses an arbitrary
        # representative id) so we DO NOT compare it directly. Instead each
        # row contributes ``("wcc_member", node_id, raw_component_id)`` and
        # the differential layer post-processes the row set into a
        # frozenset-of-frozensets partition before comparing — see
        # ``_partition_from_wcc_rows`` below.
        fields = _row_to_mapping(row)
        return (
            "wcc_member",
            _node_identifier(fields.get("node_id")),
            _freeze(fields.get("component")),
        )
    if qt == "gds_pagerank":
        # PageRank scores are floats; round to 5 decimals for cross-backend
        # tolerance. Earlier we rounded to 3 decimals, which silently
        # masked drift up to 5e-4 — large enough to hide real per-node
        # divergences between Neo4j GDS and MAGE PageRank. Five decimals
        # is well below the legitimate ε (1e-4 in the partition oracle)
        # and surfaces those bugs without producing FPs.
        fields = _row_to_mapping(row)
        node_id = _node_identifier(fields.get("node_id"))
        score = fields.get("score")
        if isinstance(score, (int, float)):
            score = round(float(score), 5)
        return ("pagerank", node_id, score)
    if qt == "gds_scc":
        # Same shape as gds_wcc; component_id is implementation-defined.
        fields = _row_to_mapping(row)
        return (
            "scc_member",
            _node_identifier(fields.get("node_id")),
            _freeze(fields.get("component")),
        )
    if qt == "gds_triangle_count":
        fields = _row_to_mapping(row)
        return (
            "triangle_count",
            _node_identifier(fields.get("node_id")),
            int(fields["triangleCount"]) if fields.get("triangleCount") is not None else None,
        )
    if qt == "gds_kcore":
        fields = _row_to_mapping(row)
        return (
            "kcore",
            _node_identifier(fields.get("node_id")),
            int(fields["coreValue"]) if fields.get("coreValue") is not None else None,
        )
    if qt == "gds_harmonic_centrality":
        fields = _row_to_mapping(row)
        node_id = _node_identifier(fields.get("node_id"))
        c = fields.get("centrality")
        if isinstance(c, (int, float)):
            c = round(float(c), 3)
        return ("harmonic", node_id, c)
    return ("generic", _freeze(row))


def canonicalize_wcc_summary(rows: Iterable[Any]) -> tuple:
    """Implementation-independent WCC partition signature.

    Returns ``("wcc_summary", num_components, sorted_component_sizes)``
    so two backends emitting different *raw* component ids but the same
    logical partition collapse to the same key, while a backend that
    splits or merges components surfaces as a different key.
    """
    groups: dict[Any, int] = {}
    for row in rows:
        fields = _row_to_mapping(row)
        if "component" not in fields:
            continue
        cid = _freeze(fields["component"])
        groups[cid] = groups.get(cid, 0) + 1
    sizes = tuple(sorted(groups.values()))
    return ("wcc_summary", len(sizes), sizes)


def canonical_diff(
    rows_a: Iterable[Any],
    rows_b: Iterable[Any],
    query_type: str,
) -> tuple[list[tuple], list[tuple]]:
    """Return (only_in_a, only_in_b) under canonical equivalence.

    Each element of the returned lists is the canonical key of a logically
    distinct row (or a duplicate count, since we use ``Counter``).

    For ``ORDER_SENSITIVE_TEMPLATES`` the comparison is positional rather
    than multiset: row i in A must canonicalize to row i in B, otherwise
    both sequences appear in their entirety in the diff (preserving the
    bug shape "same multiset, different order").
    """
    qt = (query_type or "").lower()
    if qt in ORDER_SENSITIVE_TEMPLATES:
        seq_a = [canonicalize_row(r, query_type) for r in rows_a]
        seq_b = [canonicalize_row(r, query_type) for r in rows_b]
        if seq_a == seq_b:
            return [], []
        # Surface the full positional sequences so triage can see the
        # ordering disagreement, not just the multiset symmetric diff.
        return seq_a, seq_b
    counter_a: Counter[tuple] = Counter()
    counter_b: Counter[tuple] = Counter()
    for row in rows_a:
        counter_a[canonicalize_row(row, query_type)] += 1
    for row in rows_b:
        counter_b[canonicalize_row(row, query_type)] += 1
    only_a = list((counter_a - counter_b).elements())
    only_b = list((counter_b - counter_a).elements())
    return only_a, only_b


# ---------------------------------------------------------------------------
# Per-query-type canonicalizers
# ---------------------------------------------------------------------------
def _canonical_path(row: Any) -> tuple:
    fields = _row_to_mapping(row)
    start = _node_identifier(fields.get("start"))
    end = _node_identifier(fields.get("finish", fields.get("end")))
    edges = _extract_path_edges(fields)
    if (start is None or end is None) and isinstance(fields.get("pair"), (list, tuple)):
        pair = fields["pair"]
        if len(pair) >= 2:
            start = _node_identifier(pair[0]) if start is None else start
            end = _node_identifier(pair[1]) if end is None else end
    if edges:
        start = edges[0][0] if start is None else start
        end = edges[-1][1] if end is None else end
    return ("path", start, end, tuple(edges))


def _canonical_triangle(row: Any) -> tuple:
    fields = _row_to_mapping(row)
    members = sorted(
        _node_identifier(fields.get(name))
        for name in ("a", "b", "c")
        if name in fields
    )
    return ("triangle", tuple(members))


def _canonical_aggregate(row: Any, *, ndigits: int = 5) -> tuple:
    fields = _row_to_mapping(row)
    items: list[tuple[str, Any]] = []
    for key in sorted(fields):
        value = fields[key]
        if isinstance(value, float):
            value = round(value, ndigits)
        items.append((str(key), _freeze(value)))
    return ("aggregate", tuple(items))


def _canonical_distinct_id(row: Any, key: str) -> tuple:
    """Canonical key for single-column row sets like DISTINCT n.id rows."""
    fields = _row_to_mapping(row)
    if key in fields:
        return ("distinct_id", _node_identifier(fields[key]))
    # Single-element tuple / scalar fallback.
    if isinstance(row, (list, tuple)) and len(row) == 1:
        return ("distinct_id", _node_identifier(row[0]))
    return ("distinct_id", _node_identifier(row))


def _canonical_pair(row: Any, key_a: str, key_b: str) -> tuple:
    """Canonical key for two-column ``(a, b)`` pair row-sets.

    Used for templates like ``two_hop_pairs`` / ``coalesce_pairs`` /
    ``var_len_zero`` where every row is a logical pair of node ids.
    Falls back to positional access when the row is a 2-tuple without
    named columns (e.g. raw NetworkX-style results).
    """
    fields = _row_to_mapping(row)
    if key_a in fields or key_b in fields:
        return (
            "pair",
            _node_identifier(fields.get(key_a)),
            _node_identifier(fields.get(key_b)),
        )
    if isinstance(row, (list, tuple)) and len(row) >= 2:
        return (
            "pair",
            _node_identifier(row[0]),
            _node_identifier(row[1]),
        )
    return ("pair", _node_identifier(row), None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _row_to_mapping(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, Mapping):
        return dict(row)
    if hasattr(row, "data") and callable(row.data):
        try:
            return dict(row.data())
        except TypeError:
            pass
    if hasattr(row, "keys") and callable(row.keys):
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:
            pass
    if isinstance(row, tuple):
        # Frozen mapping: tuple of (key, value) pairs.
        if all(isinstance(item, tuple) and len(item) == 2 for item in row):
            return {str(k): v for k, v in row}
    return {}


def _node_identifier(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (str, int)):
        return value
    if isinstance(value, Mapping):
        for key in ("node_id", "id", "identity", "name"):
            if key in value:
                return value[key]
        # Fallback: stringify the whole mapping.
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    properties = getattr(value, "properties", None)
    if isinstance(properties, Mapping):
        for key in ("node_id", "id", "identity", "name"):
            if key in properties:
                return properties[key]
    if isinstance(value, tuple):
        # Frozen mapping form.
        as_dict = {k: v for k, v in value if isinstance(value, tuple)}
        if as_dict:
            for key in ("node_id", "id", "identity", "name"):
                if key in as_dict:
                    return as_dict[key]
        return value
    if hasattr(value, "identity"):
        return getattr(value, "identity")
    return _freeze(value)


def _extract_path_edges(fields: Mapping[str, Any]) -> list[tuple[Any, Any]]:
    if "path_edges" in fields:
        edges = fields["path_edges"]
        return [_normalize_edge(edge) for edge in edges if _normalize_edge(edge)]
    if "edges" in fields:
        edges = fields["edges"]
        return [_normalize_edge(edge) for edge in edges if _normalize_edge(edge)]
    if "path" in fields:
        return _path_value_to_edges(fields["path"])
    return []


def _normalize_edge(edge: Any) -> tuple[Any, Any] | None:
    if isinstance(edge, Mapping):
        src = edge.get("source") or edge.get("src") or edge.get("start")
        dst = edge.get("target") or edge.get("dst") or edge.get("end")
        if src is not None and dst is not None:
            return (_node_identifier(src), _node_identifier(dst))
        return None
    if isinstance(edge, (list, tuple)) and len(edge) >= 2:
        return (_node_identifier(edge[0]), _node_identifier(edge[1]))
    return None


def _path_value_to_edges(value: Any) -> list[tuple[Any, Any]]:
    # Kuzu returns ``path`` as a mapping ``{'_nodes': [...], '_rels': [...]}``
    # (with leading-underscore keys). Reduce that to an ordered edge list
    # using the node sequence so it canonicalizes the same way as the Neo4j
    # / NetworkX list-shaped paths below.
    if isinstance(value, Mapping):
        nodes = value.get("_nodes") or value.get("nodes")
        if isinstance(nodes, (list, tuple)) and len(nodes) >= 2:
            ids = [_node_identifier(n) for n in nodes]
            return [(ids[i], ids[i + 1]) for i in range(len(ids) - 1)]
        return []
    nodes_method = getattr(value, "nodes", None)
    if callable(nodes_method):
        try:
            nodes = nodes_method()
        except TypeError:
            nodes = None
        if isinstance(nodes, (list, tuple)) and len(nodes) >= 2:
            ids = [_node_identifier(node) for node in nodes]
            return [(ids[index], ids[index + 1]) for index in range(len(ids) - 1)]

    if not isinstance(value, (list, tuple)) or not value:
        return []

    # Case 1: flat list of node identifiers.
    if all(not isinstance(item, (list, tuple, Mapping)) for item in value):
        return [
            (_node_identifier(value[i]), _node_identifier(value[i + 1]))
            for i in range(len(value) - 1)
        ]

    # Case 2: list of edge-like tuples already.
    if all(
        isinstance(item, (list, tuple))
        and len(item) == 2
        and not isinstance(item[0], (list, tuple, Mapping))
        for item in value
    ):
        return [(_node_identifier(s), _node_identifier(d)) for s, d in value]

    # Case 3: Neo4j-style [node, rel, node, rel, ...] (odd length, alternating).
    if len(value) >= 3 and len(value) % 2 == 1:
        nodes: list[Any] = []
        ok = True
        for index in range(0, len(value), 2):
            node_id = _node_identifier(value[index])
            if node_id is None:
                ok = False
                break
            nodes.append(node_id)
        if ok:
            return [(nodes[i], nodes[i + 1]) for i in range(len(nodes) - 1)]

    return []


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, set):
        return tuple(sorted(_freeze(item) for item in value))
    return value
