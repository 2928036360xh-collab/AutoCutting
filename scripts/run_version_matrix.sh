#!/usr/bin/env bash
# Multi-backend, multi-version matrix runner for the AutoCutting lossy lane.
#
# Each invocation runs ONE backend at ONE version. Spin up several shells
# in parallel for different (backend, version) pairs, each with a distinct
# PORT and OUT_DIR.
#
# Usage examples:
#   BACKEND=neo4j    NEO4J_VERSION=5.18   PORT=37687 HTTP_PORT=37474 ./scripts/run_version_matrix.sh --minutes 30
#   BACKEND=memgraph MEMGRAPH_VERSION=2.18.0 PORT=37688           ./scripts/run_version_matrix.sh --minutes 30
#   BACKEND=falkordb FALKOR_VERSION=v4.0.0    PORT=36379          ./scripts/run_version_matrix.sh --minutes 30
#   BACKEND=kuzu     KUZU_VERSION=0.7.1                            ./scripts/run_version_matrix.sh --minutes 30
#
# Per-backend persistence:
#   neo4j / memgraph / falkordb: container holds the DB; review/bugs/noise/db/corpus.sqlite
#       all saved under OUT_DIR.
#   kuzu: embedded DB written to /tmp/kuzu_matrix_<ver>_<pid> and REMOVED on exit
#       (DB files are large and not interesting to keep across runs).
#
# Kuzu version switching uses a per-version venv at
#       ${KUZU_VENV_ROOT}/.venv-kuzu-<KUZU_VERSION>
# Bootstrap with KUZU_AUTOSETUP=1 to auto-create + pip install on first use.
#
# Required env / defaults are listed near each BACKEND branch below.
set -euo pipefail

BACKEND="${BACKEND:?set BACKEND to one of: neo4j, memgraph, falkordb, kuzu}"
PROJECT_ROOT="${PROJECT_ROOT:-/home/user/projects/xh_project/AutoCutting}"
GSLICER_DIR="${GSLICER_DIR:-${PROJECT_ROOT}/GSlicer++}"
DEFAULT_PYTHON="${PROJECT_ROOT}/.venv-linux/bin/python"
PYTHON="${PYTHON:-$DEFAULT_PYTHON}"

# Default lossy template set (drop GDS; per-version plugin availability varies).
DEFAULT_QUERIES="path,var_path,triangle,two_hop_pairs,apr_two_hop,edge_count,bowtie_count,shortest_path_len,reachable_pairs,node_degree,optional_partner,path_multiplicity"
QUERIES="${QUERIES:-$DEFAULT_QUERIES}"

DURATION_ARGS=("$@")
if ! printf '%s\n' "${DURATION_ARGS[@]:-}" | grep -qE -- '--minutes|--iterations|--forever'; then
    DURATION_ARGS+=("--minutes" "30")
fi

# Wait for a TCP port to accept connections (max ~120s).
wait_for_port() {
    local host="$1" port="$2" name="$3"
    echo "[matrix] waiting for $name on ${host}:${port}..." >&2
    for _ in $(seq 1 60); do
        if (echo > "/dev/tcp/${host}/${port}") 2>/dev/null; then
            sleep 4; return 0
        fi
        sleep 2
    done
    echo "[matrix] ERROR: $name did not become ready on ${host}:${port}" >&2
    return 1
}

case "$BACKEND" in
########################################################################
neo4j)
    NEO4J_VERSION="${NEO4J_VERSION:?set NEO4J_VERSION (e.g. 5.15 / 5.18 / 5.26)}"
    PORT="${PORT:?set PORT (bolt, e.g. 37687)}"
    HTTP_PORT="${HTTP_PORT:-$((PORT - 213))}"
    PASSWORD="${PASSWORD:-12345678}"
    IMAGE="${IMAGE:-neo4j:${NEO4J_VERSION}}"
    CONTAINER="autocutting-neo4j-v${NEO4J_VERSION//./_}-${PORT}"
    OUT_DIR="${OUT_DIR:-${GSLICER_DIR}/fuzz_runs/matrix_neo4j_v${NEO4J_VERSION}_$(date +%Y%m%d_%H%M%S)}"

    if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
        docker ps --format '{{.Names}}' | grep -qx "$CONTAINER" \
            || { echo "[matrix] starting $CONTAINER" >&2; docker start "$CONTAINER" >/dev/null; }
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
    wait_for_port 127.0.0.1 "$PORT" "neo4j $NEO4J_VERSION"

    mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/review" "$OUT_DIR/db"
    {
        echo "backend=neo4j"
        echo "version=$NEO4J_VERSION"
        echo "image=$IMAGE"
        echo "container=$CONTAINER"
        echo "bolt_port=$PORT"
        echo "started_at=$(date -Iseconds)"
    } > "$OUT_DIR/backend_version.txt"

    exec "$PYTHON" -m autocutting multi-fuzz \
        --backends neo4j \
        --bolt-uri "bolt://127.0.0.1:${PORT}" \
        --bolt-user neo4j \
        --bolt-password "$PASSWORD" \
        --queries "$QUERIES" \
        --per-round-min 1 --per-round-max 1 \
        --seed-min 6 --seed-max 80 --block-min 2 --block-max 5 \
        --value-profile rich --small-case-rate 0.25 \
        --round-timeout 90 --max-consecutive-hangs 1 \
        --lossy-oracle --replay-attempts 3 --replay-min 3 \
        --bug-dir "$OUT_DIR/bugs" --noise-dir "$OUT_DIR/noise" --review-dir "$OUT_DIR/review" \
        --corpus "$OUT_DIR/db/corpus.sqlite" --log-file "$OUT_DIR/fuzz.log" \
        "${DURATION_ARGS[@]}"
    ;;

