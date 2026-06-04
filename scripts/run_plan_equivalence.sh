#!/usr/bin/env bash
# Phase 3-a plan-equivalence fuzz lane (multi-backend per-round bag check).
#
# Same exclusive-container discipline as run_lossy_oracle.sh: do NOT run two
# instances of this script (or this + run_lossy_oracle.sh) against the same
# Neo4j / Memgraph / FalkorDB container — concurrent load_graph() calls
# will corrupt each other's graph state mid-round and produce floods of
# false positives.
set -euo pipefail

OUT_DIR="${OUT_DIR:-fuzz_runs/plan_equivalence}"
BACKENDS="${BACKENDS:-neo4j,kuzu,falkordb}"

export AUTOCUT_BOLT_URI="${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:17687}"
export AUTOCUT_BOLT_USER="${AUTOCUT_BOLT_USER:-neo4j}"
export AUTOCUT_BOLT_PASSWORD="${AUTOCUT_BOLT_PASSWORD:-12345678}"
export AUTOCUT_MEMGRAPH_URI="${AUTOCUT_MEMGRAPH_URI:-bolt://127.0.0.1:7688}"
export AUTOCUT_MEMGRAPH_USER="${AUTOCUT_MEMGRAPH_USER:-}"
export AUTOCUT_MEMGRAPH_PASSWORD="${AUTOCUT_MEMGRAPH_PASSWORD:-}"
export AUTOCUT_KUZU_PATH="${AUTOCUT_KUZU_PATH:-${OUT_DIR}/db/kuzu_plan_eq.db}"
export AUTOCUT_FALKOR_HOST="${AUTOCUT_FALKOR_HOST:-127.0.0.1}"
export AUTOCUT_FALKOR_PORT="${AUTOCUT_FALKOR_PORT:-16379}"
export AUTOCUT_FALKOR_GRAPH="${AUTOCUT_FALKOR_GRAPH:-autocut_plan_eq}"
export AUTOCUT_FALKOR_PASSWORD="${AUTOCUT_FALKOR_PASSWORD:-}"

mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/db"

extra_args=("$@")
if ! printf '%s\n' "${extra_args[@]:-}" | grep -qE -- '--minutes|--iterations|--forever'; then
    extra_args+=("--forever")
fi

exec "${PYTHON:-python}" -m autocutting plan-equivalence-fuzz \
    --backends "$BACKENDS" \
    --bug-dir "$OUT_DIR/bugs" \
    --noise-dir "$OUT_DIR/noise" \
    --log-file "$OUT_DIR/fuzz.log" \
    "${extra_args[@]}"
