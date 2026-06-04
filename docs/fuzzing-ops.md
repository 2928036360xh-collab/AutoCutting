# Fuzzing Operations

This page is the operator playbook for the next AutoCutting multi-fuzz round. Do not use it to interrupt currently running campaigns unless you intentionally started those campaigns with the pid files described below.

## Lanes

- `cypher-complex`: Neo4j + Kuzu differential coverage for bounded Cypher templates. This is the broad correctness lane for filters, aggregation, optional matches, pipeline/order/limit, subquery, APR, and planner-diff behavior.
- `path-heavy`: Neo4j + Kuzu path-template lane. It isolates variable-length and named-path queries so path explosions, zero-row behavior, and path canonicalization do not drown the broader Cypher lane.
- `gds-partition`: Neo4j GDS + Memgraph MAGE graph algorithm lane. It focuses on partition-oracle behavior for WCC/PageRank/SCC/K-core/triangle-count style templates.
- `kuzu-networkx-baseline`: Kuzu + NetworkX baseline lane for the smaller shared query subset. It gives a low-dependency reference signal and helps separate Kuzu/runtime issues from Neo4j-specific planner behavior.

## Timeout Policy

Do not use `--round-timeout 31536000`. The Python adapters do not have reliable per-query cancellation; a pathological query can block in a driver or C extension while holding result memory and database handles. A year-long timeout hides the stall, prevents supervisor recovery, and makes a lane look alive even when it has stopped exploring.

Use bounded round timeouts and external supervision instead:

```bash
--round-timeout 90 --max-consecutive-hangs 1 --template-timeout-strikes 3
```

A round timeout is recorded as `perf_noise` and `coverage_events` with `status=timeout`; it is not a correctness bug. A template is banned only after the configured strike count, so one slow case does not permanently remove exploration surface. `run.log` should show `TIMEOUT`, `template_timeout_strikes=X/Y`, and `template-ban add` when a ban is added.

## Secrets

Put credentials in `secrets/fuzz.env`, not in command-line flags. The CLI already reads these environment variables by default, so the secure launcher omits `--bolt-password` entirely.

Example shape:

```bash
AUTOCUT_BOLT_URI=bolt://127.0.0.1:7687
AUTOCUT_BOLT_USER=neo4j
AUTOCUT_BOLT_PASSWORD=replace-me
AUTOCUT_MEMGRAPH_URI=bolt://127.0.0.1:7688
AUTOCUT_MEMGRAPH_USER=
AUTOCUT_MEMGRAPH_PASSWORD=

AUTOCUT_PATH_BOLT_URI=bolt://127.0.0.1:7689
AUTOCUT_PATH_BOLT_USER=neo4j
AUTOCUT_PATH_BOLT_PASSWORD=replace-me

AUTOCUT_GDS_BOLT_URI=bolt://127.0.0.1:7697
AUTOCUT_GDS_BOLT_USER=neo4j
AUTOCUT_GDS_BOLT_PASSWORD=replace-me
AUTOCUT_GDS_MEMGRAPH_URI=bolt://127.0.0.1:7698
```

Verify that secrets are not in argv:

```bash
pgrep -af 'multi-fuzz|autocutting'
```

The output should show backend names, query suites, `--out`, and tuning flags, but no password values.

## Start And Stop

Use the secure launcher for the next round:

```bash
scripts/run_secure_lanes.sh start all
scripts/run_secure_lanes.sh start cypher-complex
scripts/run_secure_lanes.sh start path-heavy
scripts/run_secure_lanes.sh start gds-partition
scripts/run_secure_lanes.sh start kuzu-networkx-baseline
```

The script refuses to start a lane if an existing `autocutting multi-fuzz` process already uses the same `--out runs/<lane>` directory. It writes `runs/<lane>/supervisor.pid`, `runs/<lane>/fuzz.pid`, and `runs/<lane>/supervisor.log` for processes it starts.

Stop only lanes started by this script:

```bash
scripts/run_secure_lanes.sh stop path-heavy
scripts/run_secure_lanes.sh stop all
```

Do not use broad `pkill python` or `taskkill /IM python.exe` while unrelated fuzzing is running. If a process predates this script and has no pid file, inspect it first with `pgrep -af 'multi-fuzz|autocutting'` and decide explicitly.

## Health Checks

Text report:

```bash
python scripts/fuzz_health.py runs/cypher-complex runs/path-heavy runs/gds-partition
```

JSON report:

```bash
python scripts/fuzz_health.py --json runs/path-heavy
```

Exit codes:

- `0`: healthy enough to continue.
- `1`: warning, such as stale lane, high error rate, or no coverage/execution activity in the last 6 hours.
- `2`: missing or unreadable `corpus.sqlite`/`run.log`.

Key fields:

- `corpus executions` and `unique_bugs`: total work and unique findings.
- `last_event_age`: whether the lane is still moving.
- `iteration_rate 1h/6h`: recent throughput.
- `bug kinds`: NEW, DUP, flaky, confirmed.
- `statuses`: passed, differential, planner_diff, partition_oracle, error, skipped, timeout.
- `query/backend matrix`: whether each query/backend pair still receives coverage.
- `zero_rows`, `ERR`, `timeouts`, and `top backend errors`: operational quality signals.

## Coverage Reports

Use the existing CLI; the interface is unchanged:

```bash
python -m autocutting coverage --corpus runs/path-heavy/corpus.sqlite --top 80
python -m autocutting coverage --corpus runs/path-heavy/corpus.sqlite --json
```

The report now includes `query_topology_strategy`, hint distribution, seed-size buckets, row-count buckets, and the latest `coverage_events` timestamp. These fields help separate real exploration from repeated duplicates on the same template/backend shape.

## Randomness Quality

A lane is exploring well when several signals move together:

- Coverage grows across `query x backend`, `query x topology x strategy`, hints, seed-size buckets, and row-count buckets.
- `NEW` findings continue appearing, but `DUP` does not dominate for hours without new coverage.
- Error ratio stays explainable. A few backend errors are useful; a lane mostly producing auth errors, OOM, unsupported features, or timeouts is not exploring logic.
- Zero-row ratio is neither always zero nor overwhelmingly high. Too many zero-row cases can mean templates are not reaching meaningful data states.
- The query/backend matrix is broad. A single hot template or backend pair for long periods usually means adaptive feedback is overfitting or compatibility bans are too aggressive.
- Timeout count is low and template bans are rare. Repeated `TIMEOUT template_timeout_strikes=X/Y` on the same template means that lane needs smaller seeds, lower path depth, or a narrower query suite.

Recommended next-round value settings:

- `cypher-complex`: `--value-profile rich --small-case-rate 0.08`
- `path-heavy`: `--value-profile rich --small-case-rate 0.05`
- `gds-partition`: `--value-profile rich --small-case-rate 0.10`
- `kuzu-networkx-baseline`: `--value-profile rich --small-case-rate 0.12`

Keep `--adaptive-feedback --adaptive-rate 0.30` as the default. That keeps about 70% of rounds raw-random while allowing the feedback queue to revisit promising strategy, hint, seed-size, topology, and query-family shapes.
