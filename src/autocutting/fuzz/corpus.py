"""Persistent SQLite-backed corpus for fuzz campaigns.

The corpus stores three things:

* The set of fuzz cases that have ever been executed (so a campaign can resume
  and skip already-explored points in the configuration space).
* Unique bug findings keyed by a deduplication signature so we don't drown in
  duplicates of the same logic vulnerability.
* Aggregate counters for reporting (executions, oracle hits, perf hits,
  differential hits, exceptions).

The schema is intentionally tiny so it remains debuggable via the ``sqlite3``
CLI in the field.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


_SCHEMA = """
CREATE TABLE IF NOT EXISTS executions (
    case_id TEXT PRIMARY KEY,
    backend TEXT NOT NULL,
    strategy TEXT NOT NULL,
    query_type TEXT NOT NULL,
    blocks INTEGER NOT NULL,
    seed_size INTEGER NOT NULL,
    topology TEXT NOT NULL,
    hint TEXT NOT NULL,
    captured_at REAL NOT NULL,
    bug_kind TEXT,
    bug_signature TEXT
);

CREATE TABLE IF NOT EXISTS bugs (
    signature TEXT PRIMARY KEY,
    bug_kind TEXT NOT NULL,
    backend TEXT NOT NULL,
    strategy TEXT NOT NULL,
    query_type TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    hits INTEGER NOT NULL,
    case_id TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS coverage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    backend TEXT NOT NULL,
    strategy TEXT NOT NULL,
    query_type TEXT NOT NULL,
    oracle_mode TEXT NOT NULL,
    topology TEXT NOT NULL,
    hint TEXT NOT NULL,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL,
    skip_reason TEXT,
    row_count INTEGER,
    metadata_json TEXT NOT NULL,
    captured_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS perf_noise (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    backend TEXT NOT NULL,
    strategy TEXT NOT NULL,
    query_type TEXT NOT NULL,
    topology TEXT NOT NULL,
    hint TEXT NOT NULL,
    noise_kind TEXT NOT NULL,
    message TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    captured_at REAL NOT NULL
);
"""


@dataclass(slots=True)
class BugRecord:
    signature: str
    bug_kind: str
    backend: str
    strategy: str
    query_type: str
    case_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    hits: int = 1
    first_seen: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)


class FuzzCorpus:
    def __init__(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        # check_same_thread=False because the multi-backend campaign runs
        # each round on a worker thread (round-timeout watchdog) but still
        # writes to the same corpus from the main thread. The lock below
        # serializes all access so concurrent writes are safe.
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.RLock()
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "FuzzCorpus":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----- bookkeeping ---------------------------------------------------
    def record_execution(
        self,
        *,
        case_id: str,
        backend: str,
        strategy: str,
        query_type: str,
        blocks: int,
        seed_size: int,
        topology: str,
        hint: str,
        bug_kind: str | None,
        bug_signature: str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO executions (case_id, backend, strategy, "
                "query_type, blocks, seed_size, topology, hint, captured_at, "
                "bug_kind, bug_signature) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_id,
                    backend,
                    strategy,
                    query_type,
                    blocks,
                    seed_size,
                    topology,
                    hint,
                    time.time(),
                    bug_kind,
                    bug_signature,
                ),
            )
            self._bump("executions", 1)
            self._conn.commit()

    def bump_counter(self, name: str, delta: int = 1) -> None:
        with self._lock:
            self._bump(name, delta)
            self._conn.commit()

    def counters(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT name, value FROM counters").fetchall()
        return {name: int(value) for name, value in rows}

    def record_coverage_event(
        self,
        *,
        case_id: str,
        backend: str,
        strategy: str,
        query_type: str,
        oracle_mode: str,
        topology: str,
        hint: str,
        event_type: str,
        status: str,
        skip_reason: str | None = None,
        row_count: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record an observation used by coverage dashboards.

        This table is intentionally append-only and best-effort: campaign code
        can record sampling skips, oracle passes, oracle violations, and timeout
        shapes without changing the older ``executions`` schema.
        """
        with self._lock:
            self._conn.execute(
                "INSERT INTO coverage_events (case_id, backend, strategy, "
                "query_type, oracle_mode, topology, hint, event_type, status, "
                "skip_reason, row_count, metadata_json, captured_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_id,
                    backend,
                    strategy,
                    query_type,
                    oracle_mode,
                    topology,
                    hint,
                    event_type,
                    status,
                    skip_reason,
                    row_count,
                    json.dumps(metadata or {}, default=str, ensure_ascii=False),
                    time.time(),
                ),
            )
            self._bump("coverage_events", 1)
            self._conn.commit()

    def record_perf_noise(
        self,
        *,
        case_id: str,
        backend: str,
        strategy: str,
        query_type: str,
        topology: str,
        hint: str,
        noise_kind: str,
        message: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record performance/noise observations that should not be bugs."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO perf_noise (case_id, backend, strategy, query_type, "
                "topology, hint, noise_kind, message, metadata_json, captured_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    case_id,
                    backend,
                    strategy,
                    query_type,
                    topology,
                    hint,
                    noise_kind,
                    message,
                    json.dumps(metadata or {}, default=str, ensure_ascii=False),
                    time.time(),
                ),
            )
            self._bump("perf_noise", 1)
            self._conn.commit()

    # ----- bug deduplication --------------------------------------------
    def upsert_bug(self, record: BugRecord) -> bool:
        """Insert ``record`` if new, otherwise increment its hit counter.

        Returns ``True`` when the bug was new.
        """
        with self._lock:
            existing = self._conn.execute(
                "SELECT hits FROM bugs WHERE signature = ?", (record.signature,)
            ).fetchone()
            now = time.time()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO bugs (signature, bug_kind, backend, strategy, "
                    "query_type, first_seen, last_seen, hits, case_id, "
                    "payload_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        record.signature,
                        record.bug_kind,
                        record.backend,
                        record.strategy,
                        record.query_type,
                        now,
                        now,
                        1,
                        record.case_id,
                        json.dumps(record.payload, default=str, ensure_ascii=False),
                    ),
                )
                self._bump("unique_bugs", 1)
                self._conn.commit()
                return True

            self._conn.execute(
                "UPDATE bugs SET last_seen = ?, hits = hits + 1 WHERE signature = ?",
                (now, record.signature),
            )
            self._bump("duplicate_bugs", 1)
            self._conn.commit()
            return False

    def list_bugs(self) -> list[BugRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT signature, bug_kind, backend, strategy, query_type, "
                "first_seen, last_seen, hits, case_id, payload_json "
                "FROM bugs ORDER BY first_seen ASC"
            ).fetchall()
        bugs: list[BugRecord] = []
        for row in rows:
            (
                signature,
                bug_kind,
                backend,
                strategy,
                query_type,
                first_seen,
                last_seen,
                hits,
                case_id,
                payload_json,
            ) = row
            bugs.append(
                BugRecord(
                    signature=signature,
                    bug_kind=bug_kind,
                    backend=backend,
                    strategy=strategy,
                    query_type=query_type,
                    case_id=case_id,
                    payload=json.loads(payload_json) if payload_json else {},
                    hits=int(hits),
                    first_seen=float(first_seen),
                    last_seen=float(last_seen),
                )
            )
        return bugs

    def _bump(self, name: str, delta: int) -> None:
        self._conn.execute(
            "INSERT INTO counters (name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
            (name, delta),
        )

    # ----- helpers -------------------------------------------------------
    @staticmethod
    def signature_for(*, bug_kind: str, payload: Iterable[Any]) -> str:
        canonical = json.dumps(
            [bug_kind, *list(payload)],
            default=str,
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
