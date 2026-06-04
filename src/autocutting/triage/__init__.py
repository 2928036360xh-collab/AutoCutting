"""Bug-triage subsystem.

Provides:

* :func:`canonicalize_row` — reduce a backend row to a logical key invariant
  to serialization differences (Neo4j path objects vs NetworkX baseline
  tuples), which lets us tell adapter artifacts apart from real bugs.
* :class:`Replayer` — re-execute a stored case N times against a backend and
  classify the outcome (``confirmed`` / ``flaky`` / ``gone`` / ``adapter``).
* :class:`Shrinker` — DDmin-style graph minimisation that returns the smallest
  node-induced subgraph that still triggers the same bug kind.
* :func:`triage_bug` — orchestrate canonicalize → replay → shrink and emit a
  structured triage report.
"""

from .canonicalizer import canonicalize_row, canonical_diff
from .replay import (
    BugClassification,
    ReplayOutcome,
    Replayer,
    triage_bug,
    TriageReport,
)
from .shrinker import Shrinker, ShrinkResult

__all__ = [
    "BugClassification",
    "ReplayOutcome",
    "Replayer",
    "Shrinker",
    "ShrinkResult",
    "TriageReport",
    "canonical_diff",
    "canonicalize_row",
    "triage_bug",
]
