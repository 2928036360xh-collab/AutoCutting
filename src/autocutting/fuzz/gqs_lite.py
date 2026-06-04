from __future__ import annotations

import random
from collections import Counter
from collections.abc import Mapping
from typing import Any

from autocutting.graph_model import PropertyGraph
from autocutting.query_builder import CypherQuery, CypherQueryBuilder, SubgraphRange


GQS_LITE_QUERIES: frozenset[str] = frozenset(
    {
        "gqs_lite_two_hop",
        "gqs_lite_unwind_neighbors",
    }
)


def enrich_case_extra(
    graph: PropertyGraph,
    query_type: str,
    rng: random.Random,
    extra: dict[str, int | float | str],
) -> None:
    """Choose graph-backed parameters for a GQS-lite template.

    The selected values are stored in ``extra`` so replay and shrinking use
    the same ground-truth target instead of sampling a fresh one.
    """
    if query_type == "gqs_lite_two_hop":
        triples = _two_hop_triples(graph)
        if triples:
            source, mid, target = rng.choice(triples)
        else:
            source, mid, target = _fallback_triple(graph)
        extra.update(
            {
                "gqs_source_id": source,
                "gqs_mid_id": mid,
                "gqs_target_id": target,
            }
        )
    elif query_type == "gqs_lite_unwind_neighbors":
        sources = sorted({edge.source for edge in graph.edges})
        source = rng.choice(sources) if sources else _first_node_id(graph)
        extra["gqs_source_id"] = source


def build_gqs_lite_query(
    builder: CypherQueryBuilder,
    query_type: str,
    subgraph_range: SubgraphRange,
    hint: str | None,
    extra: Mapping[str, Any] | None,
) -> CypherQuery:
    values = dict(extra or {})
    if query_type == "gqs_lite_two_hop":
        return builder.build_gqs_lite_two_hop_query(
            subgraph_range,
            optimizer_hint=hint,
            source_id=str(values.get("gqs_source_id", "")),
            mid_id=str(values.get("gqs_mid_id", "")),
            target_id=str(values.get("gqs_target_id", "")),
        )
    if query_type == "gqs_lite_unwind_neighbors":
        return builder.build_gqs_lite_unwind_neighbors_query(
            subgraph_range,
            optimizer_hint=hint,
            source_id=str(values.get("gqs_source_id", "")),
        )
    raise ValueError(f"Unknown GQS-lite query type: {query_type!r}")


def expected_rows(
    graph: PropertyGraph,
    query_type: str,
    extra: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    values = dict(extra or {})
    if query_type == "gqs_lite_two_hop":
        source = str(values.get("gqs_source_id", ""))
        mid = str(values.get("gqs_mid_id", ""))
        target = str(values.get("gqs_target_id", ""))
        left = sum(1 for edge in graph.edges if edge.source == source and edge.target == mid)
        right = sum(1 for edge in graph.edges if edge.source == mid and edge.target == target)
        return [
            {"s": source, "mid": mid, "t": target}
            for _ in range(left * right)
        ]
    if query_type == "gqs_lite_unwind_neighbors":
        source = str(values.get("gqs_source_id", ""))
        return [
            {"s": edge.source, "t": edge.target}
            for edge in sorted(
                (edge for edge in graph.edges if edge.source == source),
                key=lambda item: (item.source, item.target, item.edge_type),
            )
        ]
    raise ValueError(f"Unknown GQS-lite query type: {query_type!r}")


def diff_expected(
    expected: list[Any],
    actual: list[Any],
    query_type: str,
) -> tuple[list[tuple], list[tuple]]:
    from autocutting.triage.canonicalizer import canonicalize_row

    expected_counter = Counter(canonicalize_row(row, query_type) for row in expected)
    actual_counter = Counter(canonicalize_row(row, query_type) for row in actual)
    missing = list((expected_counter - actual_counter).elements())
    unexpected = list((actual_counter - expected_counter).elements())
    return missing, unexpected


def _two_hop_triples(graph: PropertyGraph) -> list[tuple[str, str, str]]:
    outgoing: dict[str, list[str]] = {}
    for edge in graph.edges:
        outgoing.setdefault(edge.source, []).append(edge.target)
    triples: list[tuple[str, str, str]] = []
    for source, mids in outgoing.items():
        for mid in mids:
            for target in outgoing.get(mid, []):
                triples.append((source, mid, target))
    return triples


def _fallback_triple(graph: PropertyGraph) -> tuple[str, str, str]:
    if graph.edges:
        edge = graph.edges[0]
        return edge.source, edge.target, edge.target
    node = _first_node_id(graph)
    return node, node, node


def _first_node_id(graph: PropertyGraph) -> str:
    return next(iter(graph.nodes), "")
