from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from autocutting.fuzz.multi_registry import QUERY_ORACLE_MODE


@dataclass(slots=True)
class CoverageReport:
    corpus: str
    executions: int
    unique_bugs: int
    query_backend: list[dict[str, Any]] = field(default_factory=list)
    oracle_events: list[dict[str, Any]] = field(default_factory=list)
    bug_kinds: list[dict[str, Any]] = field(default_factory=list)
    query_topology_strategy: list[dict[str, Any]] = field(default_factory=list)
    hint_distribution: list[dict[str, Any]] = field(default_factory=list)
    seed_size_buckets: list[dict[str, Any]] = field(default_factory=list)
    row_count_buckets: list[dict[str, Any]] = field(default_factory=list)
    coverage_events_last_seen: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "corpus": self.corpus,
            "executions": self.executions,
            "unique_bugs": self.unique_bugs,
            "query_backend": self.query_backend,
            "oracle_events": self.oracle_events,
            "bug_kinds": self.bug_kinds,
            "query_topology_strategy": self.query_topology_strategy,
            "hint_distribution": self.hint_distribution,
            "seed_size_buckets": self.seed_size_buckets,
            "row_count_buckets": self.row_count_buckets,
            "coverage_events_last_seen": self.coverage_events_last_seen,
        }

    def to_text(self, *, top: int = 20) -> str:
        lines = [
            f"[coverage] corpus={self.corpus}",
            f"[coverage] executions={self.executions} unique_bugs={self.unique_bugs}",
        ]
        if self.bug_kinds:
            lines.append("[coverage] bug kinds:")
            for row in self.bug_kinds[:top]:
                lines.append(f"  {row['bug_kind']:<28} {row['count']}")
        if self.oracle_events:
            lines.append("[coverage] oracle events:")
            for row in self.oracle_events[:top]:
                reason = f" skip={row['skip_reason']}" if row.get("skip_reason") else ""
                lines.append(
                    "  {query_type:<24} {oracle_mode:<12} {event_type:<18} "
                    "{status:<12} {count}{reason}".format(**row, reason=reason)
                )
        if self.query_backend:
            lines.append("[coverage] query/backend matrix:")
            for row in self.query_backend[:top]:
                lines.append(
                    "  {query_type:<24} {oracle_mode:<12} {backend:<28} "
                    "n={count:<5} bugs={bug_count:<3} topo={topology_count:<2} "
                    "strat={strategy_count:<2}".format(**row)
                )
        if self.query_topology_strategy:
            lines.append("[coverage] query/topology/strategy:")
            for row in self.query_topology_strategy[:top]:
                lines.append(
                    "  {query_type:<24} {topology:<18} {strategy:<16} "
                    "n={count:<5} bugs={bug_count:<3} backends={backend_count:<2}".format(
                        **row
                    )
                )
        if self.hint_distribution:
            lines.append("[coverage] hints:")
            for row in self.hint_distribution[:top]:
                lines.append(f"  {row['hint']:<40} {row['count']}")
        if self.seed_size_buckets:
            lines.append("[coverage] seed size buckets:")
            for row in self.seed_size_buckets:
                lines.append(f"  {row['bucket']:<8} {row['count']}")
        if self.row_count_buckets:
            lines.append("[coverage] row count buckets:")
            for row in self.row_count_buckets:
                lines.append(f"  {row['bucket']:<8} {row['count']}")
        if self.coverage_events_last_seen is not None:
            lines.append(
                f"[coverage] coverage_events last_seen={self.coverage_events_last_seen:.3f}"
            )
        return "\n".join(lines)


def build_coverage_report(corpus_path: str | Path) -> CoverageReport:
    path = Path(corpus_path)
    if not path.exists():
        raise FileNotFoundError(f"Corpus does not exist: {path}")

    with sqlite3.connect(str(path)) as connection:
        executions = _scalar(connection, "SELECT COUNT(*) FROM executions")
        unique_bugs = _scalar(connection, "SELECT COUNT(*) FROM bugs")
        query_backend = _query_backend_rows(connection)
        bug_kinds = _bug_kind_rows(connection)
        query_topology_strategy = _query_topology_strategy_rows(connection)
        hint_distribution = _hint_distribution_rows(connection)
        seed_size_buckets = _seed_size_bucket_rows(connection)
        oracle_events = (
            _oracle_event_rows(connection)
            if _table_exists(connection, "coverage_events")
            else []
        )
        row_count_buckets = (
            _row_count_bucket_rows(connection)
            if _table_exists(connection, "coverage_events")
            else []
        )
        coverage_events_last_seen = (
            _coverage_events_last_seen(connection)
            if _table_exists(connection, "coverage_events")
            else None
        )

    return CoverageReport(
        corpus=str(path),
        executions=executions,
        unique_bugs=unique_bugs,
        query_backend=query_backend,
        oracle_events=oracle_events,
        bug_kinds=bug_kinds,
        query_topology_strategy=query_topology_strategy,
        hint_distribution=hint_distribution,
        seed_size_buckets=seed_size_buckets,
        row_count_buckets=row_count_buckets,
        coverage_events_last_seen=coverage_events_last_seen,
    )


