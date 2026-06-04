"""APR (Algebraic Plan Rewriting) oracle.

Inspired by GraphGenie (ICSE'23, Su et al.) — given two openCypher queries
that are provably equivalent under the openCypher semantics, their canonical
result sets MUST agree on every input graph for every backend. Any disagreement
on a single backend is a guaranteed planner / join-order / cardinality
estimator bug because the bug surface is "same SUT, equivalent queries,
different answers".

The equivalence pairs registered in :data:`APR_PAIRS` are limited to forms
where openCypher semantics guarantee identical multisets:

    two_hop_pairs   (path form: ``(a)-[]->(m)-[]->(c)``)
                    and
    apr_two_hop     (comma form: ``(a)-[]->(m), (m)-[]->(c)``)
        — Cartesian-pattern rewrite. Both impose the same join condition.

    union_in_out    (UNION of forward + reverse 1-hop pairs)
                    and
    pipeline_skip_limit  (... when SKIP=0, LIMIT >= |edges|)
        — NOT registered: pipeline includes ORDER BY which is sound only
          under a specific row count. Left out to keep the registry sound.

For each registered pair ``(Q_a, Q_b)`` we run BOTH queries on the SAME
backend, canonicalize their rows under the SAME ``query_type=Q_a`` (so the
canonicalizer collapses both forms to the ``("pair", s, t)`` shape), and
compare via Counter equality. A non-empty diff is raised as
:class:`APRViolation`.

This oracle is per-backend: a violation flags a single backend's planner.
Cross-backend disagreements remain the responsibility of
:class:`autocutting.differential.DifferentialRunner`.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable


# Registry of equivalence pairs. Each entry is a tuple
# ``(query_type_a, query_type_b, canonical_query_type)`` — both result sets
# are canonicalized under ``canonical_query_type`` so they normalize to the
# same key shape.
APR_PAIRS: tuple[tuple[str, str, str], ...] = (
    # GraphGenie APR rewrite: chained pattern vs comma-separated patterns.
    ("two_hop_pairs", "apr_two_hop", "two_hop_pairs"),
)


@dataclass(slots=True)
class APRViolation(Exception):
    backend: str
    query_a: str
    query_b: str
    only_in_a: list[Any] = field(default_factory=list)
    only_in_b: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        Exception.__init__(
            self,
            f"APR violation on backend={self.backend!r}: {self.query_a} != {self.query_b}; "
            f"only_in_a={self.only_in_a!r} only_in_b={self.only_in_b!r}",
        )


class APROracle:
    """Diff two equivalent-rewrite query result sets on a single backend."""

    def verify_pair(
        self,
        rows_a: Iterable[Any],
        rows_b: Iterable[Any],
        *,
        backend: str,
        query_a: str,
        query_b: str,
        canonical_query_type: str | None = None,
    ) -> None:
        from autocutting.triage.canonicalizer import canonicalize_row

        canonical = canonical_query_type or query_a
        counter_a: Counter[tuple] = Counter()
        counter_b: Counter[tuple] = Counter()
        for row in rows_a:
            counter_a[canonicalize_row(row, canonical)] += 1
        for row in rows_b:
            counter_b[canonicalize_row(row, canonical)] += 1
        if counter_a == counter_b:
            return
        only_in_a = list((counter_a - counter_b).elements())
        only_in_b = list((counter_b - counter_a).elements())
        raise APRViolation(
            backend=backend,
            query_a=query_a,
            query_b=query_b,
            only_in_a=only_in_a,
            only_in_b=only_in_b,
        )


def lookup_apr_partner(query: str) -> tuple[str, str] | None:
    """Return ``(partner_query_type, canonical_query_type)`` if registered."""
    for q_a, q_b, canonical in APR_PAIRS:
        if query == q_a:
            return (q_b, canonical)
        if query == q_b:
            return (q_a, canonical)
    return None
