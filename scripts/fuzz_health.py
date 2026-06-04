#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


STALE_AFTER_SECONDS = 60 * 60
HIGH_ERROR_RATE = 0.30
LOG_SCAN_LIMIT = 5000


@dataclass(slots=True)
class RunHealth:
    run: str
    corpus: str
    log: str
    executions: int = 0
    unique_bugs: int = 0
    last_event_age_seconds: float | None = None
    iteration_rate_1h: float = 0.0
    iteration_rate_6h: float = 0.0
    bug_kind_distribution: dict[str, int] = field(default_factory=dict)
    status_distribution: dict[str, int] = field(default_factory=dict)
    query_backend_matrix: list[dict[str, Any]] = field(default_factory=list)
    zero_row_ratio: float | None = None
    error_ratio: float = 0.0
    timeout_hang_count: int = 0
    top_backend_errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        if self.errors:
            return 2
        if self.warnings:
            return 1
        return 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "corpus": self.corpus,
            "log": self.log,
            "executions": self.executions,
            "unique_bugs": self.unique_bugs,
            "last_event_age_seconds": self.last_event_age_seconds,
            "iteration_rate_1h": self.iteration_rate_1h,
            "iteration_rate_6h": self.iteration_rate_6h,
            "bug_kind_distribution": self.bug_kind_distribution,
            "status_distribution": self.status_distribution,
            "query_backend_matrix": self.query_backend_matrix,
            "zero_row_ratio": self.zero_row_ratio,
            "error_ratio": self.error_ratio,
            "timeout_hang_count": self.timeout_hang_count,
            "top_backend_errors": self.top_backend_errors,
            "warnings": self.warnings,
            "errors": self.errors,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only health report for AutoCutting fuzz run directories."
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON.")
    parser.add_argument("runs", nargs="+", help="Run directories to inspect.")
    args = parser.parse_args(argv)

    reports = [inspect_run(Path(run)) for run in args.runs]
    if args.json:
        payload = {
            "generated_at": time.time(),
            "runs": [report.to_dict() for report in reports],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    else:
        for index, report in enumerate(reports):
            if index:
                print()
            print(format_text(report))
    return max((report.exit_code for report in reports), default=0)


def inspect_run(run_dir: Path) -> RunHealth:
    corpus_path = run_dir / "corpus.sqlite"
    log_path = run_dir / "run.log"
    report = RunHealth(
        run=str(run_dir),
        corpus=str(corpus_path),
        log=str(log_path),
    )
    if not corpus_path.exists():
        report.errors.append("missing corpus.sqlite")
    if not log_path.exists():
        report.errors.append("missing run.log")
    if report.errors:
        return report

    now = time.time()
    try:
        with sqlite3.connect(f"file:{corpus_path}?mode=ro", uri=True) as connection:
            report.executions = scalar(connection, "SELECT COUNT(*) FROM executions")
            report.unique_bugs = scalar(connection, "SELECT COUNT(*) FROM bugs")
            report.last_event_age_seconds = last_event_age(connection, now)
            report.iteration_rate_1h = iteration_rate(connection, now, hours=1)
            report.iteration_rate_6h = iteration_rate(connection, now, hours=6)
            report.bug_kind_distribution = bug_kind_distribution(connection)
            report.status_distribution = status_distribution(connection)
            report.query_backend_matrix = query_backend_matrix(connection)
            report.zero_row_ratio = zero_row_ratio(connection)
            report.error_ratio = error_ratio(report.status_distribution)
            report.timeout_hang_count = timeout_hang_count(connection)
            db_errors = top_backend_errors_from_db(connection)
    except (sqlite3.Error, OSError, ValueError, json.JSONDecodeError) as exc:
        report.errors.append(
            f"corpus damaged or unreadable: {type(exc).__name__}: {exc}"
        )
        return report

    log_counts, log_timeout_count, latest_log_age = inspect_log(log_path, now)
    merged_errors = Counter(db_errors)
    merged_errors.update(log_counts)
    report.top_backend_errors = [
        {"error": error, "count": count}
        for error, count in merged_errors.most_common(10)
    ]
    report.timeout_hang_count += log_timeout_count
    if latest_log_age is not None and (
        report.last_event_age_seconds is None
        or latest_log_age < report.last_event_age_seconds
    ):
        report.last_event_age_seconds = latest_log_age

    apply_warnings(report)
    return report


def scalar(
    connection: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...] = (),
) -> int:
    row = connection.execute(sql, params).fetchone()
    return int(row[0] if row else 0)


