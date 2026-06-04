#!/usr/bin/env bash
# Supervised 24/7 launcher for multi7.
# - Restarts the campaign on any non-zero exit (especially exit code 7,
#   which the campaign itself uses after N consecutive round hangs).
# - Independently watches log mtime; if no progress for STALL_S seconds the
#   monitor kills the campaign so the inner exit-restart loop fires.
set -u
cd "$(dirname "$0")/.."

LOG=fuzz_logs/multi7.log
CONSOLE=fuzz_logs/multi7.console.log
SUPERVISOR_LOG=fuzz_logs/multi7.supervisor.log
STALL_S=${STALL_S:-120}     # 2 min of silence => kill + restart
RESTART_DELAY_S=${RESTART_DELAY_S:-5}

mkdir -p fuzz_logs

stamp() { date +"%Y-%m-%dT%H:%M:%S"; }

# Backend-pair rotation: only run 2 of the 3 backends per launch so a
# single 16 GB host doesn't have to hold heap for all three Cypher engines
# at once. Combined with --max-consecutive-hangs 1, any leaked worker
# thread dies with the process within seconds, freeing its bolt connection.
PAIRS=(
  "kuzu,neo4j"
  "kuzu,memgraph"
  "neo4j,memgraph"
)
PAIR_INDEX_FILE=.pair_index

while true; do
  : > "$CONSOLE"
  pair_idx=0
  if [[ -f "$PAIR_INDEX_FILE" ]]; then
    pair_idx=$(cat "$PAIR_INDEX_FILE" 2>/dev/null || echo 0)
  fi
  pair_idx=$(( pair_idx % ${#PAIRS[@]} ))
  POOL="${PAIRS[$pair_idx]}"
  echo $(( (pair_idx + 1) % ${#PAIRS[@]} )) > "$PAIR_INDEX_FILE"
  echo "[$(stamp)] supervisor: launching campaign pool=$POOL" | tee -a "$SUPERVISOR_LOG"
  .venv/Scripts/python.exe -m autocutting multi-fuzz \
    --backends "$POOL" \
    --bolt-uri bolt://localhost:7689 --bolt-user neo4j --bolt-password 12345678 \
    --memgraph-uri bolt://localhost:7688 \
    --master-seed 7000 --forever \
    --triage-replays 2 --planner-diff-rate 1.0 \
    --per-round-min 2 --per-round-max 2 \
    --seed-min 40 --seed-max 140 \
    --round-timeout 30 --max-consecutive-hangs 1 \
    --bug-dir fuzz_bugs_multi7 --corpus fuzz_corpus_multi7.sqlite \
    --kuzu-path .kuzu_db_multi7 --log-file "$LOG" \
    < /dev/null > "$CONSOLE" 2>&1 &
  CAMPAIGN_PID=$!
  echo "[$(stamp)] supervisor: campaign pid=$CAMPAIGN_PID" | tee -a "$SUPERVISOR_LOG"

  # Stall watchdog: kill campaign if log mtime falls behind by STALL_S.
  (
    while kill -0 "$CAMPAIGN_PID" 2>/dev/null; do
      sleep 30
      if [[ -f "$LOG" ]]; then
        last=$(stat -c '%Y' "$LOG")
        now=$(date +%s)
        age=$(( now - last ))
        if (( age > STALL_S )); then
          echo "[$(stamp)] supervisor: log stalled ${age}s > ${STALL_S}s, killing pid=$CAMPAIGN_PID" \
            | tee -a "$SUPERVISOR_LOG"
          # Kill any live Windows python.exe (real-hang case) AND force-kill
          # the WSL /init wrapper (which doesn't reap when python self-exits).
          cmd.exe /c "taskkill /F /IM python.exe" >/dev/null 2>&1 || true
          kill -9 "$CAMPAIGN_PID" 2>/dev/null || true
          break
        fi
      fi
    done
  ) &
  WATCHDOG_PID=$!

  wait "$CAMPAIGN_PID"
  EXIT=$?
  kill "$WATCHDOG_PID" 2>/dev/null || true
  echo "[$(stamp)] supervisor: campaign exited code=$EXIT, restarting in ${RESTART_DELAY_S}s" \
    | tee -a "$SUPERVISOR_LOG"
  sleep "$RESTART_DELAY_S"
done
