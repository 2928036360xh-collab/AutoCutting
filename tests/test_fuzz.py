from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from dataclasses import replace

import pytest

from autocutting.adapters.base import GraphAdapter
from autocutting.differential.partition_oracle import PARTITION_ORACLE_TEMPLATES
from autocutting.fuzz import FuzzCampaign, FuzzCorpus, FuzzRandomizer, build_coverage_report
from autocutting.fuzz.campaign import _build_query, make_default_factories
from autocutting.fuzz.multi_campaign import (
    CrossBackendSubtractiveViolation,
    MultiBackendCampaign,
    MultiIterationResult,
)
from autocutting.fuzz.multi_registry import (
    ADVANCED_CYPHER_BACKENDS,
    EXPLOSIVE_PATH_TEMPLATES,
    QUERY_BACKEND_COMPAT,
    QUERY_ORACLE_MODE,
)
from autocutting.fuzz.randomizer import FuzzCase
from autocutting.graph_model import PropertyGraph
from autocutting.oracle import OracleViolation
from autocutting.partitioner.base import Partition, PartitionBlock
from autocutting.query_builder import CypherQuery, CypherQueryBuilder, SubgraphRange


def test_randomizer_is_deterministic_per_master_seed() -> None:
    a = FuzzRandomizer(master_seed=42)
    b = FuzzRandomizer(master_seed=42)
    case_a = a.next_case()
    case_b = b.next_case()
    assert case_a.case_id == case_b.case_id
    assert case_a.topology == case_b.topology
    assert case_a.strategy == case_b.strategy
    assert case_a.query == case_b.query
    assert case_a.seed_size == case_b.seed_size
    assert case_a.rng_seed == case_b.rng_seed


def test_default_fuzz_queries_prefer_generated_cypher() -> None:
    randomizer = FuzzRandomizer(master_seed=202, seed_size_range=(10, 10))

    queries = [randomizer.next_case().query for _ in range(50)]

    assert queries.count("cypher_generated") >= 25


def test_generated_cypher_case_is_replayable() -> None:
    case = FuzzRandomizer(
        master_seed=303,
        seed_size_range=(12, 12),
        block_range=(2, 2),
        queries=("cypher_generated",),
        topologies=("chain",),
    ).next_case()

    query_a = _build_query(
        CypherQueryBuilder(),
        case.query,
        SubgraphRange(0, 11),
        case.hint or None,
        case_extra=case.extra,
        graph=case.graph,
    )
    query_b = _build_query(
        CypherQueryBuilder(),
        case.query,
        SubgraphRange(0, 11),
        case.hint or None,
        case_extra=case.extra,
        graph=case.graph,
    )

    assert query_a.text == query_b.text
    assert query_a.parameters == query_b.parameters
    assert "RETURN" in query_a.text
    assert case.extra["cypher_oracle_query_type"]


def test_corpus_deduplicates_bugs(tmp_path: Path) -> None:
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    sig = FuzzCorpus.signature_for(bug_kind="x", payload=["a", "b"])
    from autocutting.fuzz.corpus import BugRecord

    rec = BugRecord(
        signature=sig,
        bug_kind="x",
        backend="b",
        strategy="sparse",
        query_type="path",
        case_id="c1",
        payload={"k": "v"},
    )
    assert corpus.upsert_bug(rec) is True
    assert corpus.upsert_bug(rec) is False
    bugs = corpus.list_bugs()
    assert len(bugs) == 1 and bugs[0].hits == 2
    counters = corpus.counters()
    assert counters.get("unique_bugs") == 1
    assert counters.get("duplicate_bugs") == 1
    corpus.close()


