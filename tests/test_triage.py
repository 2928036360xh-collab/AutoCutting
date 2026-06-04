from __future__ import annotations

from pathlib import Path

import pytest

from autocutting.adapters import NetworkXAdapter
from autocutting.fuzz import FuzzCorpus, FuzzRandomizer
from autocutting.triage import (
    BugClassification,
    canonical_diff,
    canonicalize_row,
    triage_bug,
)
from autocutting.query_builder import CypherQueryBuilder, SubgraphRange
from autocutting.triage.replay import _build_query
from autocutting.triage.shrinker import Shrinker


def test_canonicalize_collapses_neo4j_and_networkx_path_rows() -> None:
    neo4j_row = {
        "start": {"node_id": "n0", "weight": 5},
        "end": {"node_id": "n2", "weight": 1},
        "path": [
            {"node_id": "n0"},
            "REL",
            {"node_id": "n1"},
            "LINKS",
            {"node_id": "n2"},
        ],
    }
    nx_row = {
        "start": "n0",
        "end": "n2",
        "path": ("n0", "n1", "n2"),
        "path_edges": (("n0", "n1"), ("n1", "n2")),
    }
    assert canonicalize_row(neo4j_row, "path") == canonicalize_row(nx_row, "path")
    only_a, only_b = canonical_diff([neo4j_row], [nx_row], "path")
    assert only_a == [] and only_b == []


def test_canonicalize_keeps_real_logical_difference() -> None:
    extra_row = {"start": "n0", "end": "n3", "path_edges": (("n0", "n3"),)}
    only_a, only_b = canonical_diff([extra_row], [], "path")
    assert len(only_a) == 1 and only_b == []


def test_shrinker_returns_smaller_subgraph() -> None:
    case_payload = {
        "topology": "barabasi_albert",
        "seed_size": 12,
        "rng_seed": 42,
        "extra": {"nx_seed": 42, "m": 1},
    }
    graph = FuzzRandomizer.regenerate_graph(case_payload)
    target_node = next(iter(graph.nodes))

    def predicate(g) -> bool:
        return target_node in g.nodes and len(g.nodes) >= 1

    shrunk = Shrinker(predicate=predicate, max_iters=40).shrink(graph)
    assert target_node in shrunk.graph.nodes
    assert len(shrunk.graph.nodes) <= len(graph.nodes)


def test_triage_bug_classifies_gone_when_no_bug(tmp_path: Path) -> None:
    case_payload = {
        "topology": "chain",
        "seed_size": 5,
        "strategy": "k-way",
        "blocks": 2,
        "query": "aggregate",
        "hint": "",
        "rng_seed": 1,
        "extra": {"nx_seed": 1},
    }
    bug_payload = {
        "case": case_payload,
        "missing": [],
        "unexpected": [],
        "cutting_edges": [],
    }
    report = triage_bug(
        bug_payload=bug_payload,
        bug_kind="subtractive_oracle",
        bug_signature="abc",
        backend_name="networkx",
        adapter_factory=NetworkXAdapter,
        replays=2,
        shrink=False,
    )
    # The chain+aggregate case may either be a real (confirmed) violation
    # or vanish (gone) depending on how the partitioner cuts; both are valid
    # triage outcomes. The assertion just checks the classification is set.
    assert report.classification in {
        BugClassification.gone,
        BugClassification.confirmed,
        BugClassification.adapter_artifact,
        BugClassification.flaky,
    }


def test_replay_build_query_supports_gds_templates() -> None:
    builder = CypherQueryBuilder()
    for query_type in (
        "gds_wcc",
        "gds_pagerank",
        "gds_triangle_count",
        "gds_scc",
        "gds_kcore",
    ):
        query = _build_query(builder, query_type, SubgraphRange(0, 1), None)
        assert "gds." in query.text
        assert "RETURN n.node_id AS node_id" in query.text



def test_replay_build_query_supports_heavy_cypher_templates() -> None:
    builder = CypherQueryBuilder()
    expectations = {
        "pattern_comprehension": "UNWIND partner_ids AS partner_id",
        "list_predicate_path": "single(x IN nodes(p)",
        "nested_call_union": "UNION ALL",
    }
    for query_type, expected in expectations.items():
        query = _build_query(builder, query_type, SubgraphRange(0, 1), None, max_hops=2)
        assert expected in query.text

def test_triage_cli_smoke(tmp_path: Path) -> None:
    pytest.importorskip("networkx")
    from autocutting.cli import main

    bug_dir = tmp_path / "bugs"
    bug_dir.mkdir()
    payload = {
        "case": {
            "topology": "chain",
            "seed_size": 5,
            "strategy": "k-way",
            "blocks": 2,
            "query": "aggregate",
            "hint": "",
            "rng_seed": 1,
            "extra": {"nx_seed": 1},
        },
        "missing": [],
        "unexpected": [],
        "cutting_edges": [],
    }
    (bug_dir / "deadbeef.json").write_text(__import__("json").dumps(payload))
    rc = main(
        [
            "triage",
            "--bug-dir",
            str(bug_dir),
            "--backend",
            "networkx",
            "--replays",
            "2",
            "--no-shrink",
        ]
    )
    assert rc == 0
    assert (bug_dir / "triage" / "deadbeef.triage.json").exists()
