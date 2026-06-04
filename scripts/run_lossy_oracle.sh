#!/usr/bin/env bash
# Lossy partition-oracle fuzz lane (P2 acceptance config, 4-backend).
#
# Per-backend lossy oracle: each participating backend is judged
# independently (full graph vs block subgraphs), NO cross-backend
# comparison for lossy templates. Small graphs (n=6..80), 2..5 blocks,
# rich values with 25% small-case rate. Templates drawn from
# LOSSY_ORACLE_TEMPLATES:
#   path, var_path, triangle, two_hop_pairs, apr_two_hop,
#   edge_count, bowtie_count, gds_wcc, gds_triangle_count.
#
# Per-template backend gating (autocutting.fuzz.multi_registry):
#   * path/var_path/triangle/two_hop_pairs/apr_two_hop/bowtie_count →
#     PATTERN_MULTIPLICITY backends (neo4j, memgraph, kuzu); FalkorDB
#     auto-dropped — it collapses multi-relationship pattern matches.
#   * edge_count → all 4 backends (FalkorDB included).
#   * gds_wcc / gds_triangle_count → neo4j + memgraph only (GDS / MAGE).
#
# Usage:
#   ./scripts/run_lossy_oracle.sh                # forever
#   ./scripts/run_lossy_oracle.sh --minutes 30   # bounded smoke run
#
# Environment overrides:
#   OUT_DIR   (default: fuzz_runs/lossy_oracle)
#   QUERIES   (default: full lossy template set)
#   BACKENDS  (default: neo4j,memgraph,kuzu,falkordb)
#   AUTOCUT_BOLT_URI / USER / PASSWORD          → Neo4j (lossy container)
#   AUTOCUT_MEMGRAPH_URI / USER / PASSWORD      → Memgraph MAGE
#   AUTOCUT_KUZU_PATH                           → Kuzu embedded DB path
#   AUTOCUT_FALKOR_HOST / PORT / GRAPH / PASSWORD → FalkorDB
set -euo pipefail

OUT_DIR="${OUT_DIR:-fuzz_runs/lossy_oracle}"
QUERIES="${QUERIES:-path,var_path,triangle,two_hop_pairs,apr_two_hop,edge_count,bowtie_count,shortest_path_len,reachable_pairs,node_degree,optional_partner,path_multiplicity,gds_wcc,gds_triangle_count}"
BACKENDS="${BACKENDS:-neo4j,memgraph,kuzu,falkordb}"

export AUTOCUT_BOLT_URI="${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:17687}"
export AUTOCUT_BOLT_USER="${AUTOCUT_BOLT_USER:-neo4j}"
export AUTOCUT_BOLT_PASSWORD="${AUTOCUT_BOLT_PASSWORD:-12345678}"
export AUTOCUT_MEMGRAPH_URI="${AUTOCUT_MEMGRAPH_URI:-bolt://127.0.0.1:7688}"
export AUTOCUT_MEMGRAPH_USER="${AUTOCUT_MEMGRAPH_USER:-}"
export AUTOCUT_MEMGRAPH_PASSWORD="${AUTOCUT_MEMGRAPH_PASSWORD:-}"

# Kuzu uses an embedded file; one per run dir keeps lossy lane isolated.
export AUTOCUT_KUZU_PATH="${AUTOCUT_KUZU_PATH:-${OUT_DIR}/db/kuzu_lossy.db}"

# FalkorDB defaults to the dedicated container on 16379.
export AUTOCUT_FALKOR_HOST="${AUTOCUT_FALKOR_HOST:-127.0.0.1}"
export AUTOCUT_FALKOR_PORT="${AUTOCUT_FALKOR_PORT:-16379}"
export AUTOCUT_FALKOR_GRAPH="${AUTOCUT_FALKOR_GRAPH:-autocut_lossy}"
export AUTOCUT_FALKOR_PASSWORD="${AUTOCUT_FALKOR_PASSWORD:-}"

mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/db"

extra_args=("$@")
if ! printf '%s\n' "${extra_args[@]:-}" | grep -qE -- '--minutes|--iterations|--forever'; then
    extra_args+=("--forever")
fi

exec "${PYTHON:-python}" -m autocutting multi-fuzz \
    --backends "$BACKENDS" \
    --queries "$QUERIES" \
    --per-round-min 1 --per-round-max 1 \
    --seed-min 6 --seed-max 80 \
    --block-min 2 --block-max 5 \
    --value-profile rich \
    --small-case-rate 0.25 \
    --round-timeout 60 \
    --max-consecutive-hangs 1 \
    --lossy-oracle \
    --replay-attempts 3 \
    --replay-min 3 \
    --bug-dir "$OUT_DIR/bugs" \
    --noise-dir "$OUT_DIR/noise" \
    --corpus "$OUT_DIR/db/corpus.sqlite" \
    --log-file "$OUT_DIR/fuzz.log" \
    "${extra_args[@]}"
