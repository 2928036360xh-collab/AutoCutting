from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from autocutting.adapters import NetworkXAdapter
from autocutting.adapters.base import GraphAdapter
from autocutting.differential import DifferentialRunner
from autocutting.graph_generator import SeedGraphGenerator
from autocutting.graph_model import PropertyGraph
from autocutting.mutators.iso import NodeRelabelMutator
from autocutting.oracle import (
    OracleViolation,
    PerformanceOracle,
    PerformanceViolation,
    SubtractiveOracle,
)
from autocutting.partitioner import (
    GraphPartitioner,
    KNOWN_STRATEGIES,
    select_partitioner as _select_partitioner_factory,
)
from autocutting.fuzz import (
    FuzzCampaign,
    FuzzCorpus,
    FuzzRandomizer,
    MultiBackendCampaign,
    build_coverage_report,
)
from autocutting.fuzz.campaign import make_default_factories
from autocutting.fuzz.error_classifier import classify_exception
from autocutting.fuzz.multi_registry import QUERY_ORACLE_MODE, SUBTRACTIVE_REDUCERS
from autocutting.triage import BugClassification, triage_bug
from autocutting.query_builder import (
    GENERATED_CYPHER_QUERY,
    CypherQuery,
    CypherQueryBuilder,
    SubgraphRange,
)
from autocutting.runtime import QueryExecutor
from autocutting.mutators.seed import AdaptiveSeedMutator


_GENERATED_CYPHER_QUERIES = ",".join([GENERATED_CYPHER_QUERY] * 24)
_MULTI_CYPHER_QUERIES = (
    f"{_GENERATED_CYPHER_QUERIES},"
    "triangle,aggregate,"
    "label_filter,property_filter,optional_match,"
    "triangle_count,distinct_neighbors,pattern_count,"
    "with_order_limit,negation,"
    "two_hop_pairs,apr_two_hop,union_in_out,"
    "degree_histogram,with_order_limit_rows,"
    "case_classification,coalesce_pairs,"
    "gqs_lite_two_hop,gqs_lite_unwind_neighbors,"
    "call_subquery,exists_subquery,unwind_collect,"
    "pipeline_skip_limit"
)
_PATH_CYPHER_QUERIES = (
    "path,var_path,undirected_path,var_len_zero,"
    "length_distribution,named_path_metrics"
)
_HEAVY_CYPHER_QUERIES = (
    "pattern_comprehension,list_predicate_path,nested_call_union"
)
_GDS_QUERIES = "gds_wcc,gds_pagerank,gds_triangle_count,gds_scc,gds_kcore"
_BALANCED_STRATEGIES = (
    "sparse",
    "degree-high",
    "degree-low",
    "clustering-high",
    "clustering-low",
    "node-betweenness-high",
    "node-betweenness-low",
    "edge-betweenness-high",
    "edge-betweenness-low",
    "k-way",
    "anti-bridge",
    "community",
    "spectral",
)
_BALANCED_STRATEGY_CSV = ",".join(_BALANCED_STRATEGIES)


def _compact_status_text(text: str | None, *, limit: int = 80) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 3)] + "..."


def _multi_fuzz_marker(
    *, bug_kind: str | None, new_bug: bool, error: str | None
) -> str:
    if bug_kind is not None:
        return "NEW" if new_bug else "DUP"
    if error is not None:
        return "ERR"
    return "OK "


def _multi_fuzz_rows_summary(
    participants: list[str],
    full_rows: dict[str, int],
    backend_errors: dict[str, str] | None = None,
) -> str:
    backend_errors = backend_errors or {}
    pieces: list[str] = []
    for name in participants:
        if name in full_rows:
            value = str(full_rows[name])
        elif name in backend_errors:
            value = f"ERR[{classify_exception(backend_errors[name])}]"
        else:
            value = "-"
        pieces.append(f"{name}:{value}")
    return ",".join(pieces) or "-"