def table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def last_event_age(connection: sqlite3.Connection, now: float) -> float | None:
    timestamps: list[float] = []
    for table, column in (
        ("executions", "captured_at"),
        ("bugs", "last_seen"),
        ("coverage_events", "captured_at"),
        ("perf_noise", "captured_at"),
    ):
        if not table_exists(connection, table):
            continue
        row = connection.execute(f"SELECT MAX({column}) FROM {table}").fetchone()
        if row and row[0] is not None:
            timestamps.append(float(row[0]))
    if not timestamps:
        return None
    return max(0.0, now - max(timestamps))


def iteration_rate(connection: sqlite3.Connection, now: float, *, hours: int) -> float:
    since = now - (hours * 60 * 60)
    count = scalar(
        connection,
        "SELECT COUNT(*) FROM executions WHERE captured_at >= ?",
        (since,),
    )
    if count == 0 and table_exists(connection, "coverage_events"):
        count = scalar(
            connection,
            """
            SELECT COUNT(*) FROM coverage_events
            WHERE captured_at >= ? AND event_type IN ('round', 'perf_noise', 'sampling')
            """,
            (since,),
        )
    return count / float(hours)


def bug_kind_distribution(connection: sqlite3.Connection) -> dict[str, int]:
    distribution = Counter({"NEW": 0, "DUP": 0, "flaky": 0, "confirmed": 0})
    rows = connection.execute("SELECT bug_kind, hits, payload_json FROM bugs").fetchall()
    for bug_kind, hits, payload_json in rows:
        bug_kind_text = str(bug_kind or "")
        distribution["NEW"] += 1
        distribution["DUP"] += max(0, int(hits or 0) - 1)
        if bug_kind_text.startswith("flaky:"):
            distribution["flaky"] += 1
        try:
            payload = json.loads(payload_json or "{}")
        except json.JSONDecodeError:
            payload = {}
        classification = (payload.get("inline_triage") or {}).get("classification")
        if classification == "flaky":
            distribution["flaky"] += 1
        elif classification == "confirmed":
            distribution["confirmed"] += 1
    return dict(distribution)


def status_distribution(connection: sqlite3.Connection) -> dict[str, int]:
    distribution: Counter[str] = Counter()
    if table_exists(connection, "coverage_events"):
        rows = connection.execute(
            "SELECT status, COUNT(*) FROM coverage_events GROUP BY status"
        ).fetchall()
        distribution.update({str(status): int(count) for status, count in rows})
    if not distribution:
        rows = connection.execute(
            "SELECT bug_kind, COUNT(*) FROM executions GROUP BY bug_kind"
        ).fetchall()
        for bug_kind, count in rows:
            distribution[status_from_bug_kind(bug_kind)] += int(count)
    for status in (
        "passed",
        "differential",
        "planner_diff",
        "partition_oracle",
        "error",
        "skipped",
    ):
        distribution.setdefault(status, 0)
    return dict(distribution)


def status_from_bug_kind(bug_kind: str | None) -> str:
    if not bug_kind:
        return "passed"
    if bug_kind in {"differential", "planner_diff", "partition_oracle"}:
        return bug_kind
    if str(bug_kind).startswith("exception:"):
        return "error"
    return str(bug_kind)


