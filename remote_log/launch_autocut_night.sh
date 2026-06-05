#!/usr/bin/env bash
set -euo pipefail

# Night launcher tuned from the 2026-06-05 run:
# - keep the confirmed Kuzu node_degree partition-oracle bug in its own lane;
# - remove known dialect/resource-noise templates from the affected backends;
# - use short round timeouts plus an external supervisor, because timed-out
#   Python worker threads can leak C-level driver calls;
# - kill/restart a lane after repeated backend_unavailable lines instead of
#   letting a dead service produce thousands of duplicate records.

ROOT="${ROOT:-$HOME/projects/xh_project/AutoCutting/GSlicer++}"
CONDA_SH="${CONDA_SH:-$HOME/anaconda3/etc/profile.d/conda.sh}"
CONDA_ENV="${CONDA_ENV:-autocutting}"
PYTHON_BIN="${PYTHON_BIN:-python}"
RUN_ROOT="${RUN_ROOT:-$ROOT/runs/autocut_night}"

NIGHT_ITERATIONS="${NIGHT_ITERATIONS:-8000}"
NIGHT_MINUTES="${NIGHT_MINUTES:-}"
RUN_FOREVER="${RUN_FOREVER:-0}"
RESTART_DELAY_S="${RESTART_DELAY_S:-10}"
BACKEND_DOWN_BACKOFF_S="${BACKEND_DOWN_BACKOFF_S:-180}"
STALL_S="${STALL_S:-300}"
WATCH_INTERVAL_S="${WATCH_INTERVAL_S:-20}"
BACKEND_UNAVAILABLE_THRESHOLD="${BACKEND_UNAVAILABLE_THRESHOLD:-3}"
BACKEND_UNAVAILABLE_SCAN_LINES="${BACKEND_UNAVAILABLE_SCAN_LINES:-80}"

AUTOCUT_NEO4J_URI="${AUTOCUT_NEO4J_URI:-${AUTOCUT_BOLT_URI:-bolt://127.0.0.1:17687}}"
AUTOCUT_NEO4J_USER="${AUTOCUT_NEO4J_USER:-${AUTOCUT_BOLT_USER:-neo4j}}"
AUTOCUT_COMPLEX_NEO4J_URI="${AUTOCUT_COMPLEX_NEO4J_URI:-bolt://127.0.0.1:47687}"
AUTOCUT_COMPLEX_MEMGRAPH_URI="${AUTOCUT_COMPLEX_MEMGRAPH_URI:-bolt://127.0.0.1:47688}"
AUTOCUT_MEMGRAPH_URI="${AUTOCUT_MEMGRAPH_URI:-bolt://127.0.0.1:7688}"
AUTOCUT_MEMGRAPH_USER="${AUTOCUT_MEMGRAPH_USER:-}"

KUZU_NODE_DEGREE_QUERIES="node_degree"
KUZU_BASELINE_QUERIES="edge_count,triangle,two_hop_pairs,apr_two_hop,optional_partner"
NEO4J_LOSSY_QUERIES="edge_count,node_degree,optional_partner,triangle,two_hop_pairs,apr_two_hop"
NEO4J_PATH_QUERIES="path,var_path,path_multiplicity"
MEMGRAPH_LOSSY_QUERIES="edge_count,node_degree,optional_partner,triangle,two_hop_pairs,apr_two_hop"
COMPLEX_PAIR_QUERIES="optional_match,optional_partner,call_subquery,unwind_collect,pipeline_skip_limit,case_classification,coalesce_pairs,pattern_comprehension,list_predicate_path,nested_call_union"

DEFAULT_LANES=(
  "kuzu-node-degree"
  "kuzu-baseline"
  "neo4j-lossy"
  "neo4j-path-small"
  "memgraph-lossy"
  "complex-pair"
)

stamp() {
  date +"%Y-%m-%dT%H:%M:%S%z"
}