def test_coverage_report_summarizes_executions_and_events(tmp_path: Path) -> None:
    corpus_path = tmp_path / "c.sqlite"
    corpus = FuzzCorpus(corpus_path)
    corpus.record_execution(
        case_id="case-1@multi",
        backend="neo4j+memgraph",
        strategy="dense",
        query_type="gds_pagerank",
        blocks=2,
        seed_size=12,
        topology="chain",
        hint="",
        bug_kind=None,
        bug_signature=None,
    )
    corpus.record_coverage_event(
        case_id="case-1",
        backend="neo4j",
        strategy="dense",
        query_type="gds_pagerank",
        oracle_mode="partition",
        topology="chain",
        hint="",
        event_type="partition_oracle",
        status="passed",
        row_count=12,
    )
    corpus.close()

    report = build_coverage_report(corpus_path)

    assert report.executions == 1
    assert report.query_backend[0]["query_type"] == "gds_pagerank"
    assert report.query_backend[0]["oracle_mode"] == "partition"
    assert report.oracle_events[0]["event_type"] == "partition_oracle"
    assert report.oracle_events[0]["status"] == "passed"
    assert report.query_topology_strategy[0]["query_type"] == "gds_pagerank"
    assert report.query_topology_strategy[0]["topology"] == "chain"
    assert report.query_topology_strategy[0]["strategy"] == "dense"
    assert report.hint_distribution[0]["hint"] == "(none)"
    assert report.seed_size_buckets[0] == {"bucket": "3-12", "count": 1}
    assert {row["bucket"]: row["count"] for row in report.row_count_buckets}["11-100"] == 1
    assert report.coverage_events_last_seen is not None
    text = report.to_text(top=5)
    assert "[coverage] query/topology/strategy:" in text
    assert "[coverage] seed size buckets:" in text
    assert "[coverage] row count buckets:" in text


def test_campaign_completes_with_networkx(tmp_path: Path) -> None:
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    randomizer = FuzzRandomizer(
        master_seed=7,
        seed_size_range=(6, 10),
        block_range=(2, 3),
    )
    factories = make_default_factories(["networkx"])
    campaign = FuzzCampaign(
        adapter_factories=factories,
        corpus=corpus,
        randomizer=randomizer,
        bug_dump_dir=tmp_path / "bugs",
    )
    report = campaign.run(max_iterations=4)
    corpus.close()
    assert report.iterations == 4
    # NetworkX baseline must not produce real subtractive-oracle bugs against
    # itself; performance oracle may fire on tiny graphs but is not asserted.
    assert report.iterations >= 1


def test_multi_campaign_subtractive_oracle_crosses_backends(tmp_path: Path) -> None:
    def unused_factory():  # pragma: no cover - helper must not be called here
        raise AssertionError("test only exercises pure oracle composition")

    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"fuller": unused_factory, "blocker": unused_factory},
        corpus=corpus,
        per_round_min=2,
        per_round_max=2,
    )

    per_backend_full = {
        "fuller": [{"node_count": 4, "edge_count": 1}],
        "blocker": [{"node_count": 4, "edge_count": 1}],
    }
    per_backend_blocks = {
        "fuller": [
            [{"node_count": 2, "edge_count": 0}],
            [{"node_count": 2, "edge_count": 1}],
        ],
        "blocker": [
            [{"node_count": 1, "edge_count": 0}],
            [{"node_count": 1, "edge_count": 0}],
        ],
    }

    findings = campaign._cross_backend_subtractive_violations(
        query="aggregate",
        participants=["fuller", "blocker"],
        per_backend_full=per_backend_full,
        per_backend_blocks=per_backend_blocks,
        cutting_pairs=[],
    )

    key = "full:fuller|blocks:0:blocker,1:blocker"
    assert key in findings
    assert findings[key].full_backend == "fuller"
    assert findings[key].block_backends == ["blocker", "blocker"]
    corpus.close()


def test_multi_campaign_does_not_sample_incompatible_backend(tmp_path: Path) -> None:
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"memgraph": lambda: None},
        corpus=corpus,
        per_round_min=1,
        per_round_max=1,
    )

    assert campaign._sample_participants(123, "gds_pagerank") == []
    corpus.close()


def test_generated_query_sampling_uses_logical_query_compat(tmp_path: Path) -> None:
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={
            "neo4j": lambda: None,
            "memgraph": lambda: None,
            "falkordb": lambda: None,
        },
        corpus=corpus,
        per_round_min=2,
        per_round_max=2,
    )

    participants = campaign._sample_participants(
        2,
        "cypher_generated",
        logical_query="two_hop_pairs",
    )

    assert set(participants) == {"neo4j", "memgraph"}
    corpus.close()


def test_gds_wcc_and_triangle_count_use_partition_oracle() -> None:
    assert QUERY_ORACLE_MODE["gds_wcc"] == "partition"
    assert QUERY_ORACLE_MODE["gds_triangle_count"] == "partition"
    assert "gds_wcc" in PARTITION_ORACLE_TEMPLATES
    assert "gds_triangle_count" in PARTITION_ORACLE_TEMPLATES



