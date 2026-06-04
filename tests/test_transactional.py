"""Unit tests for Phase 3-b transactional oracle.

Uses a fake :class:`TxRunner` backed by an in-memory store with explicit
buffered tx semantics so each invariant can be exercised independently.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from autocutting.oracle import canonical_bag
from autocutting.oracle.transactional import (
    TransactionalResult,
    TransactionalViolation,
    TxRunner,
    verify_conflict_abort,
    verify_read_after_write,
    verify_repeatable_read,
)


class _FakeRunner:
    """Minimal in-memory key-set with tx semantics for testing.

    Cypher is treated as opaque tokens; this runner is NOT a Cypher engine.
    Convention used by the tests:
      * ``WRITE <id>``      — insert id into tx buffer
      * ``READ``            — return [{node_id: id} for id in visible set]
      * ``READ_BAD_RAW``    — when ``broken_read_after_write=True``, returns
                              the committed set even inside a tx.
      * ``WRITE_LEAK <id>`` — when ``broken_conflict_abort=True``, persist
                              writes even on rollback (simulates SUT bug).
    """

    def __init__(
        self,
        committed: set[str] | None = None,
        *,
        broken_read_after_write: bool = False,
        broken_repeatable_read: bool = False,
        broken_conflict_abort: bool = False,
    ) -> None:
        self.committed: set[str] = set(committed or set())
        self.tx_buffer: set[str] | None = None
        self.broken_raw = broken_read_after_write
        self.broken_rr = broken_repeatable_read
        self.broken_ca = broken_conflict_abort
        self._second_read_seen = False

    def begin(self) -> None:
        if self.tx_buffer is not None:
            raise RuntimeError("tx already open")
        self.tx_buffer = set()
        self._second_read_seen = False

    def _visible(self) -> set[str]:
        if self.tx_buffer is None:
            return set(self.committed)
        return self.committed | self.tx_buffer

    def run(self, cypher: str, params: dict[str, Any] | None = None) -> list[Any]:
        if cypher.startswith("WRITE "):
            ident = cypher.split(" ", 1)[1]
            assert self.tx_buffer is not None, "WRITE outside tx"
            self.tx_buffer.add(ident)
            return []
        if cypher == "READ":
            if self.broken_raw and self.tx_buffer is not None:
                source = self.committed
            elif self.broken_rr:
                # Second in-tx read returns a different bag.
                if self._second_read_seen:
                    return [{"node_id": x} for x in sorted(self._visible() | {"phantom"})]
                self._second_read_seen = True
                source = self._visible()
            else:
                source = self._visible()
            return [{"node_id": x} for x in sorted(source)]
        raise ValueError(f"unsupported cypher: {cypher!r}")

    def commit(self) -> None:
        if self.tx_buffer is None:
            return
        self.committed |= self.tx_buffer
        self.tx_buffer = None

    def rollback(self) -> None:
        if self.tx_buffer is None:
            return
        if self.broken_ca:
            # Simulate SUT bug: rolled-back writes still leak to committed.
            self.committed |= self.tx_buffer
        self.tx_buffer = None

    def run_autocommit(
        self, cypher: str, params: dict[str, Any] | None = None
    ) -> list[Any]:
        if cypher == "READ":
            return [{"node_id": x} for x in sorted(self.committed)]
        raise ValueError(f"unsupported cypher: {cypher!r}")


# --- TxRunner protocol structural-typing check ----------------------------

def test_fake_runner_satisfies_protocol():
    assert isinstance(_FakeRunner(), TxRunner)


# --- I1 Read-After-Write --------------------------------------------------

def test_read_after_write_happy_path():
    r = _FakeRunner(committed={"a"})
    res = verify_read_after_write(
        backend="fake", runner=r,
        write_cypher="WRITE b", read_cypher="READ",
        expected_min_rows=2,
    )
    assert isinstance(res, TransactionalResult)
    assert not res.has_violations
    # Side-effect-free: rollback after every check.
    assert r.committed == {"a"}


def test_read_after_write_flags_broken_isolation():
    r = _FakeRunner(committed={"a"}, broken_read_after_write=True)
    res = verify_read_after_write(
        backend="fake", runner=r,
        write_cypher="WRITE b", read_cypher="READ",
        expected_min_rows=2,
    )
    assert res.has_violations
    v = res.violations[0]
    assert v.invariant == "read_after_write"
    assert v.backend == "fake"
    assert v.actual_bag_len == 1


# --- I2 Repeatable-Read ---------------------------------------------------

def test_repeatable_read_stable_returns_no_violation():
    r = _FakeRunner(committed={"a", "b", "c"})
    res = verify_repeatable_read(
        backend="fake", runner=r, read_cypher="READ"
    )
    assert not res.has_violations


def test_repeatable_read_flags_phantom():
    r = _FakeRunner(committed={"a"}, broken_repeatable_read=True)
    res = verify_repeatable_read(
        backend="fake", runner=r, read_cypher="READ"
    )
    assert res.has_violations
    assert res.violations[0].invariant == "repeatable_read"


# --- I3 Conflict-Abort ----------------------------------------------------

def test_conflict_abort_happy_path():
    r = _FakeRunner(committed={"a", "b"})
    res = verify_conflict_abort(
        backend="fake", runner=r,
        write_cypher="WRITE c", read_cypher="READ",
    )
    assert not res.has_violations
    # Committed state unchanged because tx was rolled back.
    assert r.committed == {"a", "b"}


def test_conflict_abort_flags_leak():
    r = _FakeRunner(committed={"a"}, broken_conflict_abort=True)
    res = verify_conflict_abort(
        backend="fake", runner=r,
        write_cypher="WRITE leaked", read_cypher="READ",
    )
    assert res.has_violations
    v = res.violations[0]
    assert v.invariant == "conflict_abort"
    # Leaked write surfaces as an extra row in the post-rollback bag.
    assert v.actual_bag_len == 2 and v.expected_bag_len == 1


def test_conflict_abort_accepts_external_baseline():
    r = _FakeRunner(committed={"x"})
    baseline = canonical_bag([{"node_id": "x"}])
    res = verify_conflict_abort(
        backend="fake", runner=r,
        write_cypher="WRITE y", read_cypher="READ",
        baseline_bag=baseline,
    )
    assert not res.has_violations