shell_quote() {
  printf "%q" "$1"
}

script_path() {
  if command -v realpath >/dev/null 2>&1; then
    realpath "$0"
  else
    readlink -f "$0"
  fi
}

lane_out_dir() {
  printf "%s/%s" "$RUN_ROOT" "$1"
}

tmux_name() {
  printf "autocut_%s" "$1" | tr -c 'A-Za-z0-9_' '_'
}

load_runtime() {
  cd "$ROOT"
  if [[ -f "$CONDA_SH" ]]; then
    # shellcheck disable=SC1090
    . "$CONDA_SH"
    conda activate "$CONDA_ENV"
  fi
  if [[ -f secrets/fuzz.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . secrets/fuzz.env
    set +a
  fi

  export AUTOCUT_BOLT_URI="${AUTOCUT_BOLT_URI:-$AUTOCUT_NEO4J_URI}"
  export AUTOCUT_BOLT_USER="${AUTOCUT_BOLT_USER:-$AUTOCUT_NEO4J_USER}"
  export AUTOCUT_BOLT_PASSWORD="${AUTOCUT_BOLT_PASSWORD:-${AUTOCUT_NEO4J_PASSWORD:-12345678}}"
  export AUTOCUT_MEMGRAPH_URI
  export AUTOCUT_MEMGRAPH_USER
  export AUTOCUT_MEMGRAPH_PASSWORD="${AUTOCUT_MEMGRAPH_PASSWORD:-}"
}

add_bounds() {
  local -n args_ref=$1
  if [[ "$RUN_FOREVER" == "1" ]]; then
    args_ref+=(--forever)
  elif [[ -n "$NIGHT_MINUTES" ]]; then
    args_ref+=(--minutes "$NIGHT_MINUTES")
  else
    args_ref+=(--iterations "$NIGHT_ITERATIONS")
  fi
}

add_common_lossy_args() {
  local -n args_ref=$1
  local out_dir=$2
  args_ref+=(
    --per-round-min 1
    --per-round-max 1
    --lossy-oracle
    --round-timeout 90
    --max-consecutive-hangs 1
    --template-timeout-strikes 3
    --triage-replays 3
    --replay-attempts 3
    --replay-min 3
    --value-profile rich
    --adaptive-feedback
    --adaptive-rate 0.30
    --noise-dir "$out_dir/noise"
    --review-dir "$out_dir/review"
  )
}

add_out_args() {
  local -n args_ref=$1
  local out_dir=$2
  args_ref+=(
    --out "$out_dir"
    --log-file "$out_dir/run.log"
  )
}

build_campaign_cmd() {
  local lane=$1
  local out_dir
  out_dir=$(lane_out_dir "$lane")
  mkdir -p "$out_dir/db" "$out_dir/noise" "$out_dir/review"

  local env_args=()
  local args=("$PYTHON_BIN" -u -m autocutting multi-fuzz)

  case "$lane" in
    kuzu-node-degree)
      add_common_lossy_args args "$out_dir"
      args+=(
        --backends kuzu
        --kuzu-path "$out_dir/db/kuzu.db"
        --queries "$KUZU_NODE_DEGREE_QUERIES"
        --master-seed "${KUZU_NODE_DEGREE_SEED:-1001}"
        --seed-min 6
        --seed-max 140
        --block-min 2
        --block-max 8
        --small-case-rate 0.08
        --strategies k-way,community,spectral,anti-bridge,edge-betweenness-high
      )
      ;;
    kuzu-baseline)
      add_common_lossy_args args "$out_dir"
      args+=(
        --backends kuzu
        --kuzu-path "$out_dir/db/kuzu.db"
        --queries "$KUZU_BASELINE_QUERIES"
        --master-seed "${KUZU_BASELINE_SEED:-1101}"
        --seed-min 6
        --seed-max 100
        --block-min 2
        --block-max 5
        --small-case-rate 0.18
        --strategies k-way,community,spectral,anti-bridge
      )
      ;;
    neo4j-lossy)
      env_args+=(
        "AUTOCUT_BOLT_URI=$AUTOCUT_NEO4J_URI"
        "AUTOCUT_BOLT_USER=$AUTOCUT_NEO4J_USER"
      )
      add_common_lossy_args args "$out_dir"
      args+=(
        --backends neo4j
        --queries "$NEO4J_LOSSY_QUERIES"
        --master-seed "${NEO4J_LOSSY_SEED:-1201}"
        --seed-min 6
        --seed-max 120
        --block-min 2
        --block-max 6
        --small-case-rate 0.12
        --strategies k-way,community,spectral,anti-bridge,edge-betweenness-high
      )
      ;;
    neo4j-path-small)
      env_args+=(
        "AUTOCUT_BOLT_URI=$AUTOCUT_NEO4J_URI"
        "AUTOCUT_BOLT_USER=$AUTOCUT_NEO4J_USER"
      )
      add_common_lossy_args args "$out_dir"
      args+=(
        --backends neo4j
        --queries "$NEO4J_PATH_QUERIES"
        --master-seed "${NEO4J_PATH_SEED:-1301}"
        --seed-min 6
        --seed-max 45
        --block-min 2
        --block-max 4
        --small-case-rate 0.35
        --strategies k-way,community,anti-bridge
      )
      ;;
    memgraph-lossy)
      env_args+=(
        "AUTOCUT_MEMGRAPH_URI=$AUTOCUT_MEMGRAPH_URI"
        "AUTOCUT_MEMGRAPH_USER=$AUTOCUT_MEMGRAPH_USER"
      )
      add_common_lossy_args args "$out_dir"
      args+=(
        --backends memgraph
        --queries "$MEMGRAPH_LOSSY_QUERIES"
        --master-seed "${MEMGRAPH_LOSSY_SEED:-1401}"
        --seed-min 6
        --seed-max 90
        --block-min 2
        --block-max 5
        --small-case-rate 0.18
        --strategies k-way,community,spectral,anti-bridge
      )
      ;;
    complex-pair)
      env_args+=(
        "AUTOCUT_BOLT_URI=$AUTOCUT_COMPLEX_NEO4J_URI"
        "AUTOCUT_BOLT_USER=$AUTOCUT_NEO4J_USER"
        "AUTOCUT_MEMGRAPH_URI=$AUTOCUT_COMPLEX_MEMGRAPH_URI"
        "AUTOCUT_MEMGRAPH_USER=$AUTOCUT_MEMGRAPH_USER"
      )
      args+=(
        --backends neo4j,memgraph
        --queries "$COMPLEX_PAIR_QUERIES"
        --per-round-min 2
        --per-round-max 2
        --planner-diff-rate 0.45
        --round-timeout 90
        --max-consecutive-hangs 1
        --template-timeout-strikes 3
        --triage-replays 3
        --no-keep-flaky
        --master-seed "${COMPLEX_PAIR_SEED:-2001}"
        --seed-min 8
        --seed-max 80
        --block-min 2
        --block-max 5
        --small-case-rate 0.20
        --value-profile rich
        --adaptive-feedback
        --adaptive-rate 0.30
        --noise-dir "$out_dir/noise"
        --review-dir "$out_dir/review"
        --strategies k-way,community,spectral,anti-bridge
      )
      ;;
    *)
      echo "unknown lane: $lane" >&2
      return 2
      ;;
  esac

  add_bounds args
  add_out_args args "$out_dir"
  printf "%q " "${env_args[@]}" "${args[@]}"
}