def _multi_fuzz_failure_summary(
    error: str | None,
    backend_errors: dict[str, str] | None = None,
) -> str:
    parts: list[str] = []
    if error:
        parts.append(f"err={_compact_status_text(error, limit=70)}")
    if backend_errors:
        failures = ",".join(
            f"{name}:{classify_exception(message)}"
            for name, message in sorted(backend_errors.items())
        )
        parts.append(f"fail={_compact_status_text(failures, limit=90)}")
    return " " + " ".join(parts) if parts else ""


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autocutting",
        description="Graph-cutting metamorphic bug detector for graph databases.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    detect = sub.add_parser(
        "detect",
        help="Run the end-to-end graph-cutting bug detection pipeline.",
    )
    detect.add_argument(
        "--backend",
        choices=["networkx", "neo4j", "memgraph", "kuzu"],
        default="networkx",
    )
    detect.add_argument(
        "--bolt-uri",
        default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"),
    )
    detect.add_argument(
        "--bolt-user",
        default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"),
    )
    detect.add_argument(
        "--bolt-password",
        default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"),
    )
    detect.add_argument(
        "--kuzu-path",
        default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"),
    )
    detect.add_argument(
        "--seed",
        choices=["default", "chain", "power-law"],
        default="default",
    )
    detect.add_argument("--seed-size", type=int, default=12)
    detect.add_argument(
        "--strategy",
        choices=KNOWN_STRATEGIES,
        default="sparse",
    )
    detect.add_argument("--blocks", type=int, default=3)
    detect.add_argument(
        "--query",
        choices=["path", "triangle", "aggregate"],
        default="path",
    )
    detect.add_argument(
        "--hint",
        default="",
        help="Optional optimizer hint prepended to the generated Cypher.",
    )
    detect.add_argument("--isomorphic-mutate", action="store_true")
    detect.add_argument(
        "--inject-bug",
        action="store_true",
        help="Drop one row from the last sub-graph result to simulate an engine bug.",
    )
    detect.add_argument(
        "--differential",
        action="store_true",
        help="Differential-test the chosen backend against an in-process NetworkX baseline.",
    )
    detect.add_argument(
        "--perf-threshold",
        default="2.0,500",
        help="PerformanceOracle threshold as 'factor,slack_ms'.",
    )
    detect.add_argument("--json", action="store_true")

    fuzz = sub.add_parser(
        "fuzz",
        help="Run a continuous fuzzing campaign across one or more backends.",
    )
    fuzz.add_argument(
        "--backends",
        default="networkx",
        help="Comma-separated backends to drive each iteration (e.g. 'neo4j,memgraph,networkx').",
    )
    fuzz.add_argument(
        "--bolt-uri",
        default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"),
    )
    fuzz.add_argument(
        "--bolt-user",
        default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"),
    )
    fuzz.add_argument(
        "--bolt-password",
        default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"),
    )
    fuzz.add_argument(
        "--kuzu-path",
        default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"),
    )
    fuzz.add_argument(
        "--falkor-host",
        default=os.environ.get("AUTOCUT_FALKOR_HOST", "localhost"),
    )
    fuzz.add_argument(
        "--falkor-port", type=int,
        default=int(os.environ.get("AUTOCUT_FALKOR_PORT", "6379")),
    )
    fuzz.add_argument(
        "--falkor-graph",
        default=os.environ.get("AUTOCUT_FALKOR_GRAPH", "autocut"),
    )
    fuzz.add_argument(
        "--falkor-password",
        default=os.environ.get("AUTOCUT_FALKOR_PASSWORD") or None,
    )
    fuzz.add_argument(
        "--neug-path",
        default=os.environ.get("AUTOCUT_NEUG_PATH", "./.neug_db"),
    )
    fuzz.add_argument(
        "--ladybug-path",
        default=os.environ.get("AUTOCUT_LADYBUG_PATH", "./.ladybug_db"),
    )
    fuzz.add_argument("--iterations", type=int, default=None,
                      help="Stop after this many (case x backend) iterations.")
    fuzz.add_argument("--minutes", type=float, default=None,
                      help="Stop after this many wall-clock minutes.")
    fuzz.add_argument("--forever", action="store_true",
                      help="Run until Ctrl-C; ignores --minutes/--iterations.")
    fuzz.add_argument("--master-seed", type=int, default=0)
    fuzz.add_argument("--seed-min", type=int, default=50)
    fuzz.add_argument("--seed-max", type=int, default=600)
    fuzz.add_argument("--block-min", type=int, default=2)
    fuzz.add_argument("--block-max", type=int, default=5)
    fuzz.add_argument("--strategies", default=_BALANCED_STRATEGY_CSV)
    fuzz.add_argument("--queries", default=_MULTI_CYPHER_QUERIES)
    fuzz.add_argument(
        "--corpus",
        default=os.environ.get("AUTOCUT_CORPUS", "./fuzz_corpus.sqlite"),
        help="Path to the persistent SQLite corpus (created on demand).",
    )
    fuzz.add_argument(
        "--bug-dir",
        default=os.environ.get("AUTOCUT_BUG_DIR", "./fuzz_bugs"),
        help="Directory where unique bug payloads are dumped as JSON.",
    )
    fuzz.add_argument(
        "--out",
        default=None,
        help=(
            "Run-output base dir. When set, defaults --corpus / --bug-dir / "
            "--kuzu-path / --log-file under <out>/{corpus.sqlite,bugs/,db/,run.log}. "
            "Any explicit per-flag value overrides the derived default."
        ),
    )
    fuzz.add_argument("--differential", action="store_true",
                      help="Also diff each non-NetworkX backend against an in-process NetworkX baseline.")
    fuzz.add_argument("--perf-threshold", default="2.0,500")
    fuzz.add_argument("--inline-triage", action="store_true",
                      help="After detecting a bug, replay it N times and only persist if it survives "
                           "(filters adapter_artifact / gone / flaky on the fly so the bug-dir is TP-only).")
    fuzz.add_argument("--triage-replays", type=int, default=2,
                      help="Number of inline-triage replays per detected bug (default 2).")
    fuzz.add_argument("--keep-flaky", action="store_true",
                      help="With --inline-triage, also persist bugs classified as flaky.")
    fuzz.add_argument("--quiet", action="store_true",
                      help="Only print summary lines, not per-iteration progress.")
    fuzz.add_argument("--log-file", default=None,
                      help="Append per-iteration and summary lines to this file "
                           "(in addition to stdout). Useful for long-running "
                           "campaigns where the console buffer would scroll away.")

    multi = sub.add_parser(
        "multi-fuzz",
        help="Unified multi-backend differential + metamorphic fuzz campaign. "
             "Each round samples 1-2 backends from a shared pool and compares "
             "their results with a single canonical row comparator.",
    )
    multi.add_argument(
        "--backends",
        default="networkx,kuzu,neo4j,memgraph",
        help="Comma-separated pool of available backends to sample from.",
    )
    multi.add_argument("--bolt-uri", default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"))
    multi.add_argument("--bolt-user", default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"))
    multi.add_argument("--bolt-password", default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"))
    # Memgraph defaults to its own Bolt endpoint on port 7688 with no auth.
    # CRITICAL: when neo4j and memgraph are both in the pool the two MUST
    # point at distinct servers — otherwise the "memgraph" backend silently
    # talks to Neo4j and every cross-backend diff becomes self-vs-self.
    multi.add_argument("--memgraph-uri", default=os.environ.get("AUTOCUT_MEMGRAPH_URI", "bolt://localhost:7688"))
    multi.add_argument("--memgraph-user", default=os.environ.get("AUTOCUT_MEMGRAPH_USER", ""))
    multi.add_argument("--memgraph-password", default=os.environ.get("AUTOCUT_MEMGRAPH_PASSWORD", ""))
    multi.add_argument("--kuzu-path", default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"))
    multi.add_argument("--falkor-host", default=os.environ.get("AUTOCUT_FALKOR_HOST", "localhost"))
    multi.add_argument("--falkor-port", type=int, default=int(os.environ.get("AUTOCUT_FALKOR_PORT", "6379")))
    multi.add_argument("--falkor-graph", default=os.environ.get("AUTOCUT_FALKOR_GRAPH", "autocut"))
    multi.add_argument("--falkor-password", default=os.environ.get("AUTOCUT_FALKOR_PASSWORD") or None)
    multi.add_argument("--neug-path", default=os.environ.get("AUTOCUT_NEUG_PATH", "./.neug_db"))
    multi.add_argument("--ladybug-path", default=os.environ.get("AUTOCUT_LADYBUG_PATH", "./.ladybug_db"))
    multi.add_argument("--per-round-min", type=int, default=1,
                       help="Minimum backends sampled per round (default 1).")
    multi.add_argument("--per-round-max", type=int, default=2,
                       help="Maximum backends sampled per round (default 2).")
    multi.add_argument("--iterations", type=int, default=None)
    multi.add_argument("--minutes", type=float, default=None)
    multi.add_argument("--forever", action="store_true")
    multi.add_argument("--master-seed", type=int, default=0)
    multi.add_argument("--seed-min", type=int, default=50)
    multi.add_argument("--seed-max", type=int, default=600)
    multi.add_argument("--block-min", type=int, default=2)
    multi.add_argument("--block-max", type=int, default=5)
    multi.add_argument("--strategies", default=_BALANCED_STRATEGY_CSV)
    multi.add_argument(
        "--queries",
        default=_MULTI_CYPHER_QUERIES,
    )
    multi.add_argument(
        "--query-suite",
        choices=["cypher", "path", "heavy", "gds", "all"],
        default="cypher",
        help=(
            "Named query suite. 'cypher' runs bounded non-path Cypher "
            "templates, 'path' isolates explosive variable-path templates, "
            "'heavy' runs backend-native complex Cypher templates, 'gds' runs "
            "graph-algorithm templates only, and 'all' appends path + heavy + "
            "GDS templates to the Cypher suite. Explicit --queries wins."
        ),
    )
    multi.add_argument("--corpus",
                       default=os.environ.get("AUTOCUT_CORPUS", "./fuzz_corpus_multi.sqlite"))
    multi.add_argument("--bug-dir",
                       default=os.environ.get("AUTOCUT_BUG_DIR", "./fuzz_bugs_multi"))
    multi.add_argument(
        "--out",
        default=None,
        help=(
            "Run-output base dir. When set, defaults --corpus / --bug-dir / "
            "--kuzu-path / --log-file under <out>/{corpus.sqlite,bugs/,db/,run.log}. "
            "Any explicit per-flag value overrides the derived default."
        ),
    )
    multi.add_argument("--triage-replays", type=int, default=2,
                       help="Replay each suspected bug N times; only persist if confirmed.")
    multi.add_argument("--keep-flaky", action=argparse.BooleanOptionalAction, default=False,
                       help="Keep flaky bugs as bug_kind 'flaky:<original>' (default: drop).")
    multi.add_argument("--quiet", action="store_true")
    multi.add_argument("--log-file", default=None)
    multi.add_argument(
        "--planner-diff-rate",
        type=float,
        default=0.0,
        help=(
            "Probability per round to run planner-differential mode: pick a "
            "single backend and execute the SAME query twice with two distinct "
            "hints from the hint pool, then diff the results. Any divergence is "
            "a guaranteed planner / optimizer bug because the result is "
            "hint-invariant by openCypher semantics. 0.0 disables (default), "
            "0.25 = ~one in four rounds."
        ),
    )
    multi.add_argument(
        "--round-timeout",
        type=float,
        default=90.0,
        help=(
            "Hard wall-clock timeout per round (seconds). Adapters have no "
            "per-query cancellation, so without this a pathological query can "
            "freeze the campaign indefinitely. On timeout the round is recorded "
            "as perf/noise, not as a correctness bug. Default 90s."
        ),
    )
    multi.add_argument(
        "--max-consecutive-hangs",
        type=int,
        default=1,
        help=(
            "Exit the process after N consecutive round timeouts (worker "
            "threads are leaked and cannot be cancelled, so an external "
            "supervisor must restart). Default 1 -- conservative because "
            "each leaked thread can hold the entire query result in RAM."
        ),
    )
    multi.add_argument(
        "--neo4j-create-index",
        action="store_true",
        help=(
            "After loading the graph into the Neo4j adapter, also CREATE INDEX "
            "IF NOT EXISTS FOR (n:Entity) ON (n.node_id). Indexed-vs-not is a "
            "known divergence source on Neo4j 5.x for pattern-comprehension "
            "queries."
        ),
    )
    multi.add_argument(
        "--adaptive-feedback",
        action="store_true",
        help=(
            "Use the adaptive seed priority queue to bias later rounds toward "
            "strategy/hint/block combinations that produced new coverage "
            "signatures earlier in the same run."
        ),
    )
    multi.add_argument(
        "--adaptive-rate",
        type=float,
        default=0.30,
        help="Probability of replacing a fresh case with an adaptive-feedback candidate.",
    )
    multi.add_argument(
        "--lossy-oracle",
        action="store_true",
        help=(
            "Run the GSlicer-style lossy partition oracle (single backend, "
            "bag-union / scalar-sum invariant with cut-edge accounting) "
            "for templates registered in LOSSY_ORACLE_TEMPLATES "
            "(path, var_path, triangle, two_hop_pairs, apr_two_hop, "
            "edge_count, bowtie_count). Suppresses cross-backend "
            "differential / subtractive / APR oracles for those templates."
        ),
    )
    multi.add_argument(
        "--noise-dir",
        default=None,
        help=(
            "Directory to dump transient/parser/unsupported/resource-limit "
            "failures and flaky lossy candidates. Defaults to "
            "<bug-dir>/../noise/."
        ),
    )
    multi.add_argument(
        "--review-dir",
        default=None,
        help=(
            "Directory to dump lossy candidates that nearly confirmed "
            "(passes >= 2 but below --replay-min) for human review. "
            "Defaults to <bug-dir>/../review/."
        ),
    )
    multi.add_argument(
        "--replay-attempts",
        type=int,
        default=3,
        help="Total lossy-oracle replay attempts per suspected violation "
             "(default 3, including the original observation).",
    )
    multi.add_argument(
        "--replay-min",
        type=int,
        default=3,
        help="Minimum confirmed votes (out of --replay-attempts) to promote "
             "a lossy violation from noise/flaky/ to bugs/.",
    )
    multi.add_argument(
        "--template-timeout-strikes",
        type=int,
        default=3,
        help="Ban a template after this many round-timeout strikes. Default 3.",
    )
    multi.add_argument(
        "--value-profile",
        choices=["classic", "rich"],
        default="classic",
        help="Graph property value profile. 'rich' adds sparse properties and boundary values.",
    )
    multi.add_argument(
        "--small-case-rate",
        type=float,
        default=0.0,
        help="Probability of forcing a generated case into the 3..12 node bucket.",
    )

    coverage = sub.add_parser(
        "coverage",
        help="Summarize query/backend/oracle coverage from a fuzz corpus.",
    )
    coverage.add_argument(
        "--corpus",
        default=os.environ.get("AUTOCUT_CORPUS", "./fuzz_corpus_multi.sqlite"),
    )
    coverage.add_argument("--json", action="store_true")
    coverage.add_argument("--top", type=int, default=20)

    discover = sub.add_parser(
        "discover-oracles",
        help="Mine reviewable graph-cutting oracle candidates from full/block samples.",
    )
    discover.add_argument(
        "--backend",
        choices=["networkx", "neo4j", "memgraph", "kuzu", "falkordb", "neug", "ladybug"],
        default="networkx",
    )
    discover.add_argument("--bolt-uri", default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"))
    discover.add_argument("--bolt-user", default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"))
    discover.add_argument("--bolt-password", default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"))
    discover.add_argument("--memgraph-uri", default=os.environ.get("AUTOCUT_MEMGRAPH_URI", "bolt://localhost:7688"))
    discover.add_argument("--memgraph-user", default=os.environ.get("AUTOCUT_MEMGRAPH_USER", ""))
    discover.add_argument("--memgraph-password", default=os.environ.get("AUTOCUT_MEMGRAPH_PASSWORD", ""))
    discover.add_argument("--kuzu-path", default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"))
    discover.add_argument("--falkor-host", default=os.environ.get("AUTOCUT_FALKOR_HOST", "localhost"))
    discover.add_argument("--falkor-port", type=int, default=int(os.environ.get("AUTOCUT_FALKOR_PORT", "6379")))
    discover.add_argument("--falkor-graph", default=os.environ.get("AUTOCUT_FALKOR_GRAPH", "autocut"))
    discover.add_argument("--falkor-password", default=os.environ.get("AUTOCUT_FALKOR_PASSWORD") or None)
    discover.add_argument("--neug-path", default=os.environ.get("AUTOCUT_NEUG_PATH", "./.neug_db"))
    discover.add_argument("--ladybug-path", default=os.environ.get("AUTOCUT_LADYBUG_PATH", "./.ladybug_db"))
    discover.add_argument("--queries", default=f"{GENERATED_CYPHER_QUERY},path,aggregate")
    discover.add_argument("--samples", type=int, default=50)
    discover.add_argument("--master-seed", type=int, default=0)
    discover.add_argument("--seed-min", type=int, default=6)
    discover.add_argument("--seed-max", type=int, default=80)
    discover.add_argument("--strategies", default=_BALANCED_STRATEGY_CSV)
    discover.add_argument("--out", default="review/discovered_oracles.json")

    stateful = sub.add_parser(
        "stateful-fuzz",
        help="Run a stateful fuzz lane with safe node property/label/index mutations.",
    )
    stateful.add_argument("--backends", default="networkx")
    stateful.add_argument("--bolt-uri", default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"))
    stateful.add_argument("--bolt-user", default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"))
    stateful.add_argument("--bolt-password", default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"))
    stateful.add_argument("--memgraph-uri", default=os.environ.get("AUTOCUT_MEMGRAPH_URI", "bolt://localhost:7688"))
    stateful.add_argument("--memgraph-user", default=os.environ.get("AUTOCUT_MEMGRAPH_USER", ""))
    stateful.add_argument("--memgraph-password", default=os.environ.get("AUTOCUT_MEMGRAPH_PASSWORD", ""))
    stateful.add_argument("--kuzu-path", default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"))
    stateful.add_argument(
        "--queries",
        default=f"{GENERATED_CYPHER_QUERY},aggregate,label_filter,property_filter",
    )
    stateful.add_argument("--iterations", type=int, default=100)
    stateful.add_argument("--master-seed", type=int, default=0)
    stateful.add_argument("--seed-min", type=int, default=6)
    stateful.add_argument("--seed-max", type=int, default=80)
    stateful.add_argument("--strategies", default="k-way")
    stateful.add_argument("--out", default="runs/stateful")

    triage = sub.add_parser(
        "triage",
        help="Replay & shrink stored bugs to filter false positives and produce minimal repros.",
    )
    triage.add_argument("--bug-dir", required=True,
                        help="Directory of bug JSON payloads (the --bug-dir from a fuzz run).")
    triage.add_argument("--backend", required=True,
                        choices=["networkx", "neo4j", "memgraph", "kuzu"])
    triage.add_argument("--bolt-uri", default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"))
    triage.add_argument("--bolt-user", default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"))
    triage.add_argument("--bolt-password", default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"))
    triage.add_argument("--kuzu-path", default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"))
    triage.add_argument("--replays", type=int, default=5,
                        help="How many times to re-execute each case.")
    triage.add_argument("--no-shrink", action="store_true",
                        help="Skip the DDmin graph shrinker (faster).")
    triage.add_argument("--shrink-iters", type=int, default=60)
    triage.add_argument("--signature", default=None,
                        help="Only triage the bug with this signature (substring match).")
    triage.add_argument("--report-dir", default=None,
                        help="Where to write triage JSON reports (default: <bug-dir>/triage).")
    triage.add_argument("--perf-threshold", default="2.0,500")

    backfill = sub.add_parser(
        "backfill-repro",
        help="Inject a `reproduction` block (CREATE cypher + query + partition) into legacy bug JSONs.",
    )
    backfill.add_argument("--bug-dir", required=True,
                          help="Directory of bug JSON payloads to backfill in place.")
    backfill.add_argument("--dry-run", action="store_true",
                          help="Report what would be backfilled without writing files.")
    backfill.add_argument("--force", action="store_true",
                          help="Rebuild reproduction even if one already exists.")

    plan = sub.add_parser(
        "plan-equivalence-fuzz",
        help="Phase 3-a plan-equivalence oracle: per-backend per-round "
             "Cypher rewrite-rule bag equality check.",
    )
    plan.add_argument("--backends", default="neo4j,kuzu,falkordb,memgraph")
    plan.add_argument("--bolt-uri", default=os.environ.get("AUTOCUT_BOLT_URI", "bolt://localhost:7687"))
    plan.add_argument("--bolt-user", default=os.environ.get("AUTOCUT_BOLT_USER", "neo4j"))
    plan.add_argument("--bolt-password", default=os.environ.get("AUTOCUT_BOLT_PASSWORD", "neo4j"))
    plan.add_argument("--memgraph-uri", default=os.environ.get("AUTOCUT_MEMGRAPH_URI", "bolt://localhost:7688"))
    plan.add_argument("--memgraph-user", default=os.environ.get("AUTOCUT_MEMGRAPH_USER", ""))
    plan.add_argument("--memgraph-password", default=os.environ.get("AUTOCUT_MEMGRAPH_PASSWORD", ""))
    plan.add_argument("--kuzu-path", default=os.environ.get("AUTOCUT_KUZU_PATH", "./.kuzu_db"))
    plan.add_argument("--falkor-host", default=os.environ.get("AUTOCUT_FALKOR_HOST", "localhost"))
    plan.add_argument("--falkor-port", type=int, default=int(os.environ.get("AUTOCUT_FALKOR_PORT", "6379")))
    plan.add_argument("--falkor-graph", default=os.environ.get("AUTOCUT_FALKOR_GRAPH", "autocut"))
    plan.add_argument("--falkor-password", default=os.environ.get("AUTOCUT_FALKOR_PASSWORD") or None)
    plan.add_argument("--neug-path", default=os.environ.get("AUTOCUT_NEUG_PATH", "./.neug_db"))
    plan.add_argument("--ladybug-path", default=os.environ.get("AUTOCUT_LADYBUG_PATH", "./.ladybug_db"))
    plan.add_argument("--bug-dir", default=None)
    plan.add_argument("--noise-dir", default=None)
    plan.add_argument("--iterations", type=int, default=None)
    plan.add_argument("--minutes", type=float, default=None)
    plan.add_argument("--forever", action="store_true")
    plan.add_argument("--master-seed", type=int, default=0)
    plan.add_argument("--seed-min", type=int, default=6)
    plan.add_argument("--seed-max", type=int, default=80)
    plan.add_argument("--log-file", default=None)
    plan.add_argument("--quiet", action="store_true")

    return parser


def _make_seed_graph(seed: str, size: int) -> PropertyGraph:
    if seed == "default":
        return SeedGraphGenerator().generate()

    graph = PropertyGraph()
    if seed == "chain":
        for index in range(size):
            graph.add_node(f"n{index}", labels=("Entity",), properties={})
        for index in range(size - 1):
            graph.add_edge(f"n{index}", f"n{index + 1}", "REL", properties={})
        return graph

    if seed == "power-law":
        import networkx as nx

        nx_graph = nx.barabasi_albert_graph(size, max(1, size // 4), seed=0)
        for node_id in nx_graph.nodes:
            graph.add_node(f"n{node_id}", labels=("Entity",), properties={})
        for source, target in nx_graph.edges:
            graph.add_edge(f"n{source}", f"n{target}", "REL", properties={})
        return graph

    raise ValueError(f"Unknown seed type: {seed!r}")


def _annotate_subgraph_id(graph: PropertyGraph) -> int:
    """Tag every node with subgraph_id = its insertion order (0..N-1).

    Sub-graphs cloned from this graph keep the same node properties so the
    builder's `subgraph_id` range predicate works against any block.
    """
    last = -1
    for index, node_id in enumerate(graph.nodes):
        graph.nodes[node_id].properties["subgraph_id"] = index
        last = index
    return last


def _select_partitioner(strategy: str, blocks: int, *, num_nodes: int | None = None) -> GraphPartitioner:
    return _select_partitioner_factory(strategy, blocks, num_nodes=num_nodes)


def _build_query(
    builder: CypherQueryBuilder,
    query_type: str,
    subgraph_range: SubgraphRange,
    hint: str | None,
) -> CypherQuery:
    if query_type == "path":
        return builder.build_multi_hop_path_query(subgraph_range, optimizer_hint=hint)
    if query_type == "triangle":
        return builder.build_triangle_pattern_query(subgraph_range, optimizer_hint=hint)
    if query_type == "aggregate":
        return builder.build_aggregate_query(subgraph_range, optimizer_hint=hint)
    raise ValueError(f"Unknown query type: {query_type!r}")


def _make_adapter(args: argparse.Namespace) -> GraphAdapter:
    if args.backend == "networkx":
        return NetworkXAdapter()
    if args.backend in {"neo4j", "memgraph"}:
        from autocutting.adapters import Neo4jAdapter

        return Neo4jAdapter(
            uri=args.bolt_uri,
            username=args.bolt_user,
            password=args.bolt_password,
        )
    if args.backend == "kuzu":
        from autocutting.adapters import KuzuAdapter

        return KuzuAdapter(args.kuzu_path)
    raise ValueError(f"Unknown backend: {args.backend!r}")


def _maybe_inject_bug(block_rows: list[list[Any]]) -> bool:
    for rows in reversed(block_rows):
        if rows:
            del rows[0]
            return True
    return False


def _parse_perf_threshold(spec: str) -> tuple[float, float]:
    factor_str, slack_str = spec.split(",", 1)
    return float(factor_str), float(slack_str)


def _csv_values(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _apply_query_suite(args: argparse.Namespace) -> None:
    suite = getattr(args, "query_suite", "cypher")
    queries = getattr(args, "queries", _MULTI_CYPHER_QUERIES)
    if queries != _MULTI_CYPHER_QUERIES:
        return
    if suite == "gds":
        args.queries = _GDS_QUERIES
    elif suite == "path":
        args.queries = _PATH_CYPHER_QUERIES
    elif suite == "heavy":
        args.queries = _HEAVY_CYPHER_QUERIES
    elif suite == "all":
        args.queries = (
            f"{_MULTI_CYPHER_QUERIES},{_PATH_CYPHER_QUERIES},"
            f"{_HEAVY_CYPHER_QUERIES},{_GDS_QUERIES}"
        )


def _enforce_multi_fuzz_backend_floor(args: argparse.Namespace) -> None:
    queries = [
        query.strip()
        for query in getattr(args, "queries", "").split(",")
        if query.strip()
    ]
    from autocutting.fuzz.multi_registry import LOSSY_ORACLE_TEMPLATES
    lossy_on = bool(getattr(args, "lossy_oracle", False))
    needs_cross_backend = any(
        QUERY_ORACLE_MODE.get(query, "differential") == "differential"
        and query not in SUBTRACTIVE_REDUCERS
        # When --lossy-oracle is on, lossy-eligible templates run per-backend
        # independently and do NOT need a 2-backend floor.
        and not (lossy_on and query in LOSSY_ORACLE_TEMPLATES)
        for query in queries
    )
    if not needs_cross_backend:
        return
    args.per_round_min = max(int(args.per_round_min), 2)
    args.per_round_max = max(int(args.per_round_max), args.per_round_min)


def _apply_out_dir(args: argparse.Namespace, *, corpus_name: str = "corpus.sqlite") -> None:
    """If ``--out <dir>`` was given, derive default output paths under it.

    Only flags still equal to their argparse default are derived. Anything
    the user passed explicitly on the command line wins.
    """
    out = getattr(args, "out", None)
    if not out:
        return
    base = Path(out)
    base.mkdir(parents=True, exist_ok=True)
    (base / "bugs").mkdir(exist_ok=True)
    (base / "db").mkdir(exist_ok=True)

    derivations = {
        "corpus": str(base / corpus_name),
        "bug_dir": str(base / "bugs"),
        "kuzu_path": str(base / "db" / "kuzu"),
        "log_file": str(base / "run.log"),
        "review_dir": str(base / "review"),
    }
    # Only override defaults: detect by comparing to the argparse default
    # (which we know matches the AUTOCUT_* env defaults / hard-coded paths
    # the parser sets above).
    default_markers = {
        "corpus": ("./fuzz_corpus.sqlite", "./fuzz_corpus_multi.sqlite"),
        "bug_dir": ("./fuzz_bugs", "./fuzz_bugs_multi"),
        "kuzu_path": ("./.kuzu_db",),
        "log_file": (None,),
        "review_dir": (None,),
    }
    for attr, derived in derivations.items():
        current = getattr(args, attr, None)
        if current in default_markers.get(attr, ()):
            setattr(args, attr, derived)



def _normalize_row(row: Any) -> Any:
    """Best-effort conversion of backend-specific Record objects to plain dicts."""
    if hasattr(row, "data") and callable(row.data):
        try:
            return row.data()
        except TypeError:
            pass
    if hasattr(row, "keys") and callable(row.keys) and not isinstance(row, dict):
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:
            pass
    return row


def _run_detect(args: argparse.Namespace) -> int:
    seed_graph = _make_seed_graph(args.seed, args.seed_size)
    if args.isomorphic_mutate:
        seed_graph = NodeRelabelMutator(prefix="iso").mutate(seed_graph)
    max_subgraph_id = _annotate_subgraph_id(seed_graph)

    partitioner = _select_partitioner(args.strategy, args.blocks, num_nodes=len(seed_graph.nodes))
    partition = partitioner.partition(seed_graph)
    partition.assert_node_disjoint()

    from autocutting.graph_profiler import GraphFeatureProbe, GraphProfile

    if GraphFeatureProbe is None:
        profile = GraphProfile(
            num_nodes=len(seed_graph.nodes),
            num_edges=len(seed_graph.edges),
        )
    else:
        profile = GraphFeatureProbe().analyze(seed_graph)

    builder = CypherQueryBuilder()
    subgraph_range = SubgraphRange(start=0, end=max(max_subgraph_id, 0))
    cypher_query = _build_query(builder, args.query, subgraph_range, args.hint or None)

    adapter = _make_adapter(args)
    executor = QueryExecutor(adapter)
    try:
        execution = executor.execute(cypher_query, partition)
    finally:
        adapter.close()

    full_rows = [_normalize_row(row) for row in execution.full.rows]
    block_rows = [
        [_normalize_row(row) for row in execution.blocks[block.block_id].rows]
        for block in partition.blocks
    ]
    block_times = [execution.blocks[block.block_id].elapsed_ms for block in partition.blocks]
    cutting_pairs = [(edge.source, edge.target) for edge in partition.cutting_edges]

    injected = False
    if args.inject_bug:
        injected = _maybe_inject_bug(block_rows)

    subtractive = SubtractiveOracle()
    oracle_violation: OracleViolation | None = None
    try:
        if len(block_rows) >= 2:
            subtractive.verify_k_way(
                full_rows,
                block_rows,
                cutting_pairs,
                query_type=args.query,
            )
        elif block_rows:
            subtractive.verify(
                full_rows, block_rows[0], [], cutting_pairs, query_type=args.query
            )
    except OracleViolation as exc:
        oracle_violation = exc

    perf_factor, perf_slack = _parse_perf_threshold(args.perf_threshold)
    perf_oracle = PerformanceOracle(threshold_factor=perf_factor, slack_ms=perf_slack)
    perf_violation: PerformanceViolation | None = None
    try:
        perf_oracle.verify(execution.full.elapsed_ms, block_times)
    except PerformanceViolation as exc:
        perf_violation = exc

    differential_report: list[dict[str, Any]] = []
    if args.differential:
        baseline = NetworkXAdapter()
        try:
            runner = DifferentialRunner(
                {args.backend: adapter, "networkx-baseline": baseline}
            )
            results = runner.run_full_graph(
                seed_graph, cypher_query.text, cypher_query.parameters
            )
            normalized = {
                name: [_normalize_row(row) for row in rows]
                for name, rows in results.items()
            }
            for disc in runner.diff_results(normalized, query_type=args.query):
                differential_report.append(
                    {
                        "backend_a": disc.backend_a,
                        "backend_b": disc.backend_b,
                        "only_in_a": [str(item) for item in disc.only_in_a],
                        "only_in_b": [str(item) for item in disc.only_in_b],
                    }
                )
        finally:
            baseline.close()

    AdaptiveSeedMutator().register_observation(
        cutting_strategy=args.strategy,
        optimizer_hint=args.hint or "default",
        cutting_parameters={"blocks": len(partition.blocks)},
        new_feature_signatures=[
            f"sig:{edge.source}->{edge.target}" for edge in partition.cutting_edges
        ]
        or ["sig:none"],
    )

    bug_found = (
        oracle_violation is not None
        or perf_violation is not None
        or bool(differential_report)
    )

    full_report = {
        "command": "detect",
        "backend": args.backend,
        "seed": args.seed,
        "strategy": args.strategy,
        "query_type": args.query,
        "block_count": len(partition.blocks),
        "block_sizes": [len(block.node_ids) for block in partition.blocks],
        "cut_edges": [
            {"source": edge.source, "target": edge.target, "type": edge.edge_type}
            for edge in partition.cutting_edges
        ],
        "profile": {
            "num_nodes": profile.num_nodes,
            "num_edges": profile.num_edges,
            "hub_nodes": profile.hub_nodes,
            "bridge_edges": [list(edge) for edge in profile.bridge_edges],
            "average_clustering": profile.average_clustering,
        },
        "timings_ms": {
            "full": execution.full.elapsed_ms,
            "blocks": block_times,
        },
        "row_counts": {
            "full": len(full_rows),
            "blocks": [len(rows) for rows in block_rows],
        },
        "injected_bug": injected,
        "differential_discrepancies": differential_report,
        "oracle_violation": None
        if oracle_violation is None
        else {
            "query_type": oracle_violation.query_type,
            "missing_results": [str(item) for item in oracle_violation.missing_results],
            "unexpected_results": [
                str(item) for item in oracle_violation.unexpected_results
            ],
            "cutting_edges": [list(edge) for edge in oracle_violation.cutting_edges],
        },
        "performance_violation": None
        if perf_violation is None
        else str(perf_violation),
        "bug_found": bug_found,
    }

    if args.json:
        print(json.dumps(full_report, indent=2, ensure_ascii=False, default=str))
    else:
        _print_human_report(full_report)

    return 1 if bug_found else 0


def _print_human_report(report: dict[str, Any]) -> None:
    print(
        f"[autocutting] backend={report['backend']} strategy={report['strategy']} "
        f"query={report['query_type']} seed={report['seed']} "
        f"blocks={report['block_count']} sizes={report['block_sizes']}"
    )
    print(
        f"[autocutting] rows: full={report['row_counts']['full']} "
        f"blocks={report['row_counts']['blocks']}"
    )
    print(
        f"[autocutting] timings_ms: full={report['timings_ms']['full']:.2f} "
        f"blocks={[f'{t:.2f}' for t in report['timings_ms']['blocks']]}"
    )
    if report["injected_bug"]:
        print("[autocutting] bug injection enabled")
    if report["oracle_violation"]:
        print("[autocutting] OracleViolation:")
        print(json.dumps(report["oracle_violation"], indent=2, ensure_ascii=False))
    else:
        print("[autocutting] subtractive oracle: OK")
    if report["performance_violation"]:
        print("[autocutting] PerformanceViolation:", report["performance_violation"])
    if report["differential_discrepancies"]:
        print("[autocutting] differential discrepancies:")
        print(json.dumps(report["differential_discrepancies"], indent=2, ensure_ascii=False))
    print(
        "[autocutting] result: "
        + ("BUG FOUND" if report["bug_found"] else "no bug detected")
    )


def _run_fuzz(args: argparse.Namespace) -> int:
    _apply_out_dir(args, corpus_name="corpus.sqlite")
    backends = [name.strip() for name in args.backends.split(",") if name.strip()]
    if not backends:
        print("[autocutting] --backends produced no backends", file=sys.stderr)
        return 2
    factories = make_default_factories(
        backends,
        bolt_uri=args.bolt_uri,
        bolt_user=args.bolt_user,
        bolt_password=args.bolt_password,
        kuzu_path=args.kuzu_path,
        falkor_host=args.falkor_host,
        falkor_port=args.falkor_port,
        falkor_graph=args.falkor_graph,
        falkor_password=args.falkor_password,
        neug_path=args.neug_path,
        ladybug_path=args.ladybug_path,
    )
    randomizer = FuzzRandomizer(
        master_seed=args.master_seed,
        seed_size_range=(args.seed_min, args.seed_max),
        block_range=(args.block_min, args.block_max),
        strategies=tuple(s.strip() for s in args.strategies.split(",") if s.strip()),
        queries=tuple(q.strip() for q in args.queries.split(",") if q.strip()),
    )
    corpus = FuzzCorpus(args.corpus)
    perf_factor, perf_slack = _parse_perf_threshold(args.perf_threshold)

    quiet = args.quiet

    log_fp = None
    if args.log_file:
        log_path = Path(args.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Line-buffered append so a `tail -f` works mid-run and a Ctrl-C
        # never loses already-flushed iterations.
        log_fp = open(log_path, "a", buffering=1, encoding="utf-8")
        log_fp.write(
            f"\n[fuzz] log opened pid={os.getpid()} "
            f"start={time.strftime('%Y-%m-%dT%H:%M:%S')} "
            f"backends={','.join(backends)} master_seed={args.master_seed} "
            f"differential={args.differential} inline_triage={args.inline_triage}\n"
        )

    def _emit(line: str) -> None:
        print(line)
        if log_fp is not None:
            log_fp.write(line + "\n")

    def progress(iteration, report) -> None:
        if quiet:
            return
        marker = "OK " if iteration.bug_kind is None else (
            "NEW" if iteration.new_bug else "DUP"
        )
        bug_label = iteration.bug_kind or "-"
        sig = (iteration.bug_signature or "")[:10]
        _emit(
            f"[fuzz] iter={report.iterations:>5} {marker} {iteration.backend:<10} "
            f"strat={iteration.case.strategy:<6} q={iteration.case.query:<9} "
            f"topo={iteration.case.topology:<18} n={iteration.case.seed_size:<3} "
            f"rows={iteration.full_rows:<4} ms={iteration.elapsed_ms_full:7.2f} "
            f"bug={bug_label} sig={sig}"
        )

    campaign = FuzzCampaign(
        adapter_factories=factories,
        corpus=corpus,
        randomizer=randomizer,
        differential=args.differential,
        perf_threshold=(perf_factor, perf_slack),
        bug_dump_dir=args.bug_dir,
        on_progress=progress,
        inline_triage=args.inline_triage,
        triage_replays=args.triage_replays,
        triage_keep_flaky=args.keep_flaky,
    )

    max_seconds: float | None
    max_iter: int | None
    if args.forever:
        max_seconds = None
        max_iter = None
    else:
        max_seconds = args.minutes * 60.0 if args.minutes is not None else None
        max_iter = args.iterations

    try:
        report = campaign.run(
            max_iterations=max_iter,
            max_seconds=max_seconds,
        )
    finally:
        corpus.close()

    _emit(
        f"[fuzz] done iterations={report.iterations} "
        f"bugs_total={report.bug_iterations} new={report.new_bugs} "
        f"dup={report.duplicate_bugs} errors={report.errors} "
        f"elapsed={report.elapsed_seconds:.1f}s"
    )
    if args.inline_triage:
        _emit(
            f"[fuzz] inline-triage: suppressed_fp={report.suppressed_false_positives} "
            f"suppressed_flaky={report.suppressed_flaky} triage_errors={report.triage_errors}"
        )
    if report.bug_signatures:
        _emit("[fuzz] new bug signatures:")
        for sig in report.bug_signatures:
            _emit(f"  - {sig}")
    if log_fp is not None:
        log_fp.close()
    return 1 if report.bug_iterations else 0


def _run_multi_fuzz(args: argparse.Namespace) -> int:
    _apply_out_dir(args, corpus_name="corpus.sqlite")
    _apply_query_suite(args)
    _enforce_multi_fuzz_backend_floor(args)
    backends = [name.strip() for name in args.backends.split(",") if name.strip()]
    if not backends:
        print("[autocutting] --backends produced no backends", file=sys.stderr)
        return 2
    # ------------------------------------------------------------------
    # Persistent master-seed checkpoint. The supervisor restart loop
    # otherwise re-rolls the exact same N cases on every relaunch (the
    # randomizer is seed-deterministic), so coverage stalls and we keep
    # tripping the same poison case at iter 0. Read+advance+write a
    # tiny file next to the corpus so each new process picks a fresh
    # seed, while the operator's --master-seed sets the *baseline*.
    corpus_dir = Path(args.corpus).resolve().parent
    corpus_dir.mkdir(parents=True, exist_ok=True)
    seed_ckpt = corpus_dir / ".master_seed"
    base_seed = int(args.master_seed)
    try:
        if seed_ckpt.exists():
            advanced = int(seed_ckpt.read_text(encoding="utf-8").strip()) + 1
        else:
            advanced = base_seed
        seed_ckpt.write_text(str(advanced), encoding="utf-8")
        args.master_seed = advanced
    except Exception:
        pass  # Fall back to whatever args.master_seed already had.
    template_ban_path = corpus_dir / ".banned_templates.json"
    # ------------------------------------------------------------------
    factories = make_default_factories(
        backends,
        bolt_uri=args.bolt_uri,
        bolt_user=args.bolt_user,
        bolt_password=args.bolt_password,
        memgraph_uri=args.memgraph_uri,
        memgraph_user=args.memgraph_user,
        memgraph_password=args.memgraph_password,
        kuzu_path=args.kuzu_path,
        falkor_host=args.falkor_host,
        falkor_port=args.falkor_port,
        falkor_graph=args.falkor_graph,
        falkor_password=args.falkor_password,
        neug_path=args.neug_path,
        ladybug_path=args.ladybug_path,
    )
    randomizer = FuzzRandomizer(
        master_seed=args.master_seed,
        seed_size_range=(args.seed_min, args.seed_max),
        block_range=(args.block_min, args.block_max),
        strategies=tuple(s.strip() for s in args.strategies.split(",") if s.strip()),
        queries=tuple(q.strip() for q in args.queries.split(",") if q.strip()),
        value_profile=args.value_profile,
        small_case_rate=args.small_case_rate,
    )
    corpus = FuzzCorpus(args.corpus)

    log_fp = None
    if args.log_file:
        log_path = Path(args.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fp = open(log_path, "a", buffering=1, encoding="utf-8")
        log_fp.write(
            f"\n[multi-fuzz] log opened pid={os.getpid()} "
            f"start={time.strftime('%Y-%m-%dT%H:%M:%S')} "
            f"pool={','.join(backends)} per_round={args.per_round_min}-{args.per_round_max} "
            f"master_seed={args.master_seed} query_suite={args.query_suite} "
            f"queries={args.queries} value_profile={args.value_profile} "
            f"small_case_rate={args.small_case_rate} "
            f"adaptive_rate={args.adaptive_rate} "
            f"template_timeout_strikes={args.template_timeout_strikes}\n"
        )

    def _emit(line: str) -> None:
        print(line)
        if log_fp is not None:
            log_fp.write(line + "\n")

    def progress(iteration, report) -> None:
        if args.quiet:
            return
        marker = _multi_fuzz_marker(
            bug_kind=iteration.bug_kind,
            new_bug=iteration.new_bug,
            error=iteration.error,
        )
        bug_label = iteration.bug_kind or "-"
        sig = (iteration.bug_signature or "")[:10]
        parts = "+".join(iteration.participants)
        backend_errors = getattr(iteration, "backend_errors", {})
        rows_summary = _multi_fuzz_rows_summary(
            list(iteration.participants), iteration.full_rows, backend_errors
        )
        failure_summary = _multi_fuzz_failure_summary(
            iteration.error, backend_errors
        )
        _emit(
            f"[multi-fuzz] iter={report.iterations:>5} {marker} "
            f"backends={parts:<32} strat={iteration.case.strategy:<6} "
            f"q={iteration.case.query:<9} topo={iteration.case.topology:<18} "
            f"n={iteration.case.seed_size:<3} rows={rows_summary} "
            f"bug={bug_label} sig={sig}{failure_summary}"
        )

    campaign = MultiBackendCampaign(
        adapter_factories=factories,
        corpus=corpus,
        randomizer=randomizer,
        per_round_min=args.per_round_min,
        per_round_max=args.per_round_max,
        bug_dump_dir=args.bug_dir,
        triage_replays=args.triage_replays,
        keep_flaky=args.keep_flaky,
        on_progress=progress,
        planner_diff_rate=args.planner_diff_rate,
        round_timeout_s=args.round_timeout,
        max_consecutive_hangs=args.max_consecutive_hangs,
        template_ban_path=template_ban_path,
        template_timeout_strikes=args.template_timeout_strikes,
        adaptive_feedback=args.adaptive_feedback,
        adaptive_rate=args.adaptive_rate,
        use_lossy_partition_oracle=args.lossy_oracle,
        noise_dump_dir=args.noise_dir,
        review_dump_dir=args.review_dir,
        lossy_replay_attempts=args.replay_attempts,
        lossy_replay_min=args.replay_min,
    )

    if args.forever:
        max_seconds = None
        max_iter = None
    else:
        max_seconds = args.minutes * 60.0 if args.minutes is not None else None
        max_iter = args.iterations

    try:
        report = campaign.run(max_iterations=max_iter, max_seconds=max_seconds)
    finally:
        corpus.close()

    _emit(
        f"[multi-fuzz] done iterations={report.iterations} "
        f"bugs_total={report.bug_iterations} new={report.new_bugs} "
        f"dup={report.duplicate_bugs} errors={report.errors} "
        f"suppressed_flaky={report.suppressed_flaky} "
        f"suppressed_oracle={report.suppressed_oracle} "
        f"elapsed={report.elapsed_seconds:.1f}s"
    )
    if report.bug_signatures:
        _emit("[multi-fuzz] new bug signatures:")
        for sig in report.bug_signatures:
            _emit(f"  - {sig}")
    if log_fp is not None:
        log_fp.close()
    return 1 if report.bug_iterations else 0


def _run_triage(args: argparse.Namespace) -> int:
    bug_dir = Path(args.bug_dir)
    if not bug_dir.exists():
        print(f"[triage] bug dir {bug_dir} does not exist", file=sys.stderr)
        return 2
    report_dir = Path(args.report_dir) if args.report_dir else bug_dir / "triage"
    report_dir.mkdir(parents=True, exist_ok=True)

    factories = make_default_factories(
        [args.backend],
        bolt_uri=args.bolt_uri,
        bolt_user=args.bolt_user,
        bolt_password=args.bolt_password,
        kuzu_path=args.kuzu_path,
    )
    factory = factories[args.backend]
    perf_factor, perf_slack = _parse_perf_threshold(args.perf_threshold)

    counts: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    for bug_file in sorted(bug_dir.glob("*.json")):
        signature = bug_file.stem
        if args.signature and args.signature not in signature:
            continue
        try:
            payload = json.loads(bug_file.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[triage] skip {signature}: {exc}", file=sys.stderr)
            continue

        bug_kind = _infer_bug_kind(payload)
        if bug_kind is None:
            print(f"[triage] {signature[:10]} unknown bug kind, skipping")
            continue
        if bug_kind == "exception":
            counts["exception_skipped"] = counts.get("exception_skipped", 0) + 1
            continue

        report = triage_bug(
            bug_payload=payload,
            bug_kind=bug_kind,
            bug_signature=signature,
            backend_name=args.backend,
            adapter_factory=factory,
            replays=args.replays,
            perf_threshold=(perf_factor, perf_slack),
            shrink=not args.no_shrink,
            shrink_max_iters=args.shrink_iters,
        )

        cls = report.classification.value
        counts[cls] = counts.get(cls, 0) + 1
        rows.append(
            {
                "signature": signature,
                "bug_kind": bug_kind,
                "classification": cls,
                "raw_hits": f"{report.raw_hits}/{report.replays}",
                "canonical_hits": f"{report.canonical_hits}/{report.replays}",
                "min_nodes": report.minimal_node_count,
            }
        )
        out_payload = {
            "signature": signature,
            "bug_kind": bug_kind,
            "backend": report.backend,
            "replays": report.replays,
            "raw_hits": report.raw_hits,
            "canonical_hits": report.canonical_hits,
            "classification": cls,
            "notes": report.notes,
            "case": report.case,
            "minimal_node_count": report.minimal_node_count,
            "minimal_graph": _serialize_graph(report.minimal_graph),
            "replay_outcomes": [
                {
                    "raw_bug_fired": o.raw_bug_fired,
                    "canonical_bug_fired": o.canonical_bug_fired,
                    "error": o.error,
                    "canonical_only_in_a_count": len(o.canonical_only_in_a),
                    "canonical_only_in_b_count": len(o.canonical_only_in_b),
                }
                for o in report.outcomes
            ],
        }
        (report_dir / f"{signature}.triage.json").write_text(
            json.dumps(out_payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        marker = {
            "confirmed": "[!]",
            "flaky": "[~]",
            "adapter_artifact": "[fp]",
            "gone": "[--]",
            "oracle_internal_error": "[?]",
        }.get(cls, "[ ]")
        print(
            f"{marker} {signature[:10]} kind={bug_kind:<20} cls={cls:<22} "
            f"raw={report.raw_hits}/{report.replays} "
            f"canon={report.canonical_hits}/{report.replays} "
            f"minN={report.minimal_node_count}"
        )

    print("[triage] summary:")
    for k in sorted(counts):
        print(f"  {k}: {counts[k]}")
    print(f"[triage] reports written to {report_dir}")
    return 0


def _run_coverage(args: argparse.Namespace) -> int:
    try:
        report = build_coverage_report(args.corpus)
    except FileNotFoundError as exc:
        print(f"[coverage] {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False, default=str))
    else:
        print(report.to_text(top=args.top))
    return 0


def _run_discover_oracles(args: argparse.Namespace) -> int:
    from autocutting.differential.oracle_discovery import OracleDiscoveryRunner

    factories = make_default_factories(
        [args.backend],
        bolt_uri=args.bolt_uri,
        bolt_user=args.bolt_user,
        bolt_password=args.bolt_password,
        memgraph_uri=args.memgraph_uri,
        memgraph_user=args.memgraph_user,
        memgraph_password=args.memgraph_password,
        kuzu_path=args.kuzu_path,
        falkor_host=args.falkor_host,
        falkor_port=args.falkor_port,
        falkor_graph=args.falkor_graph,
        falkor_password=args.falkor_password,
        neug_path=args.neug_path,
        ladybug_path=args.ladybug_path,
    )
    runner = OracleDiscoveryRunner(
        adapter_factory=factories[args.backend],
        backend=args.backend,
        queries=_csv_values(args.queries),
        strategies=_csv_values(args.strategies),
        samples=args.samples,
        master_seed=args.master_seed,
        seed_min=args.seed_min,
        seed_max=args.seed_max,
        out=args.out,
    )
    report = runner.run()
    print(
        f"[discover-oracles] wrote {len(report['candidates'])} candidates "
        f"from {report['samples_evaluated']}/{report['samples_attempted']} samples "
        f"to {args.out}"
    )
    if report["errors"]:
        print(f"[discover-oracles] classified non-candidate errors={len(report['errors'])}")
    return 0


def _run_stateful_fuzz(args: argparse.Namespace) -> int:
    from autocutting.fuzz.stateful import StatefulFuzzCampaign

    backends = _csv_values(args.backends)
    if not backends:
        print("[stateful-fuzz] --backends produced no backends", file=sys.stderr)
        return 2
    factories = make_default_factories(
        backends,
        bolt_uri=args.bolt_uri,
        bolt_user=args.bolt_user,
        bolt_password=args.bolt_password,
        memgraph_uri=args.memgraph_uri,
        memgraph_user=args.memgraph_user,
        memgraph_password=args.memgraph_password,
        kuzu_path=args.kuzu_path,
    )
    campaign = StatefulFuzzCampaign(
        adapter_factories=factories,
        queries=_csv_values(args.queries),
        strategies=_csv_values(args.strategies),
        iterations=args.iterations,
        master_seed=args.master_seed,
        seed_min=args.seed_min,
        seed_max=args.seed_max,
        out=args.out,
    )
    report = campaign.run()
    print(
        f"[stateful-fuzz] done iterations={report['iterations']} "
        f"executed={report['executed']} noise={report['noise']} bugs={report['bugs']} "
        f"out={args.out}"
    )
    return 1 if report.get("bugs", 0) else 0


def _infer_bug_kind(payload: dict[str, Any]) -> str | None:
    comparison = payload.get("comparison")
    if comparison == "multi-backend" or "differential" in payload:
        return "differential"
    if (
        comparison == "stateful-partition"
        or payload.get("oracle_mode") == "stateful_subtractive"
        or "stateful_violation" in payload
    ):
        return "stateful_subtractive"
    if comparison == "cross-backend-subtractive-oracle" or "subtractive" in payload:
        return "subtractive_oracle"
    if payload.get("oracle_mode") == "partition" or "partition_oracle" in payload:
        return "partition_oracle"
    if comparison == "apr" or "apr" in payload:
        return "apr"
    if comparison == "planner_diff" or "planner_diff" in payload:
        return "planner_diff"
    if "discrepancies" in payload:
        return "differential"
    if "missing" in payload and "unexpected" in payload:
        return "subtractive_oracle"
    if "full_ms" in payload and "block_ms" in payload:
        return "performance_oracle"
    if "exception" in payload or "traceback" in payload:
        return "exception"
    return None


def _serialize_graph(graph: Any | None) -> dict[str, Any] | None:
    if graph is None:
        return None
    return {
        "nodes": [
            {"id": n.node_id, "labels": list(n.labels), "properties": n.properties}
            for n in graph.nodes.values()
        ],
        "edges": [
            {
                "source": e.source,
                "target": e.target,
                "type": e.edge_type,
                "properties": e.properties,
            }
            for e in graph.edges
        ],
        "cypher_repro": _graph_to_cypher_create(graph),
    }


def _graph_to_cypher_create(graph: Any) -> str:
    """Emit a CREATE statement that rebuilds the minimal repro in Cypher."""
    parts: list[str] = []
    for node in graph.nodes.values():
        labels = "".join(f":{label}" for label in node.labels)
        props = ", ".join(
            f"{key}: {json.dumps(value)}" for key, value in node.properties.items()
        )
        parts.append(f"({_safe_var(node.node_id)}{labels} {{node_id: {json.dumps(node.node_id)}, {props}}})")
    for edge in graph.edges:
        parts.append(
            f"({_safe_var(edge.source)})-[:{edge.edge_type}]->({_safe_var(edge.target)})"
        )
    return "CREATE " + ", ".join(parts) if parts else "// empty graph"


def _safe_var(node_id: str) -> str:
    return "v_" + "".join(ch if ch.isalnum() else "_" for ch in node_id)


def _run_backfill_repro(args: argparse.Namespace) -> int:
    """Backfill a self-contained `reproduction` block into legacy bug JSONs.

    For every ``*.json`` under ``--bug-dir`` whose ``case`` field can be
    re-played, regenerate the seed graph, partition, and Cypher query, and
    inject a ``reproduction`` dict (matching the format produced by current
    fuzz runs). Writes back in place unless ``--dry-run``.
    """
    from autocutting.fuzz.campaign import _build_query as _build_campaign_query
    from autocutting.fuzz.campaign import _build_reproduction
    from autocutting.fuzz.randomizer import FuzzRandomizer

    bug_dir = Path(args.bug_dir)
    if not bug_dir.is_dir():
        print(f"[backfill] {bug_dir} is not a directory", file=sys.stderr)
        return 2

    files = sorted(bug_dir.glob("*.json"))
    if not files:
        print(f"[backfill] no *.json files in {bug_dir}")
        return 0

    builder = CypherQueryBuilder()
    backfilled = 0
    skipped_existing = 0
    skipped_no_case = 0
    failed = 0

    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[backfill] {path.name}: failed to parse JSON: {exc}", file=sys.stderr)
            failed += 1
            continue
        if not isinstance(payload, dict):
            skipped_no_case += 1
            continue
        if "reproduction" in payload and not args.force:
            skipped_existing += 1
            continue
        case = payload.get("case")
        if not isinstance(case, dict):
            skipped_no_case += 1
            continue
        try:
            graph = FuzzRandomizer.regenerate_graph(case)
            max_subgraph_id = _annotate_subgraph_id(graph)
            partitioner = _select_partitioner(case["strategy"], int(case.get("blocks", 2)), num_nodes=len(graph.nodes))
            partition = partitioner.partition(graph)
            partition.assert_node_disjoint()
            subgraph_range = SubgraphRange(start=0, end=max(max_subgraph_id, 0))
            extra = case.get("extra") if isinstance(case.get("extra"), dict) else {}
            max_hops = extra.get("max_hops") if isinstance(extra, dict) else None
            cypher = _build_campaign_query(
                builder,
                case["query"],
                subgraph_range,
                case.get("hint") or None,
                max_hops=int(max_hops) if isinstance(max_hops, int) else None,
                case_extra=extra,
                graph=graph,
            )
            reproduction = _build_reproduction(graph, cypher, partition)
        except Exception as exc:
            print(f"[backfill] {path.name}: rebuild failed: {exc}", file=sys.stderr)
            failed += 1
            continue
        payload["reproduction"] = reproduction
        if args.dry_run:
            print(f"[backfill] would update {path.name} "
                  f"(nodes={reproduction['graph_summary']['node_count']}, "
                  f"blocks={reproduction['partition']['block_count']})")
        else:
            path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            print(f"[backfill] updated {path.name} "
                  f"(nodes={reproduction['graph_summary']['node_count']}, "
                  f"blocks={reproduction['partition']['block_count']})")
        backfilled += 1

    print(
        f"[backfill] done: backfilled={backfilled} "
        f"skipped_has_repro={skipped_existing} skipped_no_case={skipped_no_case} "
        f"failed={failed}"
    )
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if args.command == "detect":
        return _run_detect(args)
    if args.command == "fuzz":
        return _run_fuzz(args)
    if args.command == "multi-fuzz":
        return _run_multi_fuzz(args)
    if args.command == "coverage":
        return _run_coverage(args)
    if args.command == "discover-oracles":
        return _run_discover_oracles(args)
    if args.command == "stateful-fuzz":
        return _run_stateful_fuzz(args)
    if args.command == "triage":
        return _run_triage(args)
    if args.command == "backfill-repro":
        return _run_backfill_repro(args)
    if args.command == "plan-equivalence-fuzz":
        return _run_plan_equivalence_fuzz(args)
    parser.error(f"Unknown command: {args.command!r}")
    return 2



def _run_plan_equivalence_fuzz(args):
    import argparse  # noqa: F401
    from autocutting.fuzz.plan_equivalence_campaign import PlanEquivalenceCampaign

    backends = [n.strip() for n in args.backends.split(",") if n.strip()]
    if not backends:
        print("[plan-eq] --backends produced no backends", file=sys.stderr)
        return 2
    factories = make_default_factories(
        backends,
        bolt_uri=args.bolt_uri,
        bolt_user=args.bolt_user,
        bolt_password=args.bolt_password,
        memgraph_uri=args.memgraph_uri,
        memgraph_user=args.memgraph_user,
        memgraph_password=args.memgraph_password,
        kuzu_path=args.kuzu_path,
        falkor_host=args.falkor_host,
        falkor_port=args.falkor_port,
        falkor_graph=args.falkor_graph,
        falkor_password=args.falkor_password,
        neug_path=args.neug_path,
        ladybug_path=args.ladybug_path,
    )
    randomizer = FuzzRandomizer(
        master_seed=args.master_seed,
        seed_size_range=(args.seed_min, args.seed_max),
        block_range=(2, 3),
        strategies=("sparse",),
        queries=("path",),
        value_profile="rich",
        small_case_rate=0.25,
    )
    bug_dir = Path(args.bug_dir) if args.bug_dir else None
    noise_dir = Path(args.noise_dir) if args.noise_dir else (
        bug_dir.parent / "noise" if bug_dir else None
    )

    log_fp = None
    if args.log_file:
        log_path = Path(args.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fp = open(log_path, "a", buffering=1, encoding="utf-8")

    def _emit(line):
        print(line)
        if log_fp is not None:
            log_fp.write(line + "\n")

    def progress(it, rep):
        if args.quiet:
            return
        marker = "BUG" if it.violations else ("ERR" if it.error else "OK ")
        sig = (next(iter(rep.new_signatures), "")[:10]) if it.violations else ""
        _emit(
            f"[plan-eq] iter={rep.iterations:>5} {marker} backend={it.backend:<10} "
            f"seed={it.seed_name:<22} bugs={rep.bugs} noise={rep.noise} "
            f"err={(it.error_class or '-'):<22} sig={sig}"
        )

    campaign = PlanEquivalenceCampaign(
        adapter_factories=factories,
        randomizer=randomizer,
        bug_dump_dir=bug_dir,
        noise_dump_dir=noise_dir,
        on_progress=progress,
    )
    max_iter = args.iterations
    max_sec = (args.minutes * 60.0) if args.minutes else None
    if args.forever:
        max_iter, max_sec = None, None
    elif max_iter is None and max_sec is None:
        max_iter = 100
    report = campaign.run(max_iterations=max_iter, max_seconds=max_sec)
    _emit(
        f"[plan-eq] done iterations={report.iterations} bugs={report.bugs} "
        f"noise={report.noise} new_sigs={len(report.new_signatures)}"
    )
    if log_fp is not None:
        log_fp.close()
    return 0

if __name__ == "__main__":
    sys.exit(main())
