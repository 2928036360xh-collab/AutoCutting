from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from autocutting.plan_feature import PlanFeatureExtractor


class _FakeNeo4jAdapter:
    def __init__(self, plan_tree: dict[str, object]) -> None:
        self._plan_tree = plan_tree
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    def run_explain(
        self,
        query: str,
        parameters: dict[str, object] | None = None,
    ) -> dict[str, object]:
        self.calls.append((query, parameters))
        return self._plan_tree


def test_extract_from_query_hashes_sorted_operator_pairs_and_stores_sqlite_row(
    tmp_path: Path,
) -> None:
    plan_tree = {
        "operatorType": "ProduceResults",
        "children": [
            {
                "operatorType": "Filter",
                "children": [
                    {"operatorType": "NodeByLabelScan", "children": []},
                ],
            },
            {
                "operatorType": "Expand(All)",
                "children": [
                    {"operatorType": "NodeByLabelScan", "children": []},
                ],
            },
        ],
    }
    adapter = _FakeNeo4jAdapter(plan_tree)
    database_path = tmp_path / "feature-pool.sqlite3"
    extractor = PlanFeatureExtractor(adapter, database_path)

    record = extractor.extract_from_query(
        "case-001",
        "MATCH (n) RETURN n",
        query_type="match",
        parameters={"limit": 5},
        captured_at="2026-04-28T00:00:00+00:00",
    )

    assert adapter.calls == [("MATCH (n) RETURN n", {"limit": 5})]
    assert record.test_case_id == "case-001"
    assert record.query_type == "match"
    assert record.captured_at == "2026-04-28T00:00:00+00:00"
    assert record.operator_pairs == (
        ("Expand(All)", "NodeByLabelScan"),
        ("Filter", "NodeByLabelScan"),
        ("ProduceResults", "Expand(All)"),
        ("ProduceResults", "Filter"),
    )
    expected_signature = hashlib.sha256(
        json.dumps(list(record.operator_pairs), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert record.signature == expected_signature

    with sqlite3.connect(database_path) as connection:
        row = connection.execute(
            "SELECT test_case_id, query_type, captured_at, signature, operator_pairs_json "
            "FROM plan_feature_pool"
        ).fetchone()

    assert row == (
        "case-001",
        "match",
        "2026-04-28T00:00:00+00:00",
        expected_signature,
        json.dumps(record.operator_pairs, separators=(",", ":")),
    )


def test_extract_from_plan_accepts_json_string_tree(tmp_path: Path) -> None:
    adapter = _FakeNeo4jAdapter({"operatorType": "Unused", "children": []})
    extractor = PlanFeatureExtractor(adapter, tmp_path / "feature-pool.sqlite3")
    plan_tree_json = json.dumps(
        {
            "operatorType": "ProduceResults",
            "children": [
                {
                    "operatorType": "Projection",
                    "children": [
                        {"operatorType": "NodeByLabelScan", "children": []}
                    ],
                }
            ],
        }
    )

    record = extractor.extract_from_plan(
        "case-002",
        plan_tree_json,
        query_type="explain",
        captured_at="2026-04-28T00:01:00+00:00",
    )

    assert record.operator_pairs == (
        ("ProduceResults", "Projection"),
        ("Projection", "NodeByLabelScan"),
    )