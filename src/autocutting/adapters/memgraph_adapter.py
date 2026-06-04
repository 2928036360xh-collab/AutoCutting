"""Memgraph adapter.

Memgraph speaks Bolt and a Cypher-compatible dialect, but does NOT understand
Neo4j-specific optimizer-hint prefixes such as ``CYPHER runtime=slotted``.
This adapter is a thin :class:`Neo4jAdapter` subclass that strips those
prefixes and translates Neo4j GDS calls to MAGE equivalents before
forwarding the query.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from autocutting.adapters.neo4j_adapter import Neo4jAdapter


_OPENING_KEYWORDS = ("MATCH", "CREATE", "MERGE", "RETURN", "WITH", "CALL", "UNWIND", "DELETE", "DETACH")

# Translation table: replace canonical Neo4j-GDS query bodies (as emitted by
# `CypherQueryBuilder.build_gds_*_query`) with their MAGE equivalent. The
# match is on the entire body string after CYPHER hint stripping so we are
# robust to whitespace differences within the multi-line query but pinned to
# the exact body our builder emits. Every translated query exposes the same
# `(node_id, component | score)` schema as the Neo4j form, so downstream
# canonicalisation is identical for both backends.

# The Neo4j-side query is now a multi-CALL chain (drop + project + stream)
# because GDS 2.x removed anonymous projections. We anchor on the unique
# substrings ``gds.wcc.stream`` / ``gds.pageRank.stream`` and rewrite the
# WHOLE statement (matched from start to end of the RETURN clause) into the
# MAGE form, which still works on the live graph without any projection.
_GDS_WCC_NEO4J = re.compile(
    r"CALL\s*\{[^}]*gds\.graph\.drop[^}]*\}.*?gds\.wcc\.stream.*?"
    r"RETURN\s+n\.node_id\s+AS\s+node_id,\s*componentId\s+AS\s+component",
    re.DOTALL | re.IGNORECASE,
)
_GDS_WCC_MAGE = (
    "CALL weakly_connected_components.get() "
    "YIELD node, component_id "
    "RETURN node.node_id AS node_id, component_id AS component"
)

_GDS_PAGERANK_NEO4J = re.compile(
    r"CALL\s*\{[^}]*gds\.graph\.drop[^}]*\}.*?gds\.pageRank\.stream.*?"
    r"RETURN\s+n\.node_id\s+AS\s+node_id,\s*score",
    re.DOTALL | re.IGNORECASE,
)
_GDS_PAGERANK_MAGE = (
    "CALL pagerank.get() "
    "YIELD node, rank "
    "RETURN node.node_id AS node_id, rank AS score"
)

# MAGE provides triangle.count() returning per-node integer counts. The
# parameter shapes differ from GDS (no in-memory graph), so we replace the
# entire chain with a single MAGE call. MAGE does NOT have native scc /
# kcore / harmonic_closeness; those templates are restricted to {neo4j}
# in `_QUERY_BACKEND_COMPAT` so no translator entry is needed.
_GDS_TRIANGLE_NEO4J = re.compile(
    r"CALL\s*\{[^}]*gds\.graph\.drop[^}]*\}.*?gds\.triangleCount\.stream.*?"
    r"RETURN\s+n\.node_id\s+AS\s+node_id,\s*triangleCount",
    re.DOTALL | re.IGNORECASE,
)
_GDS_TRIANGLE_MAGE = (
    "CALL triangle_count.get() "
    "YIELD node, triangle_count "
    "RETURN node.node_id AS node_id, triangle_count AS triangleCount"
)


def _strip_cypher_hint(query: str) -> str:
    stripped = query.lstrip()
    if not stripped.upper().startswith("CYPHER "):
        return query
    newline = stripped.find("\n")
    if newline != -1:
        return stripped[newline + 1 :]
    rest = stripped[len("CYPHER ") :]
    upper_rest = rest.upper()
    for kw in _OPENING_KEYWORDS:
        idx = upper_rest.find(kw)
        if idx != -1:
            return rest[idx:]
    return rest


def _translate_gds(query: str) -> str:
    if "gds." not in query:
        return query
    q = _GDS_WCC_NEO4J.sub(_GDS_WCC_MAGE, query)
    q = _GDS_PAGERANK_NEO4J.sub(_GDS_PAGERANK_MAGE, q)
    q = _GDS_TRIANGLE_NEO4J.sub(_GDS_TRIANGLE_MAGE, q)
    return q


class MemgraphAdapter(Neo4jAdapter):
    @property
    def backend_name(self) -> str:
        return "memgraph"

    def run_query(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> Any:
        return super().run_query(_translate_gds(_strip_cypher_hint(query)), parameters)

    def run_explain(
        self,
        query: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return super().run_explain(_translate_gds(_strip_cypher_hint(query)), parameters)
