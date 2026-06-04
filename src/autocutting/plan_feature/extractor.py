from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from autocutting.adapters.neo4j_adapter import Neo4jAdapter


@dataclass(slots=True, frozen=True)
class PlanFeatureRecord:
    test_case_id: str
    query_type: str
    captured_at: str
    signature: str
    operator_pairs: tuple[tuple[str, str], ...] = field(default_factory=tuple)


class PlanFeatureExtractor:
    def __init__(
        self,
        adapter: Neo4jAdapter,
        feature_pool_path: str | Path,
    ) -> None:
        self._adapter = adapter
        self._feature_pool_path = Path(feature_pool_path)
        self._ensure_feature_pool()

    def extract_from_query(
        self,
        test_case_id: str,
        query: str,
        *,
        query_type: str,
        parameters: dict[str, Any] | None = None,
        captured_at: str | None = None,
    ) -> PlanFeatureRecord:
        plan_tree = self._adapter.run_explain(query, parameters)
        return self.extract_from_plan(
            test_case_id,
            plan_tree,
            query_type=query_type,
            captured_at=captured_at,
        )

    def extract_from_plan(
        self,
        test_case_id: str,
        plan_tree: str | dict[str, Any],
        *,
        query_type: str,
        captured_at: str | None = None,
    ) -> PlanFeatureRecord:
        parsed_plan = self._parse_plan_tree(plan_tree)
        operator_pairs = tuple(sorted(self._extract_operator_pairs(parsed_plan)))
        signature = self._compute_signature(operator_pairs)
        timestamp = captured_at or datetime.now(UTC).isoformat()
        record = PlanFeatureRecord(
            test_case_id=test_case_id,
            query_type=query_type,
            captured_at=timestamp,
            signature=signature,
            operator_pairs=operator_pairs,
        )
        self._store_record(record)
        return record

    def _parse_plan_tree(self, plan_tree: str | dict[str, Any]) -> dict[str, Any]:
        if isinstance(plan_tree, str):
            loaded = json.loads(plan_tree)
            if not isinstance(loaded, dict):
                raise TypeError("Execution plan JSON must decode to an object.")
            return loaded
        return dict(plan_tree)

    def _extract_operator_pairs(self, plan_tree: dict[str, Any]) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        self._collect_operator_pairs(plan_tree, pairs)
        return pairs

    def _collect_operator_pairs(
        self,
        node: dict[str, Any],
        pairs: list[tuple[str, str]],
    ) -> None:
        parent_operator = self._operator_name(node)
        for child in node.get("children", []):
            if not isinstance(child, dict):
                raise TypeError("Execution plan children must be objects.")
            child_operator = self._operator_name(child)
            pairs.append((parent_operator, child_operator))
            self._collect_operator_pairs(child, pairs)

    def _operator_name(self, node: dict[str, Any]) -> str:
        operator = node.get("operatorType") or node.get("operator_type") or node.get("name")
        if not operator:
            raise KeyError("Execution plan node is missing operator type information.")
        return str(operator)

    def _compute_signature(
        self,
        operator_pairs: Iterable[tuple[str, str]],
    ) -> str:
        normalized = json.dumps(list(operator_pairs), separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def _ensure_feature_pool(self) -> None:
        self._feature_pool_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._feature_pool_path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS plan_feature_pool (
                    test_case_id TEXT NOT NULL,
                    query_type TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    operator_pairs_json TEXT NOT NULL
                )
                """
            )
            connection.commit()

    def _store_record(self, record: PlanFeatureRecord) -> None:
        operator_pairs_json = json.dumps(record.operator_pairs, separators=(",", ":"))
        with sqlite3.connect(self._feature_pool_path) as connection:
            connection.execute(
                """
                INSERT INTO plan_feature_pool (
                    test_case_id,
                    query_type,
                    captured_at,
                    signature,
                    operator_pairs_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    record.test_case_id,
                    record.query_type,
                    record.captured_at,
                    record.signature,
                    operator_pairs_json,
                ),
            )
            connection.commit()