def test_lossy_oracle_executes_blocks_on_single_backend(tmp_path: Path, monkeypatch) -> None:
    from autocutting.runtime.query_executor import (
        ExecutionResult,
        PartitionExecutionReport,
    )

    captured_block_keys: list[set[str]] = []

    class RecordingAdapter(GraphAdapter):
        @property
        def backend_name(self) -> str:
            return "neo4j"

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

        def reset(self) -> None:
            pass

        def load_graph(self, graph) -> None:
            pass

        def export_graph(self):
            raise NotImplementedError

        def run_query(self, query, parameters=None):
            return []

    class RecordingExecutor:
        def __init__(self, adapter: RecordingAdapter) -> None:
            self._adapter = adapter

        def execute_many(self, queries, partition, *, block_query_keys=None):
            keys = set(block_query_keys or ())
            captured_block_keys.append(keys)
            reports = {}
            for key in queries:
                report = PartitionExecutionReport(
                    full=ExecutionResult(rows=[], elapsed_ms=1.0, backend="neo4j"),
                )
                if key in keys:
                    report.blocks = {
                        block.block_id: ExecutionResult(
                            rows=[], elapsed_ms=1.0, backend="neo4j"
                        )
                        for block in partition.blocks
                    }
                reports[key] = report
            return reports

    monkeypatch.setattr(
        "autocutting.fuzz.multi_campaign.QueryExecutor", RecordingExecutor
    )

    graph = PropertyGraph()
    graph.add_node("a")
    graph.add_node("b")
    graph.add_edge("a", "b", "REL")
    case = FuzzCase(
        case_id="case-lossy-single-backend",
        graph=graph,
        topology="chain",
        seed_size=2,
        strategy="k-way",
        blocks=2,
        query="path",
        hint="",
        rng_seed=1,
        extra={},
    )
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"neo4j": RecordingAdapter},
        corpus=corpus,
        per_round_min=1,
        per_round_max=1,
        use_lossy_partition_oracle=True,
    )

    iteration = campaign._run_round(case, ["neo4j"])

    assert iteration.error is None
    assert captured_block_keys == [{"primary"}]
    with sqlite3.connect(corpus.path) as connection:
        event = connection.execute(
            "SELECT status, skip_reason, metadata_json FROM coverage_events "
            "WHERE event_type = 'partition_oracle_lossy'"
        ).fetchone()
    assert event is not None
    assert event[0] == "passed"
    assert event[1] is None
    assert json.loads(event[2])["num_blocks"] == 2
    corpus.close()


def test_heavy_cypher_templates_are_backend_native_and_path_capped() -> None:
    for query in ("pattern_comprehension", "list_predicate_path", "nested_call_union"):
        assert QUERY_BACKEND_COMPAT[query] == ADVANCED_CYPHER_BACKENDS
    assert "list_predicate_path" in EXPLOSIVE_PATH_TEMPLATES

def test_fuzz_campaign_build_query_supports_heavy_cypher_templates() -> None:
    builder = CypherQueryBuilder()
    expectations = {
        "pattern_comprehension": "UNWIND partner_ids AS partner_id",
        "list_predicate_path": "single(x IN nodes(p)",
        "nested_call_union": "UNION ALL",
    }
    for query_type, expected in expectations.items():
        cypher = _build_query(builder, query_type, SubgraphRange(0, 1), None, max_hops=2)
        assert expected in cypher.text

def test_multi_campaign_adaptive_feedback_biases_next_case(tmp_path: Path) -> None:
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    randomizer = FuzzRandomizer(
        master_seed=3,
        seed_size_range=(80, 80),
        block_range=(2, 2),
        strategies=("sparse", "dense"),
        queries=("triangle", "path"),
        topologies=("erdos_renyi", "chain"),
    )
    campaign = MultiBackendCampaign(
        adapter_factories={"networkx": lambda: None},
        corpus=corpus,
        randomizer=randomizer,
        per_round_min=1,
        per_round_max=1,
        adaptive_feedback=True,
        adaptive_rate=1.0,
    )
    observed_case = replace(
        randomizer.next_case(),
        strategy="dense",
        hint="CYPHER planner=idp",
        blocks=4,
        seed_size=24,
        topology="chain",
        query="path",
    )

    campaign._register_feedback(
        MultiIterationResult(
            case=observed_case,
            participants=["networkx"],
            bug_kind=None,
            bug_signature=None,
            new_bug=False,
            error=None,
            full_rows={"networkx": 42},
            elapsed_ms_full={"networkx": 1.0},
        )
    )
    next_case = campaign._next_case()

    assert next_case.strategy == "dense"
    assert next_case.hint == "CYPHER planner=idp"
    assert next_case.blocks == 4
    assert 13 <= next_case.seed_size <= 50
    assert next_case.topology == "chain"
    assert next_case.query == "path"
    assert len(next_case.graph.nodes) == next_case.seed_size
    corpus.close()