########################################################################
memgraph)
    MEMGRAPH_VERSION="${MEMGRAPH_VERSION:?set MEMGRAPH_VERSION (e.g. 2.18.0)}"
    MEMGRAPH_IMAGE_REPO="${MEMGRAPH_IMAGE_REPO:-memgraph/memgraph-mage}"
    PORT="${PORT:?set PORT (bolt, e.g. 37688)}"
    IMAGE="${IMAGE:-${MEMGRAPH_IMAGE_REPO}:${MEMGRAPH_VERSION}}"
    CONTAINER="autocutting-memgraph-v${MEMGRAPH_VERSION//./_}-${PORT}"
    OUT_DIR="${OUT_DIR:-${GSLICER_DIR}/fuzz_runs/matrix_memgraph_v${MEMGRAPH_VERSION}_$(date +%Y%m%d_%H%M%S)}"

    if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
        docker ps --format '{{.Names}}' | grep -qx "$CONTAINER" \
            || { echo "[matrix] starting $CONTAINER" >&2; docker start "$CONTAINER" >/dev/null; }
    else
        echo "[matrix] launching $IMAGE as $CONTAINER on bolt://127.0.0.1:${PORT}" >&2
        docker run -d --name "$CONTAINER" \
            -p "127.0.0.1:${PORT}:7687" \
            "$IMAGE" >/dev/null
    fi
    wait_for_port 127.0.0.1 "$PORT" "memgraph $MEMGRAPH_VERSION"

    mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/review" "$OUT_DIR/db"
    {
        echo "backend=memgraph"
        echo "version=$MEMGRAPH_VERSION"
        echo "image=$IMAGE"
        echo "container=$CONTAINER"
        echo "bolt_port=$PORT"
        echo "started_at=$(date -Iseconds)"
    } > "$OUT_DIR/backend_version.txt"

    exec "$PYTHON" -m autocutting multi-fuzz \
        --backends memgraph \
        --memgraph-uri "bolt://127.0.0.1:${PORT}" \
        --queries "$QUERIES" \
        --per-round-min 1 --per-round-max 1 \
        --seed-min 6 --seed-max 80 --block-min 2 --block-max 5 \
        --value-profile rich --small-case-rate 0.25 \
        --round-timeout 90 --max-consecutive-hangs 1 \
        --lossy-oracle --replay-attempts 3 --replay-min 3 \
        --bug-dir "$OUT_DIR/bugs" --noise-dir "$OUT_DIR/noise" --review-dir "$OUT_DIR/review" \
        --corpus "$OUT_DIR/db/corpus.sqlite" --log-file "$OUT_DIR/fuzz.log" \
        "${DURATION_ARGS[@]}"
    ;;

########################################################################
falkordb)
    FALKOR_VERSION="${FALKOR_VERSION:?set FALKOR_VERSION (e.g. v4.0.0)}"
    PORT="${PORT:?set PORT (redis, e.g. 36379)}"
    PASSWORD="${PASSWORD:-}"
    IMAGE="${IMAGE:-falkordb/falkordb:${FALKOR_VERSION}}"
    CONTAINER="autocutting-falkordb-v${FALKOR_VERSION//./_}-${PORT}"
    GRAPH_NAME="${GRAPH_NAME:-autocut_matrix}"
    OUT_DIR="${OUT_DIR:-${GSLICER_DIR}/fuzz_runs/matrix_falkordb_v${FALKOR_VERSION}_$(date +%Y%m%d_%H%M%S)}"

    if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
        docker ps --format '{{.Names}}' | grep -qx "$CONTAINER" \
            || { echo "[matrix] starting $CONTAINER" >&2; docker start "$CONTAINER" >/dev/null; }
    else
        echo "[matrix] launching $IMAGE as $CONTAINER on 127.0.0.1:${PORT}" >&2
        docker run -d --name "$CONTAINER" \
            -p "127.0.0.1:${PORT}:6379" \
            "$IMAGE" >/dev/null
    fi
    wait_for_port 127.0.0.1 "$PORT" "falkordb $FALKOR_VERSION"

    mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/review" "$OUT_DIR/db"
    {
        echo "backend=falkordb"
        echo "version=$FALKOR_VERSION"
        echo "image=$IMAGE"
        echo "container=$CONTAINER"
        echo "redis_port=$PORT"
        echo "started_at=$(date -Iseconds)"
    } > "$OUT_DIR/backend_version.txt"

    falkor_args=(--falkor-host 127.0.0.1 --falkor-port "$PORT" --falkor-graph "$GRAPH_NAME")
    [[ -n "$PASSWORD" ]] && falkor_args+=(--falkor-password "$PASSWORD")

    exec "$PYTHON" -m autocutting multi-fuzz \
        --backends falkordb \
        "${falkor_args[@]}" \
        --queries "$QUERIES" \
        --per-round-min 1 --per-round-max 1 \
        --seed-min 6 --seed-max 80 --block-min 2 --block-max 5 \
        --value-profile rich --small-case-rate 0.25 \
        --round-timeout 90 --max-consecutive-hangs 1 \
        --lossy-oracle --replay-attempts 3 --replay-min 3 \
        --bug-dir "$OUT_DIR/bugs" --noise-dir "$OUT_DIR/noise" --review-dir "$OUT_DIR/review" \
        --corpus "$OUT_DIR/db/corpus.sqlite" --log-file "$OUT_DIR/fuzz.log" \
        "${DURATION_ARGS[@]}"
    ;;

