"""Concrete :class:`TxRunner` for Neo4j-driver-compatible backends.

Used by both Neo4j and Memgraph adapters because they share the bolt
driver API. Kuzu and FalkorDB are NOT supported (see
``transactional.py`` rationale).
"""
from __future__ import annotations

from typing import Any

from autocutting.adapters.neo4j_adapter import Neo4jAdapter

__all__ = ["Neo4jTxRunner"]


def _consume(result: Any) -> list[Any]:
    rows: list[Any] = []
    for record in result:
        if hasattr(record, "data"):
            rows.append(record.data())
        else:
            rows.append(dict(record))
    return rows


class Neo4jTxRunner:
    """Wrap a Neo4j-style driver session with an explicit transaction.

    Only ONE explicit tx may be open per runner at a time.
    """

    def __init__(self, adapter: Neo4jAdapter) -> None:
        adapter.connect()
        if adapter._driver is None:  # type: ignore[attr-defined]
            raise RuntimeError("adapter driver is not connected")
        self._adapter = adapter
        self._session = adapter._driver.session(database=adapter._database)  # type: ignore[attr-defined]
        self._tx = None

    @property
    def backend(self) -> str:
        return self._adapter.backend_name

    def begin(self) -> None:
        if self._tx is not None:
            raise RuntimeError("transaction already open")
        self._tx = self._session.begin_transaction()

    def run(self, cypher: str, params: dict[str, Any] | None = None) -> list[Any]:
        if self._tx is None:
            raise RuntimeError("no open transaction; call begin() first")
        return _consume(self._tx.run(cypher, params or {}))

    def commit(self) -> None:
        if self._tx is None:
            return
        try:
            self._tx.commit()
        finally:
            self._tx = None

    def rollback(self) -> None:
        if self._tx is None:
            return
        try:
            self._tx.rollback()
        finally:
            self._tx = None

    def run_autocommit(
        self, cypher: str, params: dict[str, Any] | None = None
    ) -> list[Any]:
        # Use a SEPARATE short-lived session so we observe state from
        # outside the long-running explicit-tx session.
        if self._adapter._driver is None:  # type: ignore[attr-defined]
            raise RuntimeError("driver closed")
        with self._adapter._driver.session(database=self._adapter._database) as s:  # type: ignore[attr-defined]
            return _consume(s.run(cypher, params or {}))

    def close(self) -> None:
        try:
            if self._tx is not None:
                self._tx.rollback()
                self._tx = None
        finally:
            self._session.close()
