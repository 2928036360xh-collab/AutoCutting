from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="session")
def neo4j_adapter():
    """Yield a connected Neo4jAdapter or skip if Neo4j is not reachable."""
    try:
        from autocutting.adapters import Neo4jAdapter
    except ImportError as exc:  # pragma: no cover - depends on optional install
        pytest.skip(f"Neo4j adapter dependencies missing: {exc}")

    uri = os.environ.get("AUTOCUT_NEO4J_URI", "bolt://localhost:7689")
    user = os.environ.get("AUTOCUT_NEO4J_USER", "neo4j")
    password = os.environ.get("AUTOCUT_NEO4J_PASSWORD", "12345678")

    adapter = Neo4jAdapter(uri=uri, username=user, password=password)
    try:
        adapter.connect()
        adapter.run_query("RETURN 1 AS ok")
    except Exception as exc:
        pytest.skip(f"Neo4j is not reachable at {uri}: {exc}")

    yield adapter
    adapter.close()


@pytest.fixture(scope="session")
def memgraph_adapter():
    """Yield a Neo4jAdapter pointed at Memgraph (Bolt-compatible) or skip."""
    try:
        from autocutting.adapters import Neo4jAdapter
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"Bolt driver missing: {exc}")

    uri = os.environ.get("AUTOCUT_MEMGRAPH_URI", "bolt://localhost:7688")
    user = os.environ.get("AUTOCUT_MEMGRAPH_USER", "")
    password = os.environ.get("AUTOCUT_MEMGRAPH_PASSWORD", "")

    adapter = Neo4jAdapter(uri=uri, username=user, password=password)
    try:
        adapter.connect()
        adapter.run_query("RETURN 1 AS ok")
    except Exception as exc:
        pytest.skip(f"Memgraph is not reachable at {uri}: {exc}")

    yield adapter
    adapter.close()