uri_host_port() {
  local uri=$1
  local no_scheme=${uri#*://}
  local host_port=${no_scheme%%/*}
  local host=${host_port%%:*}
  local port=${host_port##*:}
  [[ "$host" == "$port" ]] && port=7687
  printf "%s %s" "$host" "$port"
}

tcp_ready() {
  local label=$1
  local uri=$2
  local host port
  read -r host port < <(uri_host_port "$uri")
  timeout 3 bash -c "</dev/tcp/$host/$port" >/dev/null 2>&1 || {
    echo "[$(stamp)] preflight: $label not reachable at $host:$port"
    return 1
  }
}

lane_preflight() {
  local lane=$1
  [[ "${SKIP_PREFLIGHT:-0}" == "1" ]] && return 0
  case "$lane" in
    neo4j-lossy|neo4j-path-small)
      tcp_ready neo4j "$AUTOCUT_NEO4J_URI"
      ;;
    memgraph-lossy)
      tcp_ready memgraph "$AUTOCUT_MEMGRAPH_URI"
      ;;
    complex-pair)
      tcp_ready complex-neo4j "$AUTOCUT_COMPLEX_NEO4J_URI"
      tcp_ready complex-memgraph "$AUTOCUT_COMPLEX_MEMGRAPH_URI"
      ;;
    *)
      return 0
      ;;
  esac
}

terminate_child() {
  local pid=$1
  kill "$pid" 2>/dev/null || true
  sleep 5
  kill -9 "$pid" 2>/dev/null || true
}

log_mtime() {
  local path=$1
  if [[ -f "$path" ]]; then
    stat -c "%Y" "$path"
  else
    echo 0
  fi
}

consecutive_backend_unavailable() {
  local path=$1
  [[ -f "$path" ]] || {
    echo 0
    return 0
  }
  tail -n "$BACKEND_UNAVAILABLE_SCAN_LINES" "$path" | awk '
    /\[multi-fuzz\] iter=/ {
      if ($0 ~ /backend_unavailable|all backends failed \(backend_unavailable\)/) {
        count += 1
      } else {
        count = 0
      }
    }
    END { print count + 0 }
  '
}

watch_child() {
  local lane=$1
  local child_pid=$2
  local console_log=$3
  local out_dir=$4
  local reason_file="$out_dir/restart.reason"

  while kill -0 "$child_pid" 2>/dev/null; do
    sleep "$WATCH_INTERVAL_S"

    local last now age unavailable_count
    last=$(log_mtime "$console_log")
    now=$(date +%s)
    age=$((now - last))
    if (( last > 0 && age > STALL_S )); then
      echo "stall" > "$reason_file"
      echo "[$(stamp)] lane=$lane stalled ${age}s > ${STALL_S}s; killing pid=$child_pid"
      terminate_child "$child_pid"
      break
    fi

    unavailable_count=$(consecutive_backend_unavailable "$console_log")
    if (( unavailable_count >= BACKEND_UNAVAILABLE_THRESHOLD )); then
      echo "backend_unavailable" > "$reason_file"
      echo "[$(stamp)] lane=$lane saw ${unavailable_count} consecutive backend_unavailable records; killing pid=$child_pid"
      terminate_child "$child_pid"
      break
    fi
  done
}

supervise_lane() {
  local lane=$1
  load_runtime

  local out_dir console_log supervisor_log reason_file
  out_dir=$(lane_out_dir "$lane")
  console_log="$out_dir/console.log"
  supervisor_log="$out_dir/supervisor.log"
  reason_file="$out_dir/restart.reason"
  mkdir -p "$out_dir"
  echo "$$" > "$out_dir/supervisor.pid"

  exec >> "$supervisor_log" 2>&1
  echo "[$(stamp)] supervisor start lane=$lane root=$ROOT out=$out_dir"

  while true; do
    rm -f "$reason_file"
    if ! lane_preflight "$lane"; then
      echo "[$(stamp)] lane=$lane preflight failed; retry in ${BACKEND_DOWN_BACKOFF_S}s"
      sleep "$BACKEND_DOWN_BACKOFF_S"
      continue
    fi

    : > "$console_log"
    local cmd_text
    cmd_text=$(build_campaign_cmd "$lane")
    echo "[$(stamp)] lane=$lane launch: $cmd_text"

    bash -lc "$cmd_text" < /dev/null > "$console_log" 2>&1 &
    local child=$!
    echo "$child" > "$out_dir/fuzz.pid"

    watch_child "$lane" "$child" "$console_log" "$out_dir" &
    local watcher=$!

    set +e
    wait "$child"
    local rc=$?
    set -e

    kill "$watcher" 2>/dev/null || true
    wait "$watcher" 2>/dev/null || true
    rm -f "$out_dir/fuzz.pid"

    local reason=""
    [[ -f "$reason_file" ]] && reason=$(cat "$reason_file" 2>/dev/null || true)
    echo "[$(stamp)] lane=$lane exited rc=$rc reason=${reason:-none}"

    if [[ "$reason" == "backend_unavailable" ]]; then
      echo "[$(stamp)] lane=$lane backend unavailable; backoff ${BACKEND_DOWN_BACKOFF_S}s before restart"
      sleep "$BACKEND_DOWN_BACKOFF_S"
      continue
    fi
    if [[ "$reason" == "stall" || "$rc" -eq 7 ]]; then
      echo "[$(stamp)] lane=$lane restart after stall/hang in ${RESTART_DELAY_S}s"
      sleep "$RESTART_DELAY_S"
      continue
    fi
    if [[ "$RUN_FOREVER" == "1" ]]; then
      echo "[$(stamp)] lane=$lane RUN_FOREVER=1 restart in ${RESTART_DELAY_S}s"
      sleep "$RESTART_DELAY_S"
      continue
    fi

    echo "[$(stamp)] lane=$lane finite run complete; supervisor exits rc=$rc"
    exit "$rc"
  done
}

start_lane() {
  local lane=$1
  local session
  session=$(tmux_name "$lane")
  if tmux has-session -t "$session" 2>/dev/null; then
    echo "tmux session already exists: $session"
    return 0
  fi

  mkdir -p "$(lane_out_dir "$lane")"
  local sp
  sp=$(script_path)
  local cmd
  cmd="ROOT=$(shell_quote "$ROOT") RUN_ROOT=$(shell_quote "$RUN_ROOT") CONDA_SH=$(shell_quote "$CONDA_SH") CONDA_ENV=$(shell_quote "$CONDA_ENV") PYTHON_BIN=$(shell_quote "$PYTHON_BIN") NIGHT_ITERATIONS=$(shell_quote "$NIGHT_ITERATIONS") NIGHT_MINUTES=$(shell_quote "$NIGHT_MINUTES") RUN_FOREVER=$(shell_quote "$RUN_FOREVER") RESTART_DELAY_S=$(shell_quote "$RESTART_DELAY_S") BACKEND_DOWN_BACKOFF_S=$(shell_quote "$BACKEND_DOWN_BACKOFF_S") STALL_S=$(shell_quote "$STALL_S") WATCH_INTERVAL_S=$(shell_quote "$WATCH_INTERVAL_S") BACKEND_UNAVAILABLE_THRESHOLD=$(shell_quote "$BACKEND_UNAVAILABLE_THRESHOLD") AUTOCUT_NEO4J_URI=$(shell_quote "$AUTOCUT_NEO4J_URI") AUTOCUT_NEO4J_USER=$(shell_quote "$AUTOCUT_NEO4J_USER") AUTOCUT_MEMGRAPH_URI=$(shell_quote "$AUTOCUT_MEMGRAPH_URI") AUTOCUT_MEMGRAPH_USER=$(shell_quote "$AUTOCUT_MEMGRAPH_USER") AUTOCUT_COMPLEX_NEO4J_URI=$(shell_quote "$AUTOCUT_COMPLEX_NEO4J_URI") AUTOCUT_COMPLEX_MEMGRAPH_URI=$(shell_quote "$AUTOCUT_COMPLEX_MEMGRAPH_URI") bash $(shell_quote "$sp") supervise $(shell_quote "$lane")"
  tmux new-session -d -s "$session" "$cmd"
  echo "started lane=$lane session=$session out=$(lane_out_dir "$lane")"
}

stop_lane() {
  local lane=$1
  local out_dir session
  out_dir=$(lane_out_dir "$lane")
  session=$(tmux_name "$lane")

  if [[ -f "$out_dir/supervisor.pid" ]]; then
    kill "$(cat "$out_dir/supervisor.pid")" 2>/dev/null || true
    rm -f "$out_dir/supervisor.pid"
  fi
  if [[ -f "$out_dir/fuzz.pid" ]]; then
    terminate_child "$(cat "$out_dir/fuzz.pid")"
    rm -f "$out_dir/fuzz.pid"
  fi
  tmux kill-session -t "$session" 2>/dev/null || true
  echo "stopped lane=$lane session=$session"
}

status_lane() {
  local lane=$1
  local out_dir session
  out_dir=$(lane_out_dir "$lane")
  session=$(tmux_name "$lane")
  if tmux has-session -t "$session" 2>/dev/null; then
    printf "%-20s tmux=up" "$lane"
  else
    printf "%-20s tmux=down" "$lane"
  fi
  if [[ -f "$out_dir/supervisor.pid" ]] && kill -0 "$(cat "$out_dir/supervisor.pid")" 2>/dev/null; then
    printf " supervisor=%s" "$(cat "$out_dir/supervisor.pid")"
  fi
  if [[ -f "$out_dir/fuzz.pid" ]] && kill -0 "$(cat "$out_dir/fuzz.pid")" 2>/dev/null; then
    printf " fuzz=%s" "$(cat "$out_dir/fuzz.pid")"
  fi
  if [[ -f "$out_dir/run.log" ]]; then
    printf " run_log=%s" "$out_dir/run.log"
  fi
  printf "\n"
}

for_selected_lanes() {
  local action=$1
  local selected=${2:-all}
  local lanes=()
  if [[ "$selected" == "all" ]]; then
    lanes=("${DEFAULT_LANES[@]}")
  else
    lanes=("$selected")
  fi
  local lane
  for lane in "${lanes[@]}"; do
    "$action" "$lane"
  done
}

usage() {
  cat >&2 <<EOF
usage: $0 [start|stop|status] [all|lane]
       $0 supervise <lane>   # internal tmux entrypoint

lanes: ${DEFAULT_LANES[*]}

Important env overrides:
  ROOT, RUN_ROOT, PYTHON_BIN, CONDA_SH, CONDA_ENV
  NIGHT_ITERATIONS=$NIGHT_ITERATIONS, NIGHT_MINUTES, RUN_FOREVER=1
  AUTOCUT_NEO4J_URI=$AUTOCUT_NEO4J_URI
  AUTOCUT_MEMGRAPH_URI=$AUTOCUT_MEMGRAPH_URI
  AUTOCUT_COMPLEX_NEO4J_URI=$AUTOCUT_COMPLEX_NEO4J_URI
  AUTOCUT_COMPLEX_MEMGRAPH_URI=$AUTOCUT_COMPLEX_MEMGRAPH_URI

Put passwords in \$ROOT/secrets/fuzz.env or environment variables; this script
does not pass credentials as command-line flags.
EOF
}

cmd=${1:-start}
target=${2:-all}

case "$cmd" in
  start)
    for_selected_lanes start_lane "$target"
    ;;
  stop)
    for_selected_lanes stop_lane "$target"
    ;;
  status)
    for_selected_lanes status_lane "$target"
    ;;
  supervise)
    if [[ "$target" == "all" ]]; then
      echo "supervise requires one lane" >&2
      exit 2
    fi
    supervise_lane "$target"
    ;;
  help|-h|--help)
    usage
    ;;
  *)
    usage
    exit 2
    ;;
esac
