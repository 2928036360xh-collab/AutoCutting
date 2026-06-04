#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHON_BIN=${PYTHON_BIN:-../.venv-linux/bin/python}
RUN_ROOT=${RUN_ROOT:-runs}
RESTART_DELAY_S=${RESTART_DELAY_S:-5}

if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN=${PYTHON_BIN_FALLBACK:-python}
fi

load_secrets() {
  if [[ -f secrets/fuzz.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . secrets/fuzz.env
    set +a
  fi
}

lane_running() {
  local out_dir=$1
  pgrep -af "autocutting multi-fuzz .*--out ${out_dir}" >/dev/null 2>&1
}

start_supervised() {
  local lane=$1
  local out_dir=${RUN_ROOT}/${lane}
  shift
  mkdir -p "$out_dir"
  if [[ -f "$out_dir/supervisor.pid" ]] && kill -0 "$(cat "$out_dir/supervisor.pid")" 2>/dev/null; then
    echo "[$lane] supervisor already running pid=$(cat "$out_dir/supervisor.pid")"
    return 0
  fi
  if lane_running "$out_dir"; then
    echo "[$lane] refusing to start: an existing multi-fuzz process already uses --out $out_dir" >&2
    return 1
  fi
  (
    while true; do
      echo "[$(date +%Y-%m-%dT%H:%M:%S)] launch lane=$lane out=$out_dir"
      "$PYTHON_BIN" -u -m autocutting multi-fuzz "$@" --out "$out_dir" &
      child=$!
      echo "$child" > "$out_dir/fuzz.pid"
      wait "$child"
      rc=$?
      rm -f "$out_dir/fuzz.pid"
      echo "[$(date +%Y-%m-%dT%H:%M:%S)] lane=$lane exited rc=$rc restart_in=${RESTART_DELAY_S}s"
      sleep "$RESTART_DELAY_S"
    done
  ) >> "$out_dir/supervisor.log" 2>&1 &
  echo $! > "$out_dir/supervisor.pid"
  echo "[$lane] supervisor pid=$(cat "$out_dir/supervisor.pid")"
}

stop_lane() {
  local lane=$1
  local out_dir=${RUN_ROOT}/${lane}
  if [[ -f "$out_dir/supervisor.pid" ]]; then
    kill "$(cat "$out_dir/supervisor.pid")" 2>/dev/null || true
    rm -f "$out_dir/supervisor.pid"
  fi
  if [[ -f "$out_dir/fuzz.pid" ]]; then
    kill "$(cat "$out_dir/fuzz.pid")" 2>/dev/null || true
    rm -f "$out_dir/fuzz.pid"
  fi
}

start_lane() {
  local lane=$1
  case "$lane" in
    cypher-complex)
      AUTOCUT_BOLT_URI=${AUTOCUT_CYPHER_BOLT_URI:-${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:7699}}       AUTOCUT_BOLT_USER=${AUTOCUT_CYPHER_BOLT_USER:-${AUTOCUT_BOLT_USER:-neo4j}}       AUTOCUT_BOLT_PASSWORD=${AUTOCUT_CYPHER_BOLT_PASSWORD:-${AUTOCUT_BOLT_PASSWORD:-neo4j}}       start_supervised cypher-complex         --backends neo4j,kuzu         --per-round-min 2 --per-round-max 2         --planner-diff-rate 0.25         --adaptive-feedback --adaptive-rate 0.30         --seed-min 30 --seed-max 120         --block-min 2 --block-max 5         --triage-replays 2         --round-timeout 90 --max-consecutive-hangs 1         --template-timeout-strikes 3         --value-profile rich --small-case-rate 0.08         --forever
      ;;
    cypher-heavy)
      AUTOCUT_BOLT_URI=${AUTOCUT_HEAVY_BOLT_URI:-${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:7687}}       AUTOCUT_BOLT_USER=${AUTOCUT_HEAVY_BOLT_USER:-${AUTOCUT_BOLT_USER:-neo4j}}       AUTOCUT_BOLT_PASSWORD=${AUTOCUT_HEAVY_BOLT_PASSWORD:-${AUTOCUT_BOLT_PASSWORD:-neo4j}}       AUTOCUT_MEMGRAPH_URI=${AUTOCUT_HEAVY_MEMGRAPH_URI:-${AUTOCUT_MEMGRAPH_URI:-bolt://127.0.0.1:7688}}       start_supervised cypher-heavy         --backends neo4j,memgraph         --query-suite heavy         --per-round-min 2 --per-round-max 2         --planner-diff-rate 0.75         --adaptive-feedback --adaptive-rate 0.40         --seed-min 12 --seed-max 90         --block-min 2 --block-max 6         --triage-replays 3         --round-timeout 90 --max-consecutive-hangs 1         --template-timeout-strikes 3         --value-profile rich --small-case-rate 0.20         --forever
      ;;
    path-heavy)
      AUTOCUT_BOLT_URI=${AUTOCUT_PATH_BOLT_URI:-${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:7709}}       AUTOCUT_BOLT_USER=${AUTOCUT_PATH_BOLT_USER:-${AUTOCUT_BOLT_USER:-neo4j}}       AUTOCUT_BOLT_PASSWORD=${AUTOCUT_PATH_BOLT_PASSWORD:-${AUTOCUT_BOLT_PASSWORD:-neo4j}}       start_supervised path-heavy         --backends neo4j,kuzu         --query-suite path         --per-round-min 2 --per-round-max 2         --planner-diff-rate 0.60         --adaptive-feedback --adaptive-rate 0.30         --seed-min 24 --seed-max 100         --block-min 2 --block-max 6         --triage-replays 3         --round-timeout 90 --max-consecutive-hangs 1         --template-timeout-strikes 3         --value-profile rich --small-case-rate 0.05         --forever
      ;;
    gds-partition)
      AUTOCUT_BOLT_URI=${AUTOCUT_GDS_BOLT_URI:-${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:7697}}       AUTOCUT_BOLT_USER=${AUTOCUT_GDS_BOLT_USER:-${AUTOCUT_BOLT_USER:-neo4j}}       AUTOCUT_BOLT_PASSWORD=${AUTOCUT_GDS_BOLT_PASSWORD:-${AUTOCUT_BOLT_PASSWORD:-neo4j}}       start_supervised gds-partition         --backends neo4j         --query-suite gds         --per-round-min 1 --per-round-max 1         --planner-diff-rate 0.35         --adaptive-feedback --adaptive-rate 0.30         --seed-min 40 --seed-max 260         --block-min 2 --block-max 9         --triage-replays 3         --round-timeout 90 --max-consecutive-hangs 1         --template-timeout-strikes 3         --value-profile rich --small-case-rate 0.10         --forever
      ;;
    kuzu-networkx-baseline)
      start_supervised kuzu-networkx-baseline         --backends networkx,kuzu         --queries path,triangle,aggregate,var_path         --per-round-min 2 --per-round-max 2         --adaptive-feedback --adaptive-rate 0.30         --seed-min 30 --seed-max 140         --block-min 2 --block-max 5         --triage-replays 2         --round-timeout 90 --max-consecutive-hangs 1         --template-timeout-strikes 3         --value-profile rich --small-case-rate 0.12         --forever
      ;;
    *)
      echo "unknown lane: $lane" >&2
      return 2
      ;;
  esac
}

usage() {
  echo "usage: $0 start|stop cypher-complex|cypher-heavy|path-heavy|gds-partition|kuzu-networkx-baseline|all" >&2
}

cmd=${1:-}
lane=${2:-}
if [[ -z "$cmd" || -z "$lane" ]]; then
  usage
  exit 2
fi

load_secrets

case "$cmd:$lane" in
  start:all)
    start_lane cypher-complex
    start_lane cypher-heavy
    start_lane path-heavy
    start_lane gds-partition
    start_lane kuzu-networkx-baseline
    ;;
  stop:all)
    stop_lane cypher-complex
    stop_lane cypher-heavy
    stop_lane path-heavy
    stop_lane gds-partition
    stop_lane kuzu-networkx-baseline
    ;;
  start:*)
    start_lane "$lane"
    ;;
  stop:*)
    stop_lane "$lane"
    ;;
  *)
    usage
    exit 2
    ;;
esac