def query_backend_matrix(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT query_type, backend, COUNT(*) AS count,
               COUNT(DISTINCT topology) AS topology_count,
               COUNT(DISTINCT strategy) AS strategy_count,
               SUM(CASE WHEN bug_kind IS NULL THEN 0 ELSE 1 END) AS bug_count
        FROM executions
        GROUP BY query_type, backend
        ORDER BY count DESC, query_type ASC, backend ASC
        LIMIT 80
        """
    ).fetchall()
    return [
        {
            "query_type": str(row[0]),
            "backend": str(row[1]),
            "count": int(row[2]),
            "topology_count": int(row[3] or 0),
            "strategy_count": int(row[4] or 0),
            "bug_count": int(row[5] or 0),
        }
        for row in rows
    ]


def zero_row_ratio(connection: sqlite3.Connection) -> float | None:
    if not table_exists(connection, "coverage_events"):
        return None
    row = connection.execute(
        """
        SELECT SUM(CASE WHEN row_count = 0 THEN 1 ELSE 0 END), COUNT(*)
        FROM coverage_events
        WHERE row_count IS NOT NULL
        """
    ).fetchone()
    zero = int(row[0] or 0) if row else 0
    total = int(row[1] or 0) if row else 0
    if total == 0:
        return None
    return zero / total


def error_ratio(distribution: dict[str, int]) -> float:
    total = sum(distribution.values())
    if total <= 0:
        return 0.0
    error_count = sum(
        count
        for status, count in distribution.items()
        if status in {"failed", "error", "timeout"}
        or status.startswith("exception:")
    )
    return error_count / total


def timeout_hang_count(connection: sqlite3.Connection) -> int:
    count = 0
    if table_exists(connection, "coverage_events"):
        count += scalar(
            connection,
            """
            SELECT COUNT(*) FROM coverage_events
            WHERE status IN ('timeout', 'hang') OR skip_reason LIKE '%timeout%'
            """,
        )
    if table_exists(connection, "perf_noise"):
        count += scalar(
            connection,
            """
            SELECT COUNT(*) FROM perf_noise
            WHERE noise_kind LIKE '%timeout%' OR noise_kind LIKE '%hang%'
               OR message LIKE '%timeout%' OR message LIKE '%hang%'
            """,
        )
    return count


def top_backend_errors_from_db(connection: sqlite3.Connection) -> Counter[str]:
    counts: Counter[str] = Counter()
    if not table_exists(connection, "coverage_events"):
        return counts
    rows = connection.execute(
        "SELECT metadata_json FROM coverage_events WHERE metadata_json LIKE '%backend_errors%'"
    ).fetchall()
    for (metadata_json,) in rows:
        try:
            metadata = json.loads(metadata_json or "{}")
        except json.JSONDecodeError:
            continue
        for message in (metadata.get("backend_errors") or {}).values():
            counts[compact_error(str(message))] += 1
    return counts


def inspect_log(log_path: Path, now: float) -> tuple[Counter[str], int, float | None]:
    counts: Counter[str] = Counter()
    timeout_count = 0
    latest_age: float | None = None
    try:
        latest_age = max(0.0, now - log_path.stat().st_mtime)
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return counts, timeout_count, latest_age
    for line in lines[-LOG_SCAN_LIMIT:]:
        for match in re.finditer(r"ERR\[([^\]]+)\]", line):
            counts[match.group(1)] += 1
        fail_match = re.search(r"fail=([^\s]+)", line)
        if fail_match:
            for part in fail_match.group(1).split(","):
                if part:
                    counts[part] += 1
        lowered = line.lower()
        if "timeout" in lowered or "hang" in lowered:
            timeout_count += 1
    return counts, timeout_count, latest_age


def compact_error(message: str) -> str:
    compact = " ".join(message.split())
    return compact[:160]


def apply_warnings(report: RunHealth) -> None:
    if report.last_event_age_seconds is None:
        report.warnings.append("stale lane: no events recorded")
    elif report.last_event_age_seconds > STALE_AFTER_SECONDS:
        hours = report.last_event_age_seconds / 3600.0
        report.warnings.append(f"stale lane: last event {hours:.1f}h ago")
    if report.error_ratio > HIGH_ERROR_RATE:
        report.warnings.append(f"high error ratio: {report.error_ratio:.1%}")
    if report.iteration_rate_6h <= 0:
        report.warnings.append("no new coverage/executions in the last 6h")


def format_text(report: RunHealth) -> str:
    lines = [f"[fuzz-health] run={report.run}"]
    if report.errors:
        lines.extend(f"  ERROR {error}" for error in report.errors)
        return "\n".join(lines)
    age = (
        "never"
        if report.last_event_age_seconds is None
        else format_age(report.last_event_age_seconds)
    )
    zero_ratio = (
        "n/a" if report.zero_row_ratio is None else f"{report.zero_row_ratio:.1%}"
    )
    lines.append(
        "  corpus executions={executions} unique_bugs={bugs} last_event_age={age}".format(
            executions=report.executions,
            bugs=report.unique_bugs,
            age=age,
        )
    )
    lines.append(
        "  iteration_rate 1h={one:.2f}/h 6h={six:.2f}/h zero_rows={zero} ERR={err:.1%} timeouts={timeouts}".format(
            one=report.iteration_rate_1h,
            six=report.iteration_rate_6h,
            zero=zero_ratio,
            err=report.error_ratio,
            timeouts=report.timeout_hang_count,
        )
    )
    lines.append("  bug kinds: " + format_counter(report.bug_kind_distribution))
    lines.append("  statuses: " + format_counter(report.status_distribution))
    lines.append("  query/backend matrix:")
    for row in report.query_backend_matrix[:12]:
        lines.append(
            "    {query_type:<24} {backend:<28} n={count:<5} bugs={bug_count:<3} topo={topology_count:<2} strat={strategy_count:<2}".format(
                **row
            )
        )
    if report.top_backend_errors:
        lines.append("  top backend errors:")
        for row in report.top_backend_errors[:8]:
            lines.append(f"    {row['count']:<5} {row['error']}")
    if report.warnings:
        lines.append("  warnings:")
        lines.extend(f"    WARN {warning}" for warning in report.warnings)
    return "\n".join(lines)


def format_counter(values: dict[str, int]) -> str:
    if not values:
        return "-"
    return ", ".join(f"{key}={value}" for key, value in sorted(values.items()))


def format_age(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"


if __name__ == "__main__":
    raise SystemExit(main())
