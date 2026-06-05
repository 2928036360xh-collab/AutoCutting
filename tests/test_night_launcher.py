from __future__ import annotations

import re
from pathlib import Path


SCRIPT = Path("remote_log/launch_autocut_night.sh")


def _script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _csv_assignment(text: str, name: str) -> set[str]:
    match = re.search(rf'^{name}="([^"]*)"', text, flags=re.MULTILINE)
    assert match is not None, f"missing {name} assignment"
    return {item.strip() for item in match.group(1).split(",") if item.strip()}


def test_kuzu_node_degree_lane_targets_confirmed_bug_surface() -> None:
    text = _script_text()

    assert _csv_assignment(text, "KUZU_NODE_DEGREE_QUERIES") == {"node_degree"}


def test_known_noise_templates_are_not_in_kuzu_or_memgraph_lossy_lanes() -> None:
    text = _script_text()
    known_kuzu_noise = {"path", "var_path", "reachable_pairs", "path_multiplicity"}

    assert not (_csv_assignment(text, "KUZU_BASELINE_QUERIES") & known_kuzu_noise)
    assert "reachable_pairs" not in _csv_assignment(text, "MEMGRAPH_LOSSY_QUERIES")


def test_night_launcher_uses_short_supervised_failure_loops() -> None:
    text = _script_text()

    assert "--round-timeout 90" in text
    assert "--max-consecutive-hangs 1" in text
    assert "--template-timeout-strikes 3" in text
    assert "--round-timeout 240" not in text
    assert "--max-consecutive-hangs 20" not in text
    assert "--template-timeout-strikes 999" not in text
    assert "STALL_S=" in text
    assert "fuzz.pid" in text
    assert "supervisor.pid" in text


def test_night_launcher_uses_env_configured_backend_endpoints() -> None:
    text = _script_text()

    assert "AUTOCUT_NEO4J_URI" in text
    assert "AUTOCUT_MEMGRAPH_URI" in text
    assert "--bolt-password 12345678" not in text
