#!/usr/bin/env bash
# Launch one fuzz subprocess per backend, all sharing the same master seed.
#
# Per-backend connection settings are chosen by the script (NOT by a single
# global --bolt-uri) so multiple workers do NOT trample each other on the
# same server. Mapping:
#
#   neo4j     bolt://localhost:7689  user=neo4j pass=$NEO4J_PASS (default 12345678)
#   memgraph  bolt://localhost:7688  user="" pass="" (no auth)
#   falkordb  redis://localhost:6379 graph=autocut_<pid>
#   kuzu      embedded ./.kuzu_db_<ts>_kuzu (per-worker isolation)
#   networkx  in-process
#
# Usage:
#   bash scripts/run_parallel_fuzz.sh \
#       --backends neo4j,memgraph,falkordb,kuzu \
#       --master-seed 20260429 --minutes 1440 \
#       --inline-triage --triage-replays 3 --differential

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

if [[ -z "${PY:-}" ]]; then
    if [[ -x ".venv/Scripts/python.exe" ]]; then
        PY=".venv/Scripts/python.exe"
    elif [[ -x ".venv/bin/python" ]]; then
        PY=".venv/bin/python"
    else
        PY="$(command -v python3 || command -v python)"
    fi
fi

NEO4J_PASS="${NEO4J_PASS:-12345678}"
BACKENDS=""
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --backends) BACKENDS="$2"; shift 2;;
        *) EXTRA_ARGS+=("$1"); shift;;
    esac
done

if [[ -z "$BACKENDS" ]]; then
    echo "usage: $0 --backends b1,b2,... [extra fuzz args]" >&2
    exit 2
fi

mkdir -p fuzz_logs
TS=$(date -u +%Y%m%d_%H%M%S)
PIDS=()

cleanup() {
    echo
    echo "[parallel-fuzz] terminating ${#PIDS[@]} workers..."
    for pid in "${PIDS[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
    wait
    exit 130
}
trap cleanup INT TERM

echo "[parallel-fuzz] repo=$REPO_ROOT python=$PY ts=$TS"

IFS=',' read -ra ARR <<< "$BACKENDS"
for backend in "${ARR[@]}"; do
    backend=$(echo "$backend" | xargs)
    [[ -z "$backend" ]] && continue

    log_path="fuzz_logs/${backend}_${TS}.log"
    corpus_path="./fuzz_corpus_${backend}.sqlite"
    bug_dir="./fuzz_bugs_${backend}"

    backend_args=()
    case "$backend" in
        neo4j)
            backend_args+=(--bolt-uri bolt://localhost:7689 --bolt-user neo4j --bolt-password "$NEO4J_PASS");;
        memgraph)
            backend_args+=(--bolt-uri bolt://localhost:7688 --bolt-user "" --bolt-password "");;
        falkordb)
            backend_args+=(--falkor-host localhost --falkor-port 6379 --falkor-graph "autocut_$$");;
        kuzu)
            kuzu_path="./.kuzu_db_${TS}_kuzu"
            rm -rf "$kuzu_path"
            backend_args+=(--kuzu-path "$kuzu_path");;
        networkx) ;;
        *) echo "[parallel-fuzz] WARN unknown backend $backend";;
    esac

    echo "[parallel-fuzz] spawn backend=${backend} log=${log_path}"
    PYTHONPATH=src "$PY" -m autocutting fuzz \
        --backends "$backend" \
        --corpus "$corpus_path" \
        --bug-dir "$bug_dir" \
        --log-file "$log_path" \
        "${backend_args[@]}" \
        "${EXTRA_ARGS[@]}" \
        > "${log_path}.stdout" 2>&1 &
    PIDS+=($!)
done

echo "[parallel-fuzz] PIDs: ${PIDS[*]}"
echo "[parallel-fuzz] tail any log: tail -f fuzz_logs/<backend>_${TS}.log"
wait
