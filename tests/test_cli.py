from __future__ import annotations

import json

from autocutting.cli import (
    _GDS_QUERIES,
    _HEAVY_CYPHER_QUERIES,
    _apply_query_suite,
    _build_arg_parser,
    _enforce_multi_fuzz_backend_floor,
    _infer_bug_kind,
    main,
)
from autocutting.fuzz import FuzzCorpus


def test_cli_detect_default_no_bug(capsys) -> None:
    exit_code = main(["detect", "--seed", "default"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "no bug detected" in captured.out


def test_cli_detect_inject_bug_flags_violation(capsys) -> None:
    exit_code = main(
        [
            "detect",
            "--seed",
            "power-law",
            "--seed-size",
            "8",
            "--strategy",
            "dense",
            "--inject-bug",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "BUG FOUND" in captured.out


def test_cli_coverage_reports_corpus_summary(tmp_path, capsys) -> None:
    corpus_path = tmp_path / "c.sqlite"
    corpus = FuzzCorpus(corpus_path)
    corpus.record_execution(
        case_id="case-1@multi",
        backend="neo4j+memgraph",
        strategy="dense",
        query_type="path",
        blocks=2,
        seed_size=8,
        topology="chain",
        hint="",
        bug_kind=None,
        bug_signature=None,
    )
    corpus.close()

    exit_code = main(["coverage", "--corpus", str(corpus_path), "--json"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert '"executions": 1' in captured.out
    assert '"query_type": "path"' in captured.out


def test_multi_fuzz_query_suite_gds_selects_algorithm_templates() -> None:
    parser = _build_arg_parser()
    args = parser.parse_args(["multi-fuzz", "--query-suite", "gds", "--iterations", "0"])

    _apply_query_suite(args)

    assert args.queries == _GDS_QUERIES



def test_multi_fuzz_query_suite_heavy_selects_complex_templates() -> None:
    parser = _build_arg_parser()
    args = parser.parse_args(["multi-fuzz", "--query-suite", "heavy", "--iterations", "0"])

    _apply_query_suite(args)

    assert args.queries == _HEAVY_CYPHER_QUERIES

def test_multi_fuzz_allows_single_backend_subtractive_queries() -> None:
    parser = _build_arg_parser()
    args = parser.parse_args(
        [
            "multi-fuzz",
            "--backends",
            "falkordb",
            "--queries",
            "path,triangle,aggregate,var_path",
            "--per-round-min",
            "1",
            "--per-round-max",
            "1",
            "--iterations",
            "0",
        ]
    )

    _enforce_multi_fuzz_backend_floor(args)

    assert args.per_round_min == 1
    assert args.per_round_max == 1


def test_multi_fuzz_value_profile_args_default_and_parse() -> None:
    parser = _build_arg_parser()
    defaults = parser.parse_args(["multi-fuzz", "--iterations", "0"])
    rich = parser.parse_args(
        [
            "multi-fuzz",
            "--iterations",
            "0",
            "--value-profile",
            "rich",
            "--small-case-rate",
            "0.25",
            "--adaptive-rate",
            "0.4",
            "--template-timeout-strikes",
            "5",
        ]
    )

    assert defaults.value_profile == "classic"
    assert defaults.small_case_rate == 0.0
    assert defaults.adaptive_rate == 0.30
    assert defaults.template_timeout_strikes == 3
    assert rich.value_profile == "rich"
    assert rich.small_case_rate == 0.25
    assert rich.adaptive_rate == 0.4
    assert rich.template_timeout_strikes == 5


def test_discover_oracles_cli_writes_json(tmp_path) -> None:
    out = tmp_path / "review" / "discovered_oracles.json"

    rc = main(
        [
            "discover-oracles",
            "--backend",
            "networkx",
            "--queries",
            "aggregate",
            "--samples",
            "2",
            "--master-seed",
            "3",
            "--seed-min",
            "6",
            "--seed-max",
            "8",
            "--strategies",
            "k-way",
            "--out",
            str(out),
        ]
    )
    payload = json.loads(out.read_text(encoding="utf-8"))

    assert rc == 0
    assert payload["backend"] == "networkx"
    assert payload["samples_attempted"] == 2


def test_stateful_fuzz_cli_args_parse() -> None:
    parser = _build_arg_parser()

    args = parser.parse_args(
        [
            "stateful-fuzz",
            "--backends",
            "neo4j,memgraph",
            "--queries",
            "aggregate,label_filter",
            "--iterations",
            "10",
            "--out",
            "runs/stateful1",
        ]
    )

    assert args.command == "stateful-fuzz"
    assert args.backends == "neo4j,memgraph"
    assert args.iterations == 10


def test_stateful_fuzz_cli_smoke_networkx(tmp_path) -> None:
    out = tmp_path / "stateful"

    rc = main(
        [
            "stateful-fuzz",
            "--backends",
            "networkx",
            "--queries",
            "aggregate",
            "--iterations",
            "1",
            "--master-seed",
            "5",
            "--seed-min",
            "6",
            "--seed-max",
            "8",
            "--strategies",
            "k-way",
            "--out",
            str(out),
        ]
    )

    assert rc in {0, 1}
    assert (out / "bugs").exists()
    assert (out / "noise").exists()

def test_triage_infers_current_multi_fuzz_payload_kinds() -> None:
    assert _infer_bug_kind({"comparison": "multi-backend", "differential": []}) == "differential"
    assert _infer_bug_kind(
        {"comparison": "stateful-partition", "stateful_violation": {}}
    ) == "stateful_subtractive"
    assert _infer_bug_kind(
        {"comparison": "cross-backend-subtractive-oracle", "subtractive": {}}
    ) == "subtractive_oracle"
    assert _infer_bug_kind({"oracle_mode": "partition", "violations": [{}]}) == "partition_oracle"
    assert _infer_bug_kind({"comparison": "apr", "apr": {}}) == "apr"
    assert _infer_bug_kind({"comparison": "planner_diff", "planner_diff": {}}) == "planner_diff"