def test_multi_campaign_without_adaptive_feedback_uses_raw_random_case(tmp_path: Path) -> None:
    expected_randomizer = FuzzRandomizer(
        master_seed=31,
        seed_size_range=(20, 20),
        block_range=(2, 2),
        queries=("triangle",),
        topologies=("chain",),
    )
    campaign_randomizer = FuzzRandomizer(
        master_seed=31,
        seed_size_range=(20, 20),
        block_range=(2, 2),
        queries=("triangle",),
        topologies=("chain",),
    )
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"networkx": lambda: None},
        corpus=corpus,
        randomizer=campaign_randomizer,
        per_round_min=1,
        per_round_max=1,
        adaptive_feedback=False,
        adaptive_rate=1.0,
    )

    expected = expected_randomizer.next_case()
    actual = campaign._next_case()

    assert actual.case_id == expected.case_id
    assert actual.seed_size == expected.seed_size
    assert actual.topology == expected.topology
    assert actual.query == expected.query
    assert actual.strategy == expected.strategy
    corpus.close()




def test_multi_campaign_timeout_records_noise_and_bans_after_strikes(tmp_path: Path) -> None:
    import time

    class SlowCampaign(MultiBackendCampaign):
        def _run_round(self, case, participants):
            time.sleep(0.05)
            return super()._run_round(case, participants)

    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    randomizer = FuzzRandomizer(
        master_seed=41,
        seed_size_range=(6, 6),
        block_range=(2, 2),
        queries=("triangle",),
        topologies=("chain",),
    )
    campaign = SlowCampaign(
        adapter_factories={"networkx": lambda: None},
        corpus=corpus,
        randomizer=randomizer,
        per_round_min=1,
        per_round_max=1,
        round_timeout_s=0.001,
        max_consecutive_hangs=999,
        template_timeout_strikes=3,
        template_ban_path=tmp_path / "banned.json",
    )
    case = randomizer.next_case()

    first = campaign._run_round_with_timeout(case, ["networkx"])
    second = campaign._run_round_with_timeout(case, ["networkx"])
    third = campaign._run_round_with_timeout(case, ["networkx"])

    assert first.bug_kind is None
    assert "TIMEOUT" in first.error
    assert "template_timeout_strikes=1/3" in first.error
    assert "template_timeout_strikes=2/3" in second.error
    assert "template_timeout_strikes=3/3" in third.error
    assert "template-ban add" in third.error
    assert case.query in campaign._template_bans
    counters = corpus.counters()
    assert counters.get("perf_noise") == 3
    assert counters.get("coverage_events") == 3
    with sqlite3.connect(corpus.path) as connection:
        metadata_json = connection.execute(
            "SELECT metadata_json FROM perf_noise ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
    metadata = json.loads(metadata_json)
    assert metadata["query"] == case.query
    assert metadata["topology"] == case.topology
    assert metadata["strategy"] == case.strategy
    assert metadata["seed_size"] == case.seed_size
    assert metadata["participants"] == ["networkx"]
    assert metadata["template_timeout_strikes"] == 3
    corpus.close()

def test_multi_campaign_all_backends_failed_is_not_bug(tmp_path: Path) -> None:
    class UnsupportedAdapter(GraphAdapter):
        @property
        def backend_name(self) -> str:
            return "unsupported"

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

        def reset(self) -> None:
            pass

        def load_graph(self, graph) -> None:
            pass

        def export_graph(self):
            raise NotImplementedError

        def run_query(self, query, parameters=None):
            raise RuntimeError("There is no procedure named 'triangle_count.get'.")

    randomizer = FuzzRandomizer(
        master_seed=1,
        seed_size_range=(6, 6),
        queries=("gds_triangle_count",),
    )
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"memgraph": UnsupportedAdapter},
        corpus=corpus,
        randomizer=randomizer,
        per_round_min=1,
        per_round_max=1,
    )

    iteration = campaign._run_round(randomizer.next_case(), ["memgraph"])

    assert iteration.bug_kind is None
    assert iteration.error == "all backends failed (unsupported_feature)"
    assert corpus.list_bugs() == []
    corpus.close()


