"""Partition oracle (GSlicer-style Algorithm 1).

For graph algorithms whose value is sensitive to disconnected components
(PageRank, harmonic centrality) or whose set membership is monotone under
edge addition (WCC, SCC, triangle count, k-core), we can verify the SUT
*without* a second backend by exploiting natural disconnected structure.

Strategy
--------
1. Find the weakly-connected components (WCCs) of the graph.
2. If there is only one WCC, skip the oracle (no invariant to check).
3. Run the algorithm on the full graph G and on each WCC subgraph G_i.
4. Verify a per-template invariant that holds when G is the disjoint union
   of the G_i (which it is by construction, since WCCs share no edges):

   - ``gds_pagerank``, ``gds_harmonic_centrality``: per-node value on G_i
     equals per-node value on G (strict ε-absolute). Holds for unnormalized
     PageRank because score depends only on edges incident to the node and
     no edges cross WCC boundaries. Memgraph normalises so the invariant
     holds only for Neo4j GDS — this oracle therefore restricts itself to
     a single backend (the caller picks one Neo4j-eligible backend).
   - ``gds_wcc``, ``gds_scc``: same-component-in-G_i ⇒ same-component-in-G.
     This is subgraph monotonicity: paths in G_i exist in G as well.
   - ``gds_triangle_count``, ``gds_kcore``: per-node value on G_i equals
     per-node value on G (in fact, the value is determined by the WCC the
     node belongs to, not by other WCCs).

A violation is an executable proof of a backend bug — it does not depend on
any second backend agreeing or disagreeing, so it has zero cross-implementation
FP surface (the kind of FP that bit our cross-backend pagerank diff).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from autocutting.graph_model import PropertyGraph


@dataclass(slots=True, frozen=True)
class PartitionOracleSpec:
    """A single GSlicer-style oracle specification.

    ``cutting_mode`` is ``lossless`` for the GDS WCC partition oracle (no
    cut edges between checked blocks) and ``lossy`` for specs that combine
    block results with an explicit ``cut_impact`` accounting for the edges
    that cross blocks.

    Lossy fields make the algebra explicit so bug payloads, coverage and
    telemetry expose enough to reproduce / audit a violation:

    * ``result_shape`` — ``rowset`` | ``scalar_count`` | ``per_node_value``
      | ``component_map``.
    * ``combine`` — how block results are aggregated (e.g. ``bag_union``,
      ``sum``, ``wcc_block_restriction``).
    * ``compare`` — ``equal`` | ``eps_equal`` | ``exact_integer`` |
      ``implication`` | ``subset`` | ``superset``.
    * ``cut_impact`` — how the cut-edge contribution is reconciled
      (``none``, ``filter_cut_crossing_paths``,
      ``filter_cut_crossing_triangles``, ``filter_cut_crossing_two_hops``,
      ``filter_cut_crossing_bowties``, ``add_cut_edge_count``).
    * ``proof_note`` — short justification. Lossy specs without a proof
      note are rejected by ``verify_partition_lossy`` so that no unsound
      invariant can quietly raise a "bug".
    """

    template: str
    invariant: str
    value_key: str | None = None
    cutting_mode: str = "lossless"
    combine: str = "wcc_block_restriction"
    compare: str = "equal"
    source: str = "manual"
    result_shape: str = "per_node_value"
    cut_impact: str = "none"
    proof_note: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "invariant": self.invariant,
            "value_key": self.value_key,
            "cutting_mode": self.cutting_mode,
            "combine": self.combine,
            "compare": self.compare,
            "source": self.source,
            "result_shape": self.result_shape,
            "cut_impact": self.cut_impact,
            "proof_note": self.proof_note,
        }


# Templates that participate in the partition oracle (vs. cross-backend
# differential). NOTE: gds_harmonic_centrality is NOT registered. Harmonic
# centrality in GDS is normalized by (N-1), so the per-node value depends on the
# subgraph size and the strict ε-absolute invariant fails by design.
PARTITION_ORACLE_SPECS: dict[str, PartitionOracleSpec] = {
    "gds_pagerank": PartitionOracleSpec(
        template="gds_pagerank",
        invariant="per_node_eps",
        value_key="score",
        compare="eps_equal",
    ),
    "gds_wcc": PartitionOracleSpec(
        template="gds_wcc",
        invariant="same_component_implication",
        value_key="component",
        combine="same_component_in_block_implies_same_component_in_full",
        compare="implication",
    ),
    "gds_scc": PartitionOracleSpec(
        template="gds_scc",
        invariant="same_component_implication",
        value_key="component",
        combine="same_component_in_block_implies_same_component_in_full",
        compare="implication",
    ),
    "gds_triangle_count": PartitionOracleSpec(
        template="gds_triangle_count",
        invariant="per_node_eps_int",
        value_key="triangleCount",
        compare="exact_integer",
    ),
    "gds_kcore": PartitionOracleSpec(
        template="gds_kcore",
        invariant="per_node_eps_int",
        value_key="coreValue",
        compare="exact_integer",
    ),
}

# Backward-compatible shorthand used by older imports/tests.
PARTITION_ORACLE_TEMPLATES: dict[str, str] = {
    template: spec.invariant for template, spec in PARTITION_ORACLE_SPECS.items()
}


def lookup_partition_oracle_spec(template: str) -> PartitionOracleSpec | None:
    return PARTITION_ORACLE_SPECS.get(template)


@dataclass(slots=True)
class PartitionOracleViolation:
    template: str
    backend: str
    invariant: str
    block_index: int
    node_id: str
    full_value: Any = None
    block_value: Any = None
    abs_diff: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "backend": self.backend,
            "invariant": self.invariant,
            "block_index": self.block_index,
            "node_id": self.node_id,
            "full_value": self.full_value,
            "block_value": self.block_value,
            "abs_diff": self.abs_diff,
            "extra": dict(self.extra),
        }


def find_wccs(graph: PropertyGraph) -> list[set[str]]:
    """Return the list of weakly-connected components (sets of node ids)."""
    parent: dict[str, str] = {n: n for n in graph.nodes}

    def find(x: str) -> str:
        # Path-compressed union-find.
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            nxt = parent[x]
            parent[x] = root
            x = nxt
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for e in graph.edges:
        if e.source in parent and e.target in parent:
            union(e.source, e.target)

    groups: dict[str, set[str]] = {}
    for n in graph.nodes:
        groups.setdefault(find(n), set()).add(n)
    return list(groups.values())


def subgraph_for_nodes(graph: PropertyGraph, node_ids: set[str]) -> PropertyGraph:
    """Build a fresh PropertyGraph induced by ``node_ids``."""
    sub = PropertyGraph()
    for nid in node_ids:
        n = graph.nodes[nid]
        sub.add_node(nid, labels=n.labels, properties=n.properties)
    for e in graph.edges:
        if e.source in node_ids and e.target in node_ids:
            sub.add_edge(e.source, e.target, e.edge_type, properties=e.properties)
    return sub


def duplicate_for_partition(graph: PropertyGraph, suffix: str = "_dup") -> PropertyGraph:
    """Return a graph that contains ``graph`` plus an isomorphic copy.

    All node ids in the copy are suffixed with ``suffix`` so the two
    halves are guaranteed to be in distinct WCCs (no cross-edges). Used
    by the partition oracle to manufacture multi-WCC inputs when the
    natural seed graph has only a single connected component, which
    otherwise causes a ~100 % skip rate on the GDS templates.

    The duplicated half is structurally identical, so the partition
    invariant (per-node ε on PageRank/triangles/k-core, set-implication
    on WCC/SCC) must hold for both halves independently. A violation
    therefore still proves a backend bug.
    """
    out = PropertyGraph()
    # Original half — copy verbatim.
    for nid, node in graph.nodes.items():
        out.add_node(nid, labels=node.labels, properties=dict(node.properties))
    for e in graph.edges:
        out.add_edge(e.source, e.target, e.edge_type, properties=dict(e.properties))
    # Duplicated half — rename ids, copy edges with renamed endpoints.
    for nid, node in graph.nodes.items():
        out.add_node(
            f"{nid}{suffix}",
            labels=node.labels,
            properties=dict(node.properties),
        )
    for e in graph.edges:
        out.add_edge(
            f"{e.source}{suffix}",
            f"{e.target}{suffix}",
            e.edge_type,
            properties=dict(e.properties),
        )
    return out


# ---------------------------------------------------------------------------
# Row extraction helpers (mirrors what the canonicalizer does for diff oracle).
# ---------------------------------------------------------------------------


def _row_to_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return row
    if hasattr(row, "data") and callable(row.data):
        try:
            return dict(row.data())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(row, "_asdict"):
        try:
            return dict(row._asdict())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(row, "keys"):
        try:
            return {k: row[k] for k in row.keys()}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _node_id_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for k in ("node_id", "id", "name"):
            if k in value:
                return str(value[k])
    return str(value)


def _index_by_node(rows: list[Any], value_key: str) -> dict[str, Any]:
    """Map node_id -> value for rows shaped {node_id, <value_key>}."""
    out: dict[str, Any] = {}
    for r in rows:
        d = _row_to_dict(r)
        if "node_id" not in d:
            continue
        if value_key not in d:
            continue
        out[_node_id_of(d["node_id"])] = d[value_key]
    return out


def _wcc_partition_from_rows(rows: list[Any]) -> dict[str, frozenset[str]]:
    """Build node_id -> frozenset(other nodes in same component)."""
    groups: dict[Any, list[str]] = {}
    for r in rows:
        d = _row_to_dict(r)
        if "node_id" not in d or "component" not in d:
            continue
        groups.setdefault(d["component"], []).append(_node_id_of(d["node_id"]))
    out: dict[str, frozenset[str]] = {}
    for members in groups.values():
        fs = frozenset(members)
        for m in members:
            out[m] = fs
    return out


# ---------------------------------------------------------------------------
# Verifiers per invariant
# ---------------------------------------------------------------------------


_VALUE_KEY = {
    template: spec.value_key
    for template, spec in PARTITION_ORACLE_SPECS.items()
    if spec.value_key is not None
}


def _verify_per_node_eps(
    *,
    template: str,
    backend: str,
    full_rows: list[Any],
    block_rows_per_wcc: list[list[Any]],
    wccs: list[set[str]],
    eps: float,
    integer: bool = False,
    value_key: str | None = None,
) -> list[PartitionOracleViolation]:
    """Per-node value on the WCC subgraph must equal the value on the full
    graph, restricted to that WCC's nodes. Tolerance is `eps` (absolute)
    for floats, exact for integer-valued algorithms."""
    key = value_key or _VALUE_KEY[template]
    full_index = _index_by_node(full_rows, key)
    violations: list[PartitionOracleViolation] = []
    for i, (members, block_rows) in enumerate(zip(wccs, block_rows_per_wcc)):
        block_index = _index_by_node(block_rows, key)
        for nid in members:
            fv = full_index.get(nid)
            bv = block_index.get(nid)
            if fv is None or bv is None:
                # Missing rows for one side is itself a violation: every
                # node should appear in both result sets.
                violations.append(
                    PartitionOracleViolation(
                        template=template,
                        backend=backend,
                        invariant="missing_node_in_result",
                        block_index=i,
                        node_id=nid,
                        full_value=fv,
                        block_value=bv,
                    )
                )
                continue
            if integer:
                if int(fv) != int(bv):
                    violations.append(
                        PartitionOracleViolation(
                            template=template,
                            backend=backend,
                            invariant="per_node_integer_mismatch",
                            block_index=i,
                            node_id=nid,
                            full_value=fv,
                            block_value=bv,
                            abs_diff=float(abs(int(fv) - int(bv))),
                        )
                    )
            else:
                try:
                    diff = abs(float(fv) - float(bv))
                except (TypeError, ValueError):
                    continue
                if diff > eps:
                    violations.append(
                        PartitionOracleViolation(
                            template=template,
                            backend=backend,
                            invariant="per_node_eps_violation",
                            block_index=i,
                            node_id=nid,
                            full_value=fv,
                            block_value=bv,
                            abs_diff=diff,
                            extra={"eps": eps},
                        )
                    )
    return violations


def _verify_same_component_implication(
    *,
    template: str,
    backend: str,
    full_rows: list[Any],
    block_rows_per_wcc: list[list[Any]],
    wccs: list[set[str]],
) -> list[PartitionOracleViolation]:
    """If two nodes share a component in a WCC subgraph, they must share a
    component in the full graph. (Subgraph monotonicity for connectivity.)"""
    full_partition = _wcc_partition_from_rows(full_rows)
    violations: list[PartitionOracleViolation] = []
    for i, (members, block_rows) in enumerate(zip(wccs, block_rows_per_wcc)):
        sub_partition = _wcc_partition_from_rows(block_rows)
        for nid in members:
            sub_group = sub_partition.get(nid)
            full_group = full_partition.get(nid)
            if sub_group is None or full_group is None:
                violations.append(
                    PartitionOracleViolation(
                        template=template,
                        backend=backend,
                        invariant="missing_node_in_result",
                        block_index=i,
                        node_id=nid,
                        full_value=full_group,
                        block_value=sub_group,
                    )
                )
                continue
            # Every node that is in the same sub-component as nid must
            # also be in the same full-graph component as nid.
            for other in sub_group:
                if other == nid:
                    continue
                if other not in full_group:
                    violations.append(
                        PartitionOracleViolation(
                            template=template,
                            backend=backend,
                            invariant="same_component_implication_violation",
                            block_index=i,
                            node_id=nid,
                            extra={"other_node": other},
                        )
                    )
                    # One witness per sub-component pair is enough.
                    break
    return violations


# ---------------------------------------------------------------------------
# Lossy partition oracle (cuts present)
# ---------------------------------------------------------------------------
#
# The WCC-based oracle above is *lossless*: blocks are weakly-connected
# components so no edge crosses block boundaries. The lossy oracle below
# allows arbitrary node-disjoint partitions where some edges *do* cross
# blocks (``cut_edges``). For each registered template we provide a
# witness extractor + cut_impact rule so the full-graph result can be
# reconciled with the bag-union of block results minus the cut-crossing
# witnesses.


def _normalize_cut_edges(cut_edges: Any) -> set[frozenset[str]]:
    """Return cut edges as undirected ``frozenset({src, tgt})`` keys.

    Parallel edges (multiple distinct relationships between the same
    endpoint pair) collapse to a single entry. This is what
    ``filter_cut_crossing_*`` predicates want (they only need to know
    "does this row touch any cut edge"). For counting cut-edge
    multiplicity use :func:`_count_cut_edge_multiplicity` instead.
    """
    out: set[frozenset[str]] = set()
    if not cut_edges:
        return out
    for e in cut_edges:
        if e is None:
            continue
        if hasattr(e, "source") and hasattr(e, "target"):
            s, t = e.source, e.target
        elif isinstance(e, (tuple, list)) and len(e) >= 2:
            s, t = e[0], e[1]
        elif isinstance(e, dict):
            s = e.get("source") or e.get("src") or e.get("from")
            t = e.get("target") or e.get("tgt") or e.get("to")
            if s is None or t is None:
                continue
        else:
            continue
        out.add(frozenset((str(s), str(t))))
    return out


def _count_cut_edge_multiplicity(cut_edges: Any) -> int:
    """Count cut edges WITH multiplicity (parallel edges count separately).

    ``edge_count`` and other ``add_cut_edge_count`` specs need the actual
    number of relationships removed by the partition, not the number of
    distinct unordered endpoint pairs.
    """
    if not cut_edges:
        return 0
    n = 0
    for e in cut_edges:
        if e is None:
            continue
        # Accept Edge objects, (src, tgt[, type]) tuples, and dicts.
        if (
            hasattr(e, "source") and hasattr(e, "target")
        ) or (
            isinstance(e, (tuple, list)) and len(e) >= 2
        ) or isinstance(e, dict):
            n += 1
    return n


def _row_path_edges(row: Any) -> list[tuple[str, str]]:
    """Extract ``[(src, tgt), ...]`` edges from a path row.

    Recognises a dict with key ``path_edges`` (preferred). As a fallback
    also accepts ``path`` rendered as a list of node ids ``[n0, n1, n2]``.
    Returns an empty list when neither shape is present.
    """
    d = _row_to_dict(row)
    if not d:
        return []
    edges = d.get("path_edges")
    if isinstance(edges, list):
        out: list[tuple[str, str]] = []
        for e in edges:
            if isinstance(e, (tuple, list)) and len(e) >= 2:
                out.append((str(e[0]), str(e[1])))
            elif isinstance(e, dict):
                s = e.get("source") or e.get("src") or e.get("from")
                t = e.get("target") or e.get("tgt") or e.get("to")
                if s is not None and t is not None:
                    out.append((str(s), str(t)))
        return out
    path = d.get("path")
    if isinstance(path, list) and len(path) >= 2:
        return [(str(path[i]), str(path[i + 1])) for i in range(len(path) - 1)]
    return []


def _row_triangle_nodes(row: Any) -> tuple[str, str, str] | None:
    d = _row_to_dict(row)
    if not d:
        return None
    if all(k in d for k in ("a", "b", "c")):
        return (_node_id_of(d["a"]), _node_id_of(d["b"]), _node_id_of(d["c"]))
    if "nodes" in d and isinstance(d["nodes"], (list, tuple)) and len(d["nodes"]) >= 3:
        ns = d["nodes"]
        return (_node_id_of(ns[0]), _node_id_of(ns[1]), _node_id_of(ns[2]))
    return None


def _row_two_hop_nodes(row: Any) -> tuple[str, str, str] | None:
    d = _row_to_dict(row)
    if not d:
        return None
    if all(k in d for k in ("s", "mid", "t")):
        return (_node_id_of(d["s"]), _node_id_of(d["mid"]), _node_id_of(d["t"]))
    if all(k in d for k in ("a", "b", "c")):
        return (_node_id_of(d["a"]), _node_id_of(d["b"]), _node_id_of(d["c"]))
    return None


def _row_bowtie_edges(row: Any) -> list[tuple[str, str]]:
    """A bowtie has 5 edges: two triangles sharing one node.

    Recognises either a ``motif_edges`` list (preferred) or the node tuple
    ``(center, a1, b1, a2, b2)`` with edges
    (center,a1),(a1,b1),(b1,center),(center,a2),(a2,b2),(b2,center) — i.e.
    the standard "two triangles sharing a vertex" shape (6 edges total).
    """
    d = _row_to_dict(row)
    if not d:
        return []
    edges = d.get("motif_edges")
    if isinstance(edges, list):
        out: list[tuple[str, str]] = []
        for e in edges:
            if isinstance(e, (tuple, list)) and len(e) >= 2:
                out.append((str(e[0]), str(e[1])))
        return out
    keys = ("center", "a1", "b1", "a2", "b2")
    if all(k in d for k in keys):
        c, a1, b1, a2, b2 = (_node_id_of(d[k]) for k in keys)
        return [(c, a1), (a1, b1), (b1, c), (c, a2), (a2, b2), (b2, c)]
    return []


_WITNESS_EXTRACTORS = {
    "filter_cut_crossing_paths": _row_path_edges,
    "filter_cut_crossing_triangles": lambda r: (
        [(t[0], t[1]), (t[1], t[2]), (t[0], t[2])]
        if (t := _row_triangle_nodes(r)) is not None else []
    ),
    "filter_cut_crossing_two_hops": lambda r: (
        [(t[0], t[1]), (t[1], t[2])]
        if (t := _row_two_hop_nodes(r)) is not None else []
    ),
    "filter_cut_crossing_bowties": _row_bowtie_edges,
}


def _row_is_cut_crossing(row: Any, cut_impact: str, cut_set: set[frozenset[str]]) -> bool:
    extractor = _WITNESS_EXTRACTORS.get(cut_impact)
    if extractor is None:
        return False
    for s, t in extractor(row):
        if frozenset((s, t)) in cut_set:
            return True
    return False


def _canonical_row_key(row: Any, spec: PartitionOracleSpec) -> tuple:
    """Reduce a row to a canonical hashable key for bag-union comparison.

    Falls back to a sorted tuple of (key, str(value)) pairs for unknown
    shapes so any row is comparable.
    """
    d = _row_to_dict(row)
    if not d:
        return ("__raw__", str(row))
    ci = spec.cut_impact
    if ci == "filter_cut_crossing_paths":
        return ("path", tuple(_row_path_edges(row)))
    if ci == "filter_cut_crossing_triangles":
        t = _row_triangle_nodes(row)
        if t is not None:
            return ("triangle", tuple(sorted(t)))
    if ci == "filter_cut_crossing_two_hops":
        t = _row_two_hop_nodes(row)
        if t is not None:
            # mid is the centre — preserve it; symmetrise endpoints.
            s, mid, tgt = t
            return ("two_hop", mid, tuple(sorted((s, tgt))))
    if ci == "filter_cut_crossing_bowties":
        edges = _row_bowtie_edges(row)
        if edges:
            return ("bowtie", tuple(sorted(tuple(sorted(e)) for e in edges)))
    return tuple(sorted((k, str(v)) for k, v in d.items()))


def _bag_counts(rows: list[Any], spec: PartitionOracleSpec) -> dict[tuple, int]:
    out: dict[tuple, int] = {}
    for r in rows:
        k = _canonical_row_key(r, spec)
        out[k] = out.get(k, 0) + 1
    return out


def _verify_lossy_rowset_bag_union(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list[Any],
    block_rows_per_block: list[list[Any]],
    cut_set: set[frozenset[str]],
) -> list[PartitionOracleViolation]:
    """Bag-union of block rows == full rows with cut-crossing rows removed.

    Cut-crossing filter is applied to *full_rows* using ``spec.cut_impact``;
    block rows are taken as-is (every block-internal row is by definition
    not cut-crossing since the block is node-disjoint and its subgraph
    has no cut edges).
    """
    filtered_full = [
        r for r in full_rows
        if not _row_is_cut_crossing(r, spec.cut_impact, cut_set)
    ]
    full_bag = _bag_counts(filtered_full, spec)
    block_bag: dict[tuple, int] = {}
    for rows in block_rows_per_block:
        for r in rows:
            k = _canonical_row_key(r, spec)
            block_bag[k] = block_bag.get(k, 0) + 1

    violations: list[PartitionOracleViolation] = []
    keys = set(full_bag) | set(block_bag)
    for k in keys:
        fv = full_bag.get(k, 0)
        bv = block_bag.get(k, 0)
        if spec.compare == "subset" and bv > fv:
            violations.append(PartitionOracleViolation(
                template=spec.template, backend=backend,
                invariant="lossy_rowset_subset_violation",
                block_index=-1, node_id=str(k),
                full_value=fv, block_value=bv,
                extra={"compare": "subset", "cut_impact": spec.cut_impact},
            ))
        elif spec.compare == "superset" and fv > bv:
            violations.append(PartitionOracleViolation(
                template=spec.template, backend=backend,
                invariant="lossy_rowset_superset_violation",
                block_index=-1, node_id=str(k),
                full_value=fv, block_value=bv,
                extra={"compare": "superset", "cut_impact": spec.cut_impact},
            ))
        elif spec.compare == "equal" and fv != bv:
            violations.append(PartitionOracleViolation(
                template=spec.template, backend=backend,
                invariant="lossy_rowset_bag_union_violation",
                block_index=-1, node_id=str(k),
                full_value=fv, block_value=bv,
                extra={"cut_impact": spec.cut_impact},
            ))
    return violations


def _scalar_count_value(rows: list[Any], spec: PartitionOracleSpec) -> int | None:
    """Extract a single integer scalar from a single-row result set."""
    if not rows:
        return 0
    d = _row_to_dict(rows[0])
    if not d:
        return None
    key = spec.value_key or "value"
    if key in d:
        try:
            return int(d[key])
        except (TypeError, ValueError):
            return None
    # Single-column fallback.
    if len(d) == 1:
        only = next(iter(d.values()))
        try:
            return int(only)
        except (TypeError, ValueError):
            return None
    return None


def _verify_lossy_scalar_sum_plus_cut(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list[Any],
    block_rows_per_block: list[list[Any]],
    cut_set: set[frozenset[str]],
    cut_edge_count: int | None = None,
) -> list[PartitionOracleViolation]:
    """full = sum(blocks) + |cut_edges|.

    Used by ``edge_count`` and similar scalar specs whose
    ``cut_impact == add_cut_edge_count``. ``cut_edge_count`` must reflect
    the number of physical cut relationships (parallel edges count
    separately); when omitted we fall back to ``len(cut_set)`` which is
    only correct for simple graphs.
    """
    full_val = _scalar_count_value(full_rows, spec)
    block_vals: list[int] = []
    for rows in block_rows_per_block:
        v = _scalar_count_value(rows, spec)
        if v is None:
            return [PartitionOracleViolation(
                template=spec.template, backend=backend,
                invariant="missing_scalar_in_block",
                block_index=len(block_vals), node_id="",
                full_value=full_val, block_value=None,
            )]
        block_vals.append(v)
    if full_val is None:
        return [PartitionOracleViolation(
            template=spec.template, backend=backend,
            invariant="missing_scalar_in_full",
            block_index=-1, node_id="",
            full_value=None, block_value=sum(block_vals),
        )]
    cuts = cut_edge_count if cut_edge_count is not None else len(cut_set)
    expected = sum(block_vals) + cuts
    if full_val != expected:
        return [PartitionOracleViolation(
            template=spec.template, backend=backend,
            invariant="lossy_scalar_sum_plus_cut_violation",
            block_index=-1, node_id="",
            full_value=full_val, block_value=expected,
            abs_diff=float(abs(full_val - expected)),
            extra={
                "block_values": block_vals,
                "cut_edges": cuts,
                "cut_endpoint_pairs": len(cut_set),
                "compare": spec.compare,
            },
        )]
    return []



def _verify_lossy_same_component_implication(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list,
    block_rows_per_block: list,
) -> list:
    """Same-component-in-block ⇒ same-component-in-full.

    Subgraph monotonicity: a path inside a block exists in the full
    graph too. Sound for arbitrary node-disjoint partitions (cut edges
    only fuse, never split). Mirrors :func:`_verify_same_component_implication`
    but indexed by block id, not WCC id.
    """
    full_partition = _wcc_partition_from_rows(full_rows)
    violations: list[PartitionOracleViolation] = []
    for i, block_rows in enumerate(block_rows_per_block):
        sub_partition = _wcc_partition_from_rows(block_rows)
        # Every node id seen in this block's result must appear in the
        # full partition; otherwise the block returned nodes the full
        # graph did not (a backend bug).
        for nid, sub_group in sub_partition.items():
            full_group = full_partition.get(nid)
            if full_group is None:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="missing_node_in_result",
                        block_index=i, node_id=nid,
                        full_value=None, block_value=list(sorted(sub_group)),
                    )
                )
                continue
            for other in sub_group:
                if other == nid:
                    continue
                if other not in full_group:
                    violations.append(
                        PartitionOracleViolation(
                            template=spec.template, backend=backend,
                            invariant="lossy_same_component_implication_violation",
                            block_index=i, node_id=nid,
                            extra={"other_node": other},
                        )
                    )
                    break
    return violations


def _verify_lossy_per_node_monotone_ge(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list,
    block_rows_per_block: list,
) -> list:
    """full_value(v) >= block_value(v) for every (v, block) where v ∈ block.

    Used by integer-valued per-node algorithms whose value can only
    decrease when edges are removed (triangle count, k-core). cut_impact
    is implicit: cut edges may add to full but never subtract from it.
    """
    key = spec.value_key
    if key is None:
        return []
    full_index = _index_by_node(full_rows, key)
    violations: list[PartitionOracleViolation] = []
    for i, block_rows in enumerate(block_rows_per_block):
        block_index = _index_by_node(block_rows, key)
        for nid, bv in block_index.items():
            fv = full_index.get(nid)
            if fv is None:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="missing_node_in_result",
                        block_index=i, node_id=nid,
                        full_value=None, block_value=bv,
                    )
                )
                continue
            try:
                fvi, bvi = int(fv), int(bv)
            except (TypeError, ValueError):
                continue
            if bvi > fvi:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="lossy_per_node_monotone_ge_violation",
                        block_index=i, node_id=nid,
                        full_value=fvi, block_value=bvi,
                        abs_diff=float(bvi - fvi),
                    )
                )
    return violations


def _index_by_pair(rows: list, value_key: str) -> dict[tuple[str, str], int]:
    """Map (s,t) -> min(value_key) for rows shaped {s, t, <value_key>}."""
    out: dict[tuple[str, str], int] = {}
    for r in rows:
        d = _row_to_dict(r)
        if "s" not in d or "t" not in d or value_key not in d:
            continue
        try:
            v = int(d[value_key])
        except (TypeError, ValueError):
            continue
        s_id = _node_id_of(d["s"])
        t_id = _node_id_of(d["t"])
        # Canonicalise undirected pair.
        key = (s_id, t_id) if s_id <= t_id else (t_id, s_id)
        prev = out.get(key)
        if prev is None or v < prev:
            out[key] = v
    return out


def _verify_lossy_per_pair_monotone_le(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list,
    block_rows_per_block: list,
) -> list:
    """full_value(s,t) <= block_value(s,t) for every (s,t) seen in a block.

    Used by shortest-path-length oracles: removing edges (restricting to
    a block) cannot shorten a path, so the block-restricted shortest
    distance is an upper bound on the full-graph shortest distance.
    cut_impact is implicit: cut edges may only shorten paths in the full
    graph, never lengthen them.
    """
    key = spec.value_key
    if key is None:
        return []
    full_index = _index_by_pair(full_rows, key)
    violations: list[PartitionOracleViolation] = []
    for i, block_rows in enumerate(block_rows_per_block):
        block_index = _index_by_pair(block_rows, key)
        for pair, bv in block_index.items():
            fv = full_index.get(pair)
            if fv is None:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="missing_pair_in_full",
                        block_index=i, node_id=f"{pair[0]}|{pair[1]}",
                        full_value=None, block_value=bv,
                        extra={"s": pair[0], "t": pair[1]},
                    )
                )
                continue
            if fv > bv:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="lossy_per_pair_monotone_le_violation",
                        block_index=i, node_id=f"{pair[0]}|{pair[1]}",
                        full_value=fv, block_value=bv,
                        abs_diff=float(fv - bv),
                        extra={"s": pair[0], "t": pair[1]},
                    )
                )
    return violations


def _verify_lossy_per_pair_monotone_ge(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list,
    block_rows_per_block: list,
) -> list:
    """full_value(s,t) >= block_value(s,t) for every (s,t) seen in a block.

    Used by path-multiplicity oracles: every (s,t) path lying entirely
    inside a block is also a path in the full graph, and cut edges may
    add further paths. Therefore the block path count is a lower bound
    on the full path count.
    """
    key = spec.value_key
    if key is None:
        return []
    full_index = _index_by_pair(full_rows, key)
    violations: list[PartitionOracleViolation] = []
    for i, block_rows in enumerate(block_rows_per_block):
        block_index = _index_by_pair(block_rows, key)
        for pair, bv in block_index.items():
            fv = full_index.get(pair)
            if fv is None:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="missing_pair_in_full",
                        block_index=i, node_id=f"{pair[0]}|{pair[1]}",
                        full_value=None, block_value=bv,
                        extra={"s": pair[0], "t": pair[1]},
                    )
                )
                continue
            if bv > fv:
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="lossy_per_pair_monotone_ge_violation",
                        block_index=i, node_id=f"{pair[0]}|{pair[1]}",
                        full_value=fv, block_value=bv,
                        abs_diff=float(bv - fv),
                        extra={"s": pair[0], "t": pair[1]},
                    )
                )
    return violations


def _index_pair_set(rows: list) -> set[tuple[str, str]]:
    """Return canonical undirected (s,t) pairs from rows shaped {s, t, ...}."""
    out: set[tuple[str, str]] = set()
    for r in rows:
        d = _row_to_dict(r)
        if "s" not in d or "t" not in d:
            continue
        s_id = _node_id_of(d["s"])
        t_id = _node_id_of(d["t"])
        out.add((s_id, t_id) if s_id <= t_id else (t_id, s_id))
    return out


def _verify_lossy_pair_subset(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list,
    block_rows_per_block: list,
) -> list:
    """Every (s,t) returned by a block must also be returned by the full graph.

    Removing edges (restricting to a block) can only remove reachability,
    never add it, so block reachable pairs subset full reachable pairs.
    cut_impact is implicit: cut edges may only ADD reachability in the
    full graph, never remove it.
    """
    full_pairs = _index_pair_set(full_rows)
    violations: list[PartitionOracleViolation] = []
    for i, block_rows in enumerate(block_rows_per_block):
        for pair in _index_pair_set(block_rows):
            if pair in full_pairs:
                continue
            violations.append(
                PartitionOracleViolation(
                    template=spec.template, backend=backend,
                    invariant="lossy_pair_subset_violation",
                    block_index=i, node_id=f"{pair[0]}|{pair[1]}",
                    full_value=None, block_value=1,
                    extra={"s": pair[0], "t": pair[1]},
                )
            )
    return violations


def _is_null_partner(value: Any) -> bool:
    """Treat None / NaN / string sentinels as NULL.

    Kuzu's Python adapter materialises unmatched OPTIONAL MATCH columns as
    pandas/pyarrow NaN, which downstream stringifies to ``"nan"``. Treat any
    of None / float NaN / "nan"/"none"/"null" (case-insensitive) as NULL so
    the partner-subset invariant does not see spurious partners.
    """
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, str) and value.strip().lower() in {"nan", "none", "null", ""}:
        return True
    return False


def _index_partner_set(rows: list) -> dict[str, set]:
    """Map anchor -> set of non-null partners observed in ``rows``."""
    out: dict[str, set] = {}
    for r in rows or []:
        d = r if isinstance(r, dict) else getattr(r, "_asdict", lambda: {})()
        if "anchor" not in d:
            continue
        if _is_null_partner(d.get("anchor")):
            continue
        anchor = _node_id_of(d["anchor"])
        bucket = out.setdefault(anchor, set())
        partner = d.get("partner")
        if _is_null_partner(partner):
            continue
        bucket.add(_node_id_of(partner))
    return out


def _verify_lossy_partner_subset(
    *,
    spec: PartitionOracleSpec,
    backend: str,
    full_rows: list,
    block_rows_per_block: list,
) -> list:
    """For every anchor a, partners observed in any block must also appear
    among full partners. OPTIONAL MATCH on the block can only produce a
    NULL row when no intra-block edge exists; cut edges may turn that
    NULL into a real partner in the full graph (never the other way).
    NULL partners in a block are not asserted — they are sound regardless
    of full's value.
    """
    full_partners = _index_partner_set(full_rows)
    violations: list[PartitionOracleViolation] = []
    for i, block_rows in enumerate(block_rows_per_block):
        for anchor, block_set in _index_partner_set(block_rows).items():
            full_set = full_partners.get(anchor, set())
            missing = block_set - full_set
            for p in sorted(missing):
                violations.append(
                    PartitionOracleViolation(
                        template=spec.template, backend=backend,
                        invariant="lossy_partner_subset_violation",
                        block_index=i, node_id=anchor,
                        full_value=None, block_value=1,
                        extra={"anchor": anchor, "partner": p},
                    )
                )
    return violations


# Lossy specs are kept in their own table so the lossless `verify_partition`
# entry point is never accidentally dispatched to a lossy invariant (and
# vice versa).
LOSSY_PARTITION_ORACLE_SPECS: dict[str, PartitionOracleSpec] = {
    "path": PartitionOracleSpec(
        template="path",
        invariant="lossy_rowset_bag_union",
        cutting_mode="lossy",
        result_shape="rowset",
        combine="bag_union",
        compare="equal",
        cut_impact="filter_cut_crossing_paths",
        proof_note=(
            "Every path of G is either fully inside one block (and therefore"
            " appears in that block's row-set since the block subgraph"
            " preserves all intra-block edges and vertices), or it traverses"
            " at least one cut edge. Removing cut-crossing rows from the"
            " full result gives exactly the bag union of block results."
        ),
    ),
    "var_path": PartitionOracleSpec(
        template="var_path",
        invariant="lossy_rowset_bag_union",
        cutting_mode="lossy",
        result_shape="rowset",
        combine="bag_union",
        compare="equal",
        cut_impact="filter_cut_crossing_paths",
        proof_note=(
            "Bounded variable-length path: same argument as `path`, every"
            " witnessed path either lies wholly within a block or uses a"
            " cut edge. Length cap is identical between full and block"
            " execution, so no row is dropped for hop budget reasons."
        ),
    ),
    "triangle": PartitionOracleSpec(
        template="triangle",
        invariant="lossy_rowset_bag_union",
        cutting_mode="lossy",
        result_shape="rowset",
        combine="bag_union",
        compare="equal",
        cut_impact="filter_cut_crossing_triangles",
        proof_note=(
            "A triangle (a, b, c) lies in some block iff all three of its"
            " edges {a,b}, {b,c}, {a,c} are intra-block. If any of the"
            " three edges is a cut edge, the triangle uses a cut edge and"
            " is filtered out of the full result before comparison."
        ),
    ),
    "two_hop_pairs": PartitionOracleSpec(
        template="two_hop_pairs",
        invariant="lossy_rowset_bag_union",
        cutting_mode="lossy",
        result_shape="rowset",
        combine="bag_union",
        compare="equal",
        cut_impact="filter_cut_crossing_two_hops",
        proof_note=(
            "A 2-hop row (s, mid, t) belongs to a block iff both edges"
            " (s,mid) and (mid,t) are intra-block, which requires all three"
            " nodes to be in the same block. Rows using a cut edge for"
            " either hop are filtered before comparison."
        ),
    ),
    "apr_two_hop": PartitionOracleSpec(
        template="apr_two_hop",
        invariant="lossy_rowset_bag_union",
        cutting_mode="lossy",
        result_shape="rowset",
        combine="bag_union",
        compare="equal",
        cut_impact="filter_cut_crossing_two_hops",
        proof_note=(
            "Algebraic Path Rewriting variant of two_hop_pairs: returns the"
            " same multiset by APR equivalence, so the same bag-union"
            " invariant applies."
        ),
    ),
    "edge_count": PartitionOracleSpec(
        template="edge_count",
        invariant="lossy_scalar_sum_plus_cut",
        value_key="edge_count",
        cutting_mode="lossy",
        result_shape="scalar_count",
        combine="sum",
        compare="equal",
        cut_impact="add_cut_edge_count",
        proof_note=(
            "Every edge of G is either contained in exactly one block"
            " (counted once on the RHS via that block's edge_count) or"
            " crosses two blocks (counted once via |cut_edges|). The"
            " partition is node-disjoint and covers all nodes, so no edge"
            " is double-counted."
        ),
    ),
    "bowtie_count": PartitionOracleSpec(
        template="bowtie_count",
        invariant="lossy_rowset_bag_union",
        cutting_mode="lossy",
        result_shape="rowset",
        combine="bag_union",
        compare="equal",
        cut_impact="filter_cut_crossing_bowties",
        proof_note=(
            "A bowtie motif (two triangles sharing the centre vertex) lies"
            " inside a block iff all six of its edges are intra-block."
            " Motif rows using any cut edge are filtered before comparison."
        ),
    ),
    "gds_wcc": PartitionOracleSpec(
        template="gds_wcc",
        invariant="lossy_same_component_implication",
        value_key="component",
        cutting_mode="lossy",
        result_shape="component_map",
        combine="same_component_in_block_implies_same_component_in_full",
        compare="implication",
        cut_impact="none",
        proof_note=(
            "Connectivity is monotone under edge addition: any two nodes"
            " connected by a path inside their block remain connected in"
            " the full graph since the full graph contains every block"
            " edge plus the cut edges. Therefore same-component-in-block"
            " ⇒ same-component-in-full holds for arbitrary node-disjoint"
            " partitions, not only WCC-aligned ones. Reverse direction"
            " can fail when a cut edge fuses components, so we only"
            " check the implication."
        ),
    ),
    "gds_triangle_count": PartitionOracleSpec(
        template="gds_triangle_count",
        invariant="lossy_per_node_monotone_ge",
        value_key="triangleCount",
        cutting_mode="lossy",
        result_shape="per_node_value",
        combine="per_node_max_block_le_full",
        compare="ge",
        cut_impact="implicit_via_monotonicity",
        proof_note=(
            "For every node v, the triangles incident to v in a block"
            " G_i are a subset of the triangles incident to v in G"
            " (a triangle exists in G_i iff all three of its edges are"
            " intra-block, which is a stronger condition than existing"
            " in G). Therefore full_triangleCount(v) >= block_triangleCount(v)"
            " for every block that contains v. Violations are sound:"
            " they prove the backend produced more triangles in a"
            " subgraph than the full graph contains, which is impossible."
        ),
    ),
    "shortest_path_len": PartitionOracleSpec(
        template="shortest_path_len",
        invariant="lossy_per_pair_monotone_le",
        value_key="length",
        cutting_mode="lossy",
        result_shape="per_pair_value",
        combine="per_pair_min_full_le_block",
        compare="le",
        cut_impact="implicit_via_monotonicity",
        proof_note=(
            "For every node pair (s, t) and every block G_i containing"
            " both s and t, the block-restricted shortest-path length"
            " is an upper bound on the full-graph shortest-path length:"
            " every path of G_i is also a path of G (block edges are a"
            " subset of full edges), while the full graph may take"
            " shortcuts through cut edges. Therefore"
            " full_dist(s,t) <= block_dist(s,t) for every pair witnessed"
            " by a block. Violations prove the backend returned a longer"
            " shortest path on the full graph than what a subgraph"
            " admits, which is impossible."
        ),
    ),
    "reachable_pairs": PartitionOracleSpec(
        template="reachable_pairs",
        invariant="lossy_pair_subset",
        value_key=None,
        cutting_mode="lossy",
        result_shape="pair_set",
        combine="bag_union_dedupe",
        compare="subset",
        cut_impact="implicit_via_monotonicity",
        proof_note=(
            "For every node pair (s, t) and every block G_i containing"
            " both s and t, if s and t are reachable within G_i (up to"
            " the hop bound) then they are reachable within G with the"
            " same witness path, because every edge of G_i is also an"
            " edge of G. Therefore reachable_pairs(G_i) is a subset of"
            " reachable_pairs(G). Cut edges may only ADD reachability"
            " in G (never remove). Violations prove the backend returned"
            " a reachable pair in a subgraph that is not reachable in"
            " the full graph, which is impossible."
        ),
    ),
    "node_degree": PartitionOracleSpec(
        template="node_degree",
        invariant="lossy_per_node_monotone_ge",
        value_key="degree",
        cutting_mode="lossy",
        result_shape="per_node_value",
        combine="per_node_max_block_le_full",
        compare="ge",
        cut_impact="implicit_via_monotonicity",
        proof_note=(
            "Undirected degree is a monotone aggregate: degree(v) ="
            " |{e in E : v is incident to e}|. Restricting to a block"
            " G_i removes every cut edge incident to v, so"
            " block_degree(v) <= full_degree(v) for every block G_i"
            " containing v. Equality holds when v has no incident cut"
            " edge. Violations prove the backend reported a higher"
            " degree in a subgraph than in the full graph, which is"
            " impossible."
        ),
    ),
    "optional_partner": PartitionOracleSpec(
        template="optional_partner",
        invariant="lossy_partner_subset",
        value_key=None,
        cutting_mode="lossy",
        result_shape="anchor_partner_set",
        combine="per_anchor_block_subset_of_full",
        compare="subset",
        cut_impact="implicit_via_monotonicity",
        proof_note=(
            "OPTIONAL MATCH (a)-[]->(b) emits a real partner when at"
            " least one outgoing edge from a exists in the queried"
            " graph, else NULL. Restricting to a block removes all cut"
            " edges incident to a, so the set of non-null partners"
            " observed in any block is a subset of the partners"
            " observed in the full graph. NULL block rows are not"
            " asserted because cut edges may turn that NULL into a"
            " real partner in full. A violation proves the backend"
            " returned a partner inside a subgraph that does not exist"
            " in the full graph, which is impossible."
        ),
    ),
    "path_multiplicity": PartitionOracleSpec(
        template="path_multiplicity",
        invariant="lossy_per_pair_monotone_ge",
        value_key="path_count",
        cutting_mode="lossy",
        result_shape="per_pair_value",
        combine="per_pair_block_le_full",
        compare="ge",
        cut_impact="implicit_via_monotonicity",
        proof_note=(
            "For every node pair (s, t) and every block G_i containing"
            " both s and t, every simple path between s and t lying"
            " entirely inside G_i is also a simple path in G (block"
            " edges are a subset of full edges). Therefore the number"
            " of (s, t) paths up to the hop bound observed inside any"
            " block is a lower bound on the count observed on the full"
            " graph: cut edges may only ADD further (s, t) paths in G."
            " Violations prove the backend returned a strictly greater"
            " (s, t) path count on a subgraph than on the full graph,"
            " which is impossible."
        ),
    ),
}


def lookup_lossy_partition_oracle_spec(template: str) -> PartitionOracleSpec | None:
    return LOSSY_PARTITION_ORACLE_SPECS.get(template)


def verify_partition_lossy(
    *,
    template: str,
    backend: str,
    full_rows: list[Any],
    block_rows_per_block: list[list[Any]],
    cut_edges: Any,
    spec: PartitionOracleSpec | None = None,
) -> "PartitionOracleResult":
    """Lossy partition oracle entry point.

    Caller supplies the bag of cut edges. ``spec`` may be passed
    explicitly (e.g. by a discovery harness) — otherwise the template is
    looked up in :data:`LOSSY_PARTITION_ORACLE_SPECS`.
    """
    if spec is None:
        spec = lookup_lossy_partition_oracle_spec(template)
    if spec is None:
        return PartitionOracleResult(
            template=template, backend=backend,
            skipped=True, skip_reason="template_not_registered_lossy",
            num_wccs=len(block_rows_per_block),
        )
    if spec.cutting_mode != "lossy":
        return PartitionOracleResult(
            template=template, backend=backend,
            skipped=True, skip_reason="spec_not_lossy",
            num_wccs=len(block_rows_per_block), spec=spec,
        )
    if not spec.proof_note.strip():
        # Refuse to fire bug reports off an unsound spec.
        return PartitionOracleResult(
            template=template, backend=backend,
            skipped=True, skip_reason="spec_missing_proof_note",
            num_wccs=len(block_rows_per_block), spec=spec,
        )
    if len(block_rows_per_block) < 2:
        return PartitionOracleResult(
            template=template, backend=backend,
            skipped=True, skip_reason="single_block",
            num_wccs=len(block_rows_per_block), spec=spec,
        )
    cut_set = _normalize_cut_edges(cut_edges)
    cut_edge_count = _count_cut_edge_multiplicity(cut_edges)

    if spec.invariant == "lossy_rowset_bag_union":
        violations = _verify_lossy_rowset_bag_union(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
            cut_set=cut_set,
        )
    elif spec.invariant == "lossy_scalar_sum_plus_cut":
        violations = _verify_lossy_scalar_sum_plus_cut(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
            cut_set=cut_set,
            cut_edge_count=cut_edge_count,
        )
    elif spec.invariant == "lossy_same_component_implication":
        violations = _verify_lossy_same_component_implication(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
        )
    elif spec.invariant == "lossy_per_node_monotone_ge":
        violations = _verify_lossy_per_node_monotone_ge(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
        )
    elif spec.invariant == "lossy_per_pair_monotone_le":
        violations = _verify_lossy_per_pair_monotone_le(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
        )
    elif spec.invariant == "lossy_pair_subset":
        violations = _verify_lossy_pair_subset(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
        )
    elif spec.invariant == "lossy_partner_subset":
        violations = _verify_lossy_partner_subset(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
        )
    elif spec.invariant == "lossy_per_pair_monotone_ge":
        violations = _verify_lossy_per_pair_monotone_ge(
            spec=spec, backend=backend,
            full_rows=full_rows,
            block_rows_per_block=block_rows_per_block,
        )
    else:
        return PartitionOracleResult(
            template=template, backend=backend,
            skipped=True, skip_reason=f"unknown_lossy_invariant:{spec.invariant}",
            num_wccs=len(block_rows_per_block), spec=spec,
        )

    return PartitionOracleResult(
        template=template, backend=backend,
        skipped=False, skip_reason=None,
        num_wccs=len(block_rows_per_block),
        violations=violations, spec=spec,
    )


# ---------------------------------------------------------------------------
# Public entry
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PartitionOracleResult:
    """Outcome of a partition-oracle invocation.

    ``skipped`` is True iff the graph has fewer than 2 WCCs, in which case
    no invariant is meaningful.
    """

    template: str
    backend: str
    skipped: bool
    skip_reason: str | None
    num_wccs: int
    violations: list[PartitionOracleViolation] = field(default_factory=list)
    spec: PartitionOracleSpec | None = None

    @property
    def has_violations(self) -> bool:
        return bool(self.violations)


def verify_partition(
    *,
    template: str,
    backend: str,
    full_rows: list[Any],
    block_rows_per_wcc: list[list[Any]],
    wccs: list[set[str]],
    eps: float = 1e-4,
) -> PartitionOracleResult:
    """Dispatch to the per-template invariant checker."""
    spec = lookup_partition_oracle_spec(template)
    if spec is None:
        return PartitionOracleResult(
            template=template,
            backend=backend,
            skipped=True,
            skip_reason="template_not_registered",
            num_wccs=len(wccs),
        )
    if len(wccs) < 2:
        return PartitionOracleResult(
            template=template,
            backend=backend,
            skipped=True,
            skip_reason="single_wcc",
            num_wccs=len(wccs),
            spec=spec,
        )
    invariant = spec.invariant
    if invariant == "per_node_eps":
        violations = _verify_per_node_eps(
            template=template,
            backend=backend,
            full_rows=full_rows,
            block_rows_per_wcc=block_rows_per_wcc,
            wccs=wccs,
            eps=eps,
            value_key=spec.value_key,
        )
    elif invariant == "per_node_eps_int":
        violations = _verify_per_node_eps(
            template=template,
            backend=backend,
            full_rows=full_rows,
            block_rows_per_wcc=block_rows_per_wcc,
            wccs=wccs,
            eps=eps,
            integer=True,
            value_key=spec.value_key,
        )
    elif invariant == "same_component_implication":
        violations = _verify_same_component_implication(
            template=template,
            backend=backend,
            full_rows=full_rows,
            block_rows_per_wcc=block_rows_per_wcc,
            wccs=wccs,
        )
    else:
        violations = []
    return PartitionOracleResult(
        template=template,
        backend=backend,
        skipped=False,
        skip_reason=None,
        num_wccs=len(wccs),
        violations=violations,
        spec=spec,
    )