########################################################################
kuzu)
    KUZU_VERSION="${KUZU_VERSION:?set KUZU_VERSION (e.g. 0.7.1, 0.8.2, 0.11.3)}"
    KUZU_VENV_ROOT="${KUZU_VENV_ROOT:-${PROJECT_ROOT}}"
    KUZU_VENV="${KUZU_VENV_ROOT}/.venv-kuzu-${KUZU_VERSION}"
    OUT_DIR="${OUT_DIR:-${GSLICER_DIR}/fuzz_runs/matrix_kuzu_v${KUZU_VERSION}_$(date +%Y%m%d_%H%M%S)}"

    # Kuzu DB lives in /tmp and is removed on exit (do not persist).
    KUZU_DB="/tmp/kuzu_matrix_${KUZU_VERSION//./_}_$$"
    trap 'rm -rf "$KUZU_DB" 2>/dev/null || true' EXIT INT TERM

    if [[ ! -x "${KUZU_VENV}/bin/python" ]]; then
        if [[ "${KUZU_AUTOSETUP:-0}" != "1" ]]; then
            echo "[matrix] kuzu venv missing: $KUZU_VENV" >&2
            echo "[matrix] re-run with KUZU_AUTOSETUP=1 to bootstrap, or create it manually:" >&2
            echo "  python -m venv $KUZU_VENV" >&2
            echo "  $KUZU_VENV/bin/pip install kuzu==${KUZU_VERSION}" >&2
            echo "  $KUZU_VENV/bin/pip install -e ${GSLICER_DIR}" >&2
            exit 2
        fi
        echo "[matrix] bootstrapping $KUZU_VENV (kuzu==${KUZU_VERSION})..." >&2
        python3 -m venv "$KUZU_VENV"
        "$KUZU_VENV/bin/pip" install --quiet --upgrade pip
        "$KUZU_VENV/bin/pip" install --quiet "kuzu==${KUZU_VERSION}"
        "$KUZU_VENV/bin/pip" install --quiet -e "$GSLICER_DIR"
    fi
    PYTHON="$KUZU_VENV/bin/python"

    INSTALLED_VERSION="$("$PYTHON" -c 'import kuzu; print(kuzu.__version__)' 2>&1 || echo unknown)"
    mkdir -p "$OUT_DIR/bugs" "$OUT_DIR/noise" "$OUT_DIR/review" "$OUT_DIR/db"
    {
        echo "backend=kuzu"
        echo "version=$KUZU_VERSION"
        echo "installed_version=$INSTALLED_VERSION"
        echo "venv=$KUZU_VENV"
        echo "kuzu_db=$KUZU_DB"
        echo "kuzu_db_persisted=false"
        echo "started_at=$(date -Iseconds)"
    } > "$OUT_DIR/backend_version.txt"

    "$PYTHON" -m autocutting multi-fuzz \
        --backends kuzu \
        --kuzu-path "$KUZU_DB" \
        --queries "$QUERIES" \
        --per-round-min 1 --per-round-max 1 \
        --seed-min 6 --seed-max 80 --block-min 2 --block-max 5 \
        --value-profile rich --small-case-rate 0.25 \
        --round-timeout 90 --max-consecutive-hangs 1 \
        --lossy-oracle --replay-attempts 3 --replay-min 3 \
        --bug-dir "$OUT_DIR/bugs" --noise-dir "$OUT_DIR/noise" --review-dir "$OUT_DIR/review" \
        --corpus "$OUT_DIR/db/corpus.sqlite" --log-file "$OUT_DIR/fuzz.log" \
        "${DURATION_ARGS[@]}"
    rc=$?
    echo "[matrix] kuzu run done (rc=$rc), removing $KUZU_DB"
    exit "$rc"
    ;;

*)
    echo "Unknown BACKEND: $BACKEND (expected neo4j|memgraph|falkordb|kuzu)" >&2
    exit 64
    ;;
esac