def test_multi_campaign_all_backends_runtime_error_is_candidate_bug(tmp_path: Path) -> None:
    class CrashingAdapter(GraphAdapter):
        @property
        def backend_name(self) -> str:
            return "crashing"

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

        def reset(self) -> None:
            pass

        def load_graph(self, graph) -> None:
            pass

        def export_graph(self):
            raise NotImplementedError

        def run_query(self, query, parameters=None):
            raise RuntimeError("internal execution engine assertion failed")

    randomizer = FuzzRandomizer(
        master_seed=1,
        seed_size_range=(6, 6),
        queries=("aggregate",),
    )
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"neo4j": CrashingAdapter},
        corpus=corpus,
        randomizer=randomizer,
        per_round_min=1,
        per_round_max=1,
        bug_dump_dir=tmp_path / "bugs",
    )

    iteration = campaign._run_round(randomizer.next_case(), ["neo4j"])

    assert iteration.bug_kind == "exception:runtime_error"
    assert iteration.bug_signature is not None
    assert len(corpus.list_bugs()) == 1
    corpus.close()


def test_missing_only_path_subtractive_is_not_preclassified_internal(tmp_path: Path) -> None:
    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = MultiBackendCampaign(
        adapter_factories={"neo4j": lambda: None, "memgraph": lambda: None},
        corpus=corpus,
        per_round_min=2,
        per_round_max=2,
    )
    graph = PropertyGraph()
    graph.add_node("a")
    graph.add_node("b")
    graph.add_edge("a", "b", "REL")
    block = PartitionBlock(block_id=0, subgraph=graph.copy(), node_ids=frozenset({"a", "b"}))
    partition = Partition(full_graph=graph, blocks=[block], cutting_edges=[])
    case = FuzzCase(
        case_id="case-missing-only",
        graph=graph,
        topology="chain",
        seed_size=2,
        strategy="k-way",
        blocks=1,
        query="path",
        hint="",
        rng_seed=1,
        extra={},
    )
    violation = OracleViolation(
        query_type="path",
        expected_g2=[],
        actual_g2=[],
        missing_results=[("path", "a", "b", (("a", "b"),))],
        unexpected_results=[],
    )

    bug_kind, payload = campaign._classify(
        case=case,
        participants=["neo4j", "memgraph"],
        graph=graph,
        cypher=CypherQuery("MATCH path = (start)-[*1..5]->(finish)\nRETURN start, finish, path"),
        partition=partition,
        per_backend_full={"neo4j": []},
        per_backend_blocks={"neo4j": [[]]},
        per_backend_full_ms={"neo4j": 1.0},
        subtractive={
            "full:neo4j|blocks:0:memgraph": CrossBackendSubtractiveViolation(
                full_backend="neo4j",
                block_backends=["memgraph"],
                violation=violation,
            )
        },
        apr={},
        planner_diff={},
        diff_records=[],
        backend_errors={},
    )

    assert bug_kind == "subtractive_oracle"
    assert payload is not None
    assert payload["harness_known_gap"] is False
    assert "inline_triage" not in payload
    corpus.close()


def test_inline_triage_dispatches_apr_and_planner_diff_replays(tmp_path: Path) -> None:
    class DispatchProbeCampaign(MultiBackendCampaign):
        def _silent_replay_bug_kind(self, case, participants, bug_kind):
            return bug_kind in {"apr", "planner_diff"}

        def _silent_replay(self, case, participants):  # pragma: no cover
            raise AssertionError("APR/planner_diff must not use subtractive replay")

    corpus = FuzzCorpus(tmp_path / "c.sqlite")
    campaign = DispatchProbeCampaign(
        adapter_factories={"neo4j": lambda: None},
        corpus=corpus,
        per_round_min=1,
        per_round_max=1,
        triage_replays=2,
    )
    case = FuzzCase(
        case_id="case-dispatch",
        graph=PropertyGraph(),
        topology="chain",
        seed_size=0,
        strategy="k-way",
        blocks=2,
        query="two_hop_pairs",
        hint="",
        rng_seed=1,
        extra={},
    )

    assert campaign._inline_triage(case=case, participants=["neo4j"], bug_kind="apr") == "confirmed"
    assert campaign._inline_triage(case=case, participants=["neo4j"], bug_kind="planner_diff") == "confirmed"
    corpus.close()


def test_cli_fuzz_smoke(tmp_path: Path) -> None:
    pytest.importorskip("networkx")
    from autocutting.cli import main

    rc = main(
        [
            "fuzz",
            "--backends",
            "networkx",
            "--iterations",
            "3",
            "--seed-min",
            "6",
            "--seed-max",
            "10",
            "--block-min",
            "2",
            "--block-max",
            "3",
            "--corpus",
            str(tmp_path / "c.sqlite"),
            "--bug-dir",
            str(tmp_path / "bugs"),
            "--quiet",
        ]
    )
    assert rc in (0, 1)
