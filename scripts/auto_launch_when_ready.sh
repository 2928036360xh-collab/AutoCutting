#!/usr/bin/env bash
# Poll each backend's port; once it accepts TCP, spawn a fuzz worker (one
# per backend, detached) using run_parallel_fuzz.sh so all per-backend
# settings (URI, corpus, bug-dir, log) are consistent.
#
# Usage:
#   bash scripts/auto_launch_when_ready.sh
#
# Set BACKENDS env var to override (default: neo4j memgraph falkordb).
# Set MASTER_SEED env var to override (default: 20260504).
# Stops polling after MAX_WAIT_SECONDS (default: 86400, 24h).

set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

BACKENDS=${BACKENDS:-"neo4j memgraph falkordb"}
MASTER_SEED=${MASTER_SEED:-20260504}
MAX_WAIT_SECONDS=${MAX_WAIT_SECONDS:-86400}

probe_port() {
    local host=$1 port=$2
    timeout 2 bash -c "</dev/tcp/$host/$port" 2>/dev/null
}

is_alive() {
    case "$1" in
        neo4j) probe_port 127.0.0.1 7689;;
        memgraph) probe_port 127.0.0.1 7688;;
        falkordb) probe_port 127.0.0.1 6379;;
        *) return 1;;
    esac
}

declare -A LAUNCHED
START_TS=$(date +%s)
SEED=$MASTER_SEED

echo "[auto-launch] watching backends: $BACKENDS"
while true; do
    NOW=$(date +%s)
    if (( NOW - START_TS > MAX_WAIT_SECONDS )); then
        echo "[auto-launch] timeout reached, exiting"
        break
    fi
    pending=0
    for b in $BACKENDS; do
        if [[ -n "${LAUNCHED[$b]:-}" ]]; then continue; fi
        pending=$((pending+1))
        if is_alive "$b"; then
            echo "[auto-launch] $b is up, spawning worker (seed=$SEED)"
            nohup bash "$SCRIPT_DIR/run_parallel_fuzz.sh" \
                --backends "$b" \
                --master-seed "$SEED" \
                --minutes 1440 \
                --inline-triage --triage-replays 3 \
                --differential \
                > "fuzz_logs/auto_${b}.parent.log" 2>&1 &
            LAUNCHED[$b]=$!
            SEED=$((SEED+1))
            sleep 2
        fi
    done
    if (( pending == 0 )); then
        echo "[auto-launch] all backends launched: ${!LAUNCHED[*]}"
        break
    fi
    sleep 10
done

echo "[auto-launch] launched workers: ${!LAUNCHED[*]}"
