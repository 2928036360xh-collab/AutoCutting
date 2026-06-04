#!/usr/bin/env bash
# Neo4j version-matrix PoC for lossy oracle.
#
# Spins up (or reuses) a dedicated Neo4j container at a specified version
# on a dedicated port, then runs the lossy partition-oracle lane against
# it. Each version writes to its own run dir so bugs/review/noise stay
# segregated by version.
#
# Usage:
#   ./scripts/run_version_matrix_neo4j.sh                       # 5.26 LTS, --minutes 30
#   NEO4J_VERSION=5.18 PORT=37687 ./scripts/run_version_matrix_neo4j.sh
#   NEO4J_VERSION=5.15 PORT=47687 ./scripts/run_version_matrix_neo4j.sh --forever
#
# Suggested matrix (run sequentially or in parallel with distinct PORTs):
#   5.26 (latest LTS)  -> PORT=27687
#   5.18               -> PORT=37687
#   5.15 (older LTS)   -> PORT=47687
#
# Notes:
#   * Container name encodes version: autocutting-neo4j-v<ver>-<port>.
#   * Re-running with the same VERSION/PORT reuses the container.
#   * No GDS plugin pre-installed; if needed set NEO4J_PLUGINS='["graph-data-science"]'.
#   * Run dir name encodes version so review/ and bugs/ are version-tagged.
set -euo pipefail

NEO4J_VERSION="${NEO4J_VERSION:-5.26}"
PORT="${PORT:-27687}"
HTTP_PORT="${HTTP_PORT:-$((PORT - 213))}"   # 27687 -> 27474
PASSWORD="${PASSWORD:-12345678}"
IMAGE="${IMAGE:-neo4j:${NEO4J_VERSION}}"
CONTAINER="autocutting-neo4j-v${NEO4J_VERSION//./_}-${PORT}"

OUT_DIR="${OUT_DIR:-fuzz_runs/lossy_neo4j_v${NEO4J_VERSION}_$(date +%Y%m%d_%H%M%S)}"
QUERIES="${QUERIES:-path,var_path,triangle,two_hop_pairs,apr_two_hop,edge_count,bowtie_count,shortest_path_len,reachable_pairs,node_degree,optional_partner,path_multiplicity}"
DURATION_ARGS=("$@")
if ! printf '%s\n' "${DURATION_ARGS[@]:-}" | grep -qE -- '--minutes|--iterations|--forever'; then
    DURATION_ARGS+=("--minutes" "30")
fi

# 1. Start (or reuse) container ------------------------------------------
if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
        echo "[matrix] starting existing container $CONTAINER" >&2
        docker start "$CONTAINER" >/dev/null
    else
        echo "[matrix] reusing running container $CONTAINER" >&2
    fi
else
    echo "[matrix] launching $IMAGE as $CONTAINER on bolt://127.0.0.1:${PORT}" >&2
    docker run -d --name "$CONTAINER" \
        -p "127.0.0.1:${PORT}:7687" \
        -p "127.0.0.1:${HTTP_PORT}:7474" \
        -e NEO4J_AUTH="neo4j/${PASSWORD}" \
        -e NEO4J_dbms_memory_heap_max__size=512m \
        -e NEO4J_dbms_memory_pagecache_size=256m \
        "$IMAGE" >/dev/null
fi

# 2. Wait for bolt readiness ---------------------------------------------
echo "[matrix] waiting for $CONTAINER bolt port $PORT to accept connections..." >&2
for i in $(seq 1 60); do
    if (echo > /dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; then
        # extra grace period for Neo4j auth init
        sleep 4
        break
    fi
    sleep 2
done

# 3. Record version banner -----------------------------------------------
mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/review" "$OUT_DIR/db"
{
    echo "neo4j_version=$NEO4J_VERSION"
    echo "image=$IMAGE"
    echo "container=$CONTAINER"
    echo "bolt_port=$PORT"
    echo "started_at=$(date -Iseconds)"
} > "$OUT_DIR/backend_version.txt"

# 4. Configure adapter env -----------------------------------------------
export AUTOCUT_BOLT_URI="bolt://127.0.0.1:${PORT}"
export AUTOCUT_BOLT_USER="neo4j"
export AUTOCUT_BOLT_PASSWORD="$PASSWORD"

# 5. Launch the lossy lane ------------------------------------------------
PYTHON="${PYTHON:-/home/user/projects/xh_project/AutoCutting/.venv-linux/bin/python}"

exec "$PYTHON" -m autocutting multi-fuzz \
    --backends neo4j \
    --bolt-uri "$AUTOCUT_BOLT_URI" --bolt-user "$AUTOCUT_BOLT_USER" --bolt-password "$AUTOCUT_BOLT_PASSWORD" \
    --queries "$QUERIES" \
    --per-round-min 1 --per-round-max 1 \
    --seed-min 6 --seed-max 80 \
    --block-min 2 --block-max 5 \
    --value-profile rich \
    --small-case-rate 0.25 \
    --round-timeout 90 \
    --max-consecutive-hangs 1 \
    --lossy-oracle \
    --replay-attempts 3 \
    --replay-min 3 \
    --bug-dir "$OUT_DIR/bugs" \
    --noise-dir "$OUT_DIR/noise" \
    --review-dir "$OUT_DIR/review" \
    --corpus "$OUT_DIR/db/corpus.sqlite" \
    --log-file "$OUT_DIR/fuzz.log" \
    "${DURATION_ARGS[@]}"
