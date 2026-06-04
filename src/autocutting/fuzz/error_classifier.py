"""Exception sub-classification + auto-ban registry.

Seven sub-buckets for the previously monolithic ``exception`` bug class:
  * ``parser_error``       — backend rejected the query syntactically.
  * ``unsupported_feature``— backend parsed it but cannot execute the
                             construct (e.g. GDS plugin missing,
                             ``OPTIONAL MATCH`` over patterns Memgraph
                             does not support).
    * ``backend_unavailable``— driver could not establish a usable connection
                                                         to the backend service.
  * ``runtime_error``      — execution started but blew up (entity not
                             found mid-traversal, internal stack overflow).
  * ``timeout``            — query exceeded the executor budget.
  * ``resource_limit``     — backend exhausted local memory / buffer-pool budget.
  * ``entity_not_found``   — concurrent state leakage; very common when
                             multiple workers share a Bolt server. Already
                             a known harness false-positive class.

The same patterns are used to decide whether a (query_template, backend)
pair should be auto-banned for the rest of the campaign: any pair that
emits ≥``BAN_THRESHOLD`` ``unsupported_feature`` or ``parser_error``
classifications is silently removed from the eligible-backend set so we
do not record dozens of duplicate bugs for the same root cause.
"""

from __future__ import annotations

import re
import threading
from collections import defaultdict


BAN_THRESHOLD: int = 3
BANNABLE_KINDS: frozenset[str] = frozenset(
    {"unsupported_feature", "parser_error"}
)

# Order matters: the first matching pattern wins. Patterns are case-
# insensitive substrings (cheap; no regex compile cost in the hot path).
_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "backend_unavailable",
        (
            "serviceunavailable",
            "couldn't connect",
            "could not connect",
            "connection refused",
            "actively refused",
            "failed to read four byte bolt handshake",
            "failed to establish connection",
            "unable to retrieve routing information",
        ),
    ),
    (
        "timeout",
        ("timeout", "timed out", "transaction has been terminated"),
    ),
    (
        "resource_limit",
        (
            "unable to allocate memory",
            "buffer pool is full",
            "out of memory",
            "memory allocation failed",
            "oom",
        ),
    ),
    (
        "transient_conflict",
        (
            # Memgraph TransientError on concurrent write conflict.
            "transienterror",
            "cannot resolve conflicting transactions",
            # Neo4j transient deadlock / leader switch / lock-acquire fail.
            "deadlockdetected",
            "transaction has been marked for failure",
            "lockclient",
            "failed to acquire lock",
            # Memgraph / RedisGraph retry-after-conflict.
            "retry this transaction",
            "concurrent modification",
        ),
    ),
    (
        "entity_not_found",
        (
            "unable to load node",
            "unable to load relationship",
            "entitynotfound",
            "node with id",
        ),
    ),
    (
        "parser_error",
        (
            "syntaxerror",
            "syntax error",
            "invalid input",
            "invalid syntax",
            "parsing error",
            "expected one of",
            "neo.clienterror.statement.syntaxerror",
        ),
    ),
    (
        "unsupported_feature",
        (
            "unknown function",
            "unknown procedure",
            "no such procedure",
            "is not a valid procedure",
            "unsupported",
            "not implemented",
            "feature not supported",
            "order by node is not supported",
            "no procedure with the name",
            "there is no procedure",  # Memgraph wording
            "no procedure named",      # Memgraph wording
            "procedurenotfound",        # Neo4j status code
            # Concrete "GDS plugin missing" phrasings only. Earlier we
            # used the bare substring "gds." which matched ANY error
            # that happened to mention a procedure name (runtime errors,
            # OOMs, type-coercion failures, ...) and silently auto-banned
            # bug-yielding GDS templates. Anchor on the explicit
            # missing-procedure wording so only true unsupported-feature
            # errors strike.
            "unknown procedure: gds",
            "no procedure with the name `gds",
            "no procedure named gds",
            "procedure gds.",
            # Same for MAGE: only count when MAGE is reported as missing.
            "unknown procedure: mage",
            "no procedure with the name `mage",
            "no procedure named mage",
        ),
    ),
)


def classify_exception(message: str | None) -> str:
    """Map an exception message to one of the exception sub-buckets.

    Returns ``"runtime_error"`` when no specific pattern matches — the
    safe default that does not trigger auto-ban.
    """
    if not message:
        return "runtime_error"
    text = message.lower()
    for bucket, needles in _PATTERNS:
        for needle in needles:
            if needle in text:
                return bucket
    return "runtime_error"


class AutoBanRegistry:
    """Thread-safe (template, backend, hint, classification) strike tracker.

    A strike is recorded each time a backend emits a bannable
    classification (``unsupported_feature`` / ``parser_error``) for a
    given query template and optimizer hint. After ``BAN_THRESHOLD``
    strikes that scoped key is permanently banned for the lifetime of this
    registry.
    """

    __slots__ = ("_strikes", "_banned", "_lock")

    def __init__(self) -> None:
        self._strikes: dict[tuple[str, str, str, str], int] = defaultdict(int)
        self._banned: set[tuple[str, str, str, str]] = set()
        self._lock = threading.Lock()

    @staticmethod
    def _key(
        template: str,
        backend: str,
        hint: str,
        classification: str,
    ) -> tuple[str, str, str, str]:
        return (template, backend, hint.strip(), classification)

    def record(
        self,
        template: str,
        backend: str,
        classification: str,
        *,
        hint: str = "",
    ) -> bool:
        """Record one classification.

        Returns ``True`` iff this call newly banned the scoped key (so the
        caller can log it once).
        """
        if classification not in BANNABLE_KINDS:
            return False
        key = self._key(template, backend, hint, classification)
        with self._lock:
            if key in self._banned:
                return False
            self._strikes[key] += 1
            if self._strikes[key] >= BAN_THRESHOLD:
                self._banned.add(key)
                return True
        return False

    def is_banned(self, template: str, backend: str, *, hint: str = "") -> bool:
        scoped = (template, backend, hint.strip())
        with self._lock:
            return any(key[:3] == scoped for key in self._banned)

    def banned_pairs(self) -> list[tuple[str, str]]:
        with self._lock:
            return sorted({(template, backend) for template, backend, _, _ in self._banned})
