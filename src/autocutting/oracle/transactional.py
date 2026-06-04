"""Phase 3-b transactional oracle.

Three invariants over a single user-controlled transaction. Each is
expressed as a pure function over a backend-neutral :class:`TxRunner`
protocol so the oracle stays testable without a live database.

Backend support: Neo4j and Memgraph only. Kuzu's transactional semantics
are limited (auto-commit per statement in many adapters) and FalkorDB is
single-statement, so they are explicitly excluded from this oracle.

Invariants:
  I1  Read-After-Write   A write executed in transaction T must be
                          visible to a subsequent read inside the SAME
                          open transaction T (before commit/rollback).
  I2  Repeatable-Read    Running the same SELECT twice inside the same
                          open transaction T must return identical row
                          bags (write-skew immunity within T).
  I3  Conflict-Abort     After T executes a write and then explicitly
                          ROLLBACKs, no row from the aborted write is
                          visible to a fresh transaction T'.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from .plan_equivalence import canonical_bag

__all__ = [
    "TransactionalViolation",
    "TransactionalResult",
    "TxRunner",
    "verify_read_after_write",
    "verify_repeatable_read",
    "verify_conflict_abort",
]


@runtime_checkable
class TxRunner(Protocol):
    """Minimal session-with-explicit-tx protocol.

    Implementations wrap a Neo4j-driver-style session and expose:
      * ``begin()`` — open a new explicit transaction
      * ``run(cypher, params=None)`` — execute inside the open tx
      * ``commit()`` / ``rollback()`` — close the open tx
      * ``run_autocommit(cypher, params=None)`` — execute in a fresh
        implicit transaction (used by Read-After-Write and Conflict-Abort
        to observe state from a SEPARATE session).
    """

    def begin(self) -> None: ...
    def run(self, cypher: str, params: dict[str, Any] | None = None) -> list[Any]: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def run_autocommit(
        self, cypher: str, params: dict[str, Any] | None = None
    ) -> list[Any]: ...


@dataclass(frozen=True, slots=True)
class TransactionalViolation:
    invariant: str
    backend: str
    detail: str
    expected_bag_len: int = 0
    actual_bag_len: int = 0


@dataclass(slots=True)
class TransactionalResult:
    violations: list[TransactionalViolation] = field(default_factory=list)

    @property
    def has_violations(self) -> bool:
        return bool(self.violations)


# --- I1 Read-After-Write --------------------------------------------------

def verify_read_after_write(
    *,
    backend: str,
    runner: TxRunner,
    write_cypher: str,
    read_cypher: str,
    expected_min_rows: int = 1,
) -> TransactionalResult:
    """Open a tx, perform ``write_cypher``, then read with ``read_cypher``
    INSIDE the same tx; the read must observe the write.

    The transaction is ALWAYS rolled back at the end so the oracle has no
    side effect on the database state. ``expected_min_rows`` is the lower
    bound on rows the read should return (typically the number of nodes /
    edges the write created).
    """
    result = TransactionalResult()
    runner.begin()
    try:
        runner.run(write_cypher)
        rows = runner.run(read_cypher)
        observed = sum(canonical_bag(rows).values())
        if observed < expected_min_rows:
            result.violations.append(
                TransactionalViolation(
                    invariant="read_after_write",
                    backend=backend,
                    detail=(
                        f"in-tx read returned {observed} rows; "
                        f"expected >= {expected_min_rows} after in-tx write"
                    ),
                    expected_bag_len=expected_min_rows,
                    actual_bag_len=observed,
                )
            )
    finally:
        try:
            runner.rollback()
        except Exception:
            pass
    return result


# --- I2 Repeatable-Read ---------------------------------------------------

def verify_repeatable_read(
    *,
    backend: str,
    runner: TxRunner,
    read_cypher: str,
) -> TransactionalResult:
    """Run ``read_cypher`` twice inside the same open tx; bag must match."""
    result = TransactionalResult()
    runner.begin()
    try:
        bag_a = canonical_bag(runner.run(read_cypher))
        bag_b = canonical_bag(runner.run(read_cypher))
        if bag_a != bag_b:
            diff_a = sorted((bag_a - bag_b).elements())[:25]
            diff_b = sorted((bag_b - bag_a).elements())[:25]
            result.violations.append(
                TransactionalViolation(
                    invariant="repeatable_read",
                    backend=backend,
                    detail=(
                        f"in-tx repeat read disagreed: only_in_first="
                        f"{diff_a!r} only_in_second={diff_b!r}"
                    ),
                    expected_bag_len=sum(bag_a.values()),
                    actual_bag_len=sum(bag_b.values()),
                )
            )
    finally:
        try:
            runner.rollback()
        except Exception:
            pass
    return result


# --- I3 Conflict-Abort ----------------------------------------------------

def verify_conflict_abort(
    *,
    backend: str,
    runner: TxRunner,
    write_cypher: str,
    read_cypher: str,
    baseline_bag: Counter | None = None,
) -> TransactionalResult:
    """Open tx, write, ROLLBACK, then re-read with a fresh autocommit
    query; observed bag must equal pre-write baseline.

    If ``baseline_bag`` is None it is captured via ``run_autocommit`` BEFORE
    the aborted write.
    """
    result = TransactionalResult()
    if baseline_bag is None:
        baseline_bag = canonical_bag(runner.run_autocommit(read_cypher))
    runner.begin()
    aborted = False
    try:
        runner.run(write_cypher)
    finally:
        try:
            runner.rollback()
            aborted = True
        except Exception:
            pass
    if not aborted:
        result.violations.append(
            TransactionalViolation(
                invariant="conflict_abort",
                backend=backend,
                detail="rollback() raised; cannot verify no-tail invariant",
            )
        )
        return result
    after_bag = canonical_bag(runner.run_autocommit(read_cypher))
    if after_bag != baseline_bag:
        only_after = sorted((after_bag - baseline_bag).elements())[:25]
        only_baseline = sorted((baseline_bag - after_bag).elements())[:25]
        result.violations.append(
            TransactionalViolation(
                invariant="conflict_abort",
                backend=backend,
                detail=(
                    f"post-rollback bag differs from baseline: "
                    f"only_after={only_after!r} only_baseline={only_baseline!r}"
                ),
                expected_bag_len=sum(baseline_bag.values()),
                actual_bag_len=sum(after_bag.values()),
            )
        )
    return result
