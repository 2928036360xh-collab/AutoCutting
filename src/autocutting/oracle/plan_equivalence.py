"""Plan-equivalence oracle (Phase 3-a).

Given a base Cypher query and a set of semantically-equivalent variants
(see :mod:`autocutting.oracle.variant_generator`), assert that all variants
produce IDENTICAL bag results on the SAME backend / SAME loaded graph.

Any bag mismatch is a plan / rewrite-rule bug: either the rewrite is
unsound (harness bug) or the backend's optimiser produces a different
result for two equivalent plans (SUT bug).
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .variant_generator import Variant, generate_variants

__all__ = [
    "PlanEquivalenceViolation",
    "PlanEquivalenceResult",
    "canonical_row",
    "canonical_bag",
    "verify_plan_equivalence",
    "generate_variants",
    "Variant",
]


def _canonical_scalar(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, float):
        if math.isnan(v):
            return None
        return round(v, 12)
    if isinstance(v, (list, tuple)):
        return tuple(_canonical_scalar(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted((str(k), _canonical_scalar(val)) for k, val in v.items()))
    return v


def canonical_row(row: Any) -> tuple:
    """Project a row (dict or sequence) into a hashable tuple.

    Dict rows are canonicalised by sorted key order so two backends that
    project the same logical columns in different physical orders still
    compare equal.
    """
    if isinstance(row, dict):
        items = sorted((str(k), _canonical_scalar(v)) for k, v in row.items())
        return tuple(items)
    if hasattr(row, "_asdict"):
        return canonical_row(row._asdict())  # type: ignore[attr-defined]
    if isinstance(row, (list, tuple)):
        return tuple(_canonical_scalar(x) for x in row)
    return (_canonical_scalar(row),)


def canonical_bag(rows: Iterable[Any]) -> Counter:
    return Counter(canonical_row(r) for r in rows or [])


@dataclass(frozen=True, slots=True)
class PlanEquivalenceViolation:
    rule: str
    backend: str
    base_query: str
    variant_query: str
    base_bag_len: int
    variant_bag_len: int
    diff_only_in_base: list[tuple] = field(default_factory=list)
    diff_only_in_variant: list[tuple] = field(default_factory=list)


@dataclass(slots=True)
class PlanEquivalenceResult:
    violations: list[PlanEquivalenceViolation] = field(default_factory=list)

    @property
    def has_violations(self) -> bool:
        return bool(self.violations)


def verify_plan_equivalence(
    *,
    backend: str,
    base_query: str,
    execute: Callable[[str], list[Any]],
    variants: Iterable[Variant] | None = None,
) -> PlanEquivalenceResult:
    """Execute base + variants via ``execute(cypher) -> rows`` and compare.

    ``execute`` must run the Cypher against the SAME backend / SAME loaded
    graph for every call; bag equality is asserted across all returned
    row-sets.
    """
    if variants is None:
        variants = generate_variants(base_query)
    variants = list(variants)
    result = PlanEquivalenceResult()
    if not variants:
        return result
    base_rows = execute(base_query)
    base_bag = canonical_bag(base_rows)
    for v in variants:
        var_rows = execute(v.query)
        var_bag = canonical_bag(var_rows)
        if base_bag == var_bag:
            continue
        only_base = sorted((base_bag - var_bag).elements())[:25]
        only_var = sorted((var_bag - base_bag).elements())[:25]
        result.violations.append(
            PlanEquivalenceViolation(
                rule=v.rule,
                backend=backend,
                base_query=base_query,
                variant_query=v.query,
                base_bag_len=sum(base_bag.values()),
                variant_bag_len=sum(var_bag.values()),
                diff_only_in_base=only_base,
                diff_only_in_variant=only_var,
            )
        )
    return result