def _scalar(connection: sqlite3.Connection, sql: str) -> int:
    row = connection.execute(sql).fetchone()
    return int(row[0] if row else 0)


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _oracle_mode(query_type: str) -> str:
    return QUERY_ORACLE_MODE.get(query_type, "differential")


def _query_backend_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT query_type, backend, COUNT(*) AS count,
               SUM(CASE WHEN bug_kind IS NULL THEN 0 ELSE 1 END) AS bug_count,
               COUNT(DISTINCT topology) AS topology_count,
               COUNT(DISTINCT strategy) AS strategy_count
        FROM executions
        GROUP BY query_type, backend
        ORDER BY count DESC, query_type ASC, backend ASC
        """
    ).fetchall()
    return [
        {
            "query_type": str(query_type),
            "oracle_mode": _oracle_mode(str(query_type)),
            "backend": str(backend),
            "count": int(count),
            "bug_count": int(bug_count or 0),
            "topology_count": int(topology_count or 0),
            "strategy_count": int(strategy_count or 0),
        }
        for query_type, backend, count, bug_count, topology_count, strategy_count in rows
    ]


def _bug_kind_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT bug_kind, COUNT(*) AS count, SUM(hits) AS hits
        FROM bugs
        GROUP BY bug_kind
        ORDER BY count DESC, bug_kind ASC
        """
    ).fetchall()
    return [
        {"bug_kind": str(kind), "count": int(count), "hits": int(hits or 0)}
        for kind, count, hits in rows
    ]


def _query_topology_strategy_rows(
    connection: sqlite3.Connection,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT query_type, topology, strategy, COUNT(*) AS count,
               SUM(CASE WHEN bug_kind IS NULL THEN 0 ELSE 1 END) AS bug_count,
               COUNT(DISTINCT backend) AS backend_count
        FROM executions
        GROUP BY query_type, topology, strategy
        ORDER BY count DESC, query_type ASC, topology ASC, strategy ASC
        """
    ).fetchall()
    return [
        {
            "query_type": str(query_type),
            "topology": str(topology),
            "strategy": str(strategy),
            "count": int(count),
            "bug_count": int(bug_count or 0),
            "backend_count": int(backend_count or 0),
        }
        for query_type, topology, strategy, count, bug_count, backend_count in rows
    ]


def _hint_distribution_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT CASE WHEN hint = '' THEN '(none)' ELSE hint END AS hint,
               COUNT(*) AS count,
               SUM(CASE WHEN bug_kind IS NULL THEN 0 ELSE 1 END) AS bug_count
        FROM executions
        GROUP BY CASE WHEN hint = '' THEN '(none)' ELSE hint END
        ORDER BY count DESC, hint ASC
        """
    ).fetchall()
    return [
        {"hint": str(hint), "count": int(count), "bug_count": int(bug_count or 0)}
        for hint, count, bug_count in rows
    ]


def _seed_size_bucket(value: int) -> str:
    if value <= 12:
        return "3-12"
    if value <= 50:
        return "13-50"
    if value <= 120:
        return "51-120"
    if value <= 260:
        return "121-260"
    return "261+"


def _row_count_bucket(value: int) -> str:
    if value <= 0:
        return "0"
    if value == 1:
        return "1"
    if value <= 10:
        return "2-10"
    if value <= 100:
        return "11-100"
    return "101+"


def _bucket_rows(counts: dict[str, int], order: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {"bucket": bucket, "count": int(counts.get(bucket, 0))}
        for bucket in order
    ]


def _seed_size_bucket_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute("SELECT seed_size FROM executions").fetchall()
    counts: dict[str, int] = {}
    for (seed_size,) in rows:
        bucket = _seed_size_bucket(int(seed_size or 0))
        counts[bucket] = counts.get(bucket, 0) + 1
    return _bucket_rows(counts, ("3-12", "13-50", "51-120", "121-260", "261+"))


def _row_count_bucket_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT row_count FROM coverage_events WHERE row_count IS NOT NULL"
    ).fetchall()
    counts: dict[str, int] = {}
    for (row_count,) in rows:
        bucket = _row_count_bucket(int(row_count or 0))
        counts[bucket] = counts.get(bucket, 0) + 1
    return _bucket_rows(counts, ("0", "1", "2-10", "11-100", "101+"))


def _coverage_events_last_seen(connection: sqlite3.Connection) -> float | None:
    row = connection.execute("SELECT MAX(captured_at) FROM coverage_events").fetchone()
    if not row or row[0] is None:
        return None
    return float(row[0])

def _oracle_event_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT query_type, oracle_mode, event_type, status,
               COALESCE(skip_reason, '') AS skip_reason, COUNT(*) AS count
        FROM coverage_events
        GROUP BY query_type, oracle_mode, event_type, status, COALESCE(skip_reason, '')
        ORDER BY count DESC, query_type ASC, event_type ASC
        """
    ).fetchall()
    return [
        {
            "query_type": str(query_type),
            "oracle_mode": str(oracle_mode),
            "event_type": str(event_type),
            "status": str(status),
            "skip_reason": str(skip_reason) or None,
            "count": int(count),
        }
        for query_type, oracle_mode, event_type, status, skip_reason, count in rows
    ]


def coverage_report_json(corpus_path: str | Path) -> str:
    return json.dumps(
        build_coverage_report(corpus_path).to_dict(),
        indent=2,
        ensure_ascii=False,
        default=str,
    )