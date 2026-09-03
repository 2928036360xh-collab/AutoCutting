# Reproducibility guide

Start with the [minimal local Quick Start](../README.md#quick-start). The local demo exercises graph generation, partitioning, execution and oracle checking without any external DBMS. It does not reproduce the 14 historical DBMS candidates.

## Local environment

The package requires Python 3.11+ and uses a `src/` layout. Install it before running the CLI or tests. `python -m autocutting` is the supported invocation; the audited package declares no standalone `autocutting` console script.

The `[dev,networkx]` extras install pytest and the local graph backend. Default pytest configuration excludes tests marked `integration`. NumPy/SciPy are not required by this minimal route: spectral partitioning catches missing numerical dependencies and falls back to another partitioning method. A successful test using that fallback does not validate the spectral solver.

Use a new output directory for each fuzz experiment. The README's `runs/local-demo` example uses five iterations, seed 0, the fixed `path` template and `k-way` strategy. Reusing its output directory retains prior corpus state and can change duplicate/coverage totals.

## CLI surface

These commands exist in [`cli.py`](../src/autocutting/cli.py). Command availability is not equivalent to validation of every option/backend combination.

| Command | Purpose | Main boundary |
| --- | --- | --- |
| `detect` | One graph-cutting run | NetworkX, Neo4j, Memgraph, Kuzu; three basic query choices |
| `fuzz` | Seeded fuzz campaign | Pick compatible backends and templates |
| `multi-fuzz` | Per-round backend sampling and oracle dispatch | Registry restrictions; independent database state required |
| `coverage` | Read corpus coverage | Telemetry counters are not defect counts |
| `discover-oracles` | Mine possible invariants | Output requires review; not automatic proof |
| `stateful-fuzz` | Property/label/index mutation sequences | Limited mutation model; backend syntax varies |
| `triage` | Replay and graph shrink | Four CLI backend choices; stored payload format matters |
| `backfill-repro` | Add reproduction blocks to legacy payloads | Mutates input JSONs unless dry-run is selected |
| `plan-equivalence-fuzz` | Compare eligible query rewrites | Backend-specific equivalence assumptions |

Use the command's `--help` for current options. Historical shell scripts may contain workstation-specific paths, server ports, or old lane assumptions; they are not part of the minimal Quick Start.

## Integration testing

**Conditional instructions; live DBMS integration was not rerun in this audit.** Use disposable databases: `load_graph()` replaces data, and tests must not share a database with other campaigns or user data.

For Neo4j/Memgraph integration, install the optional driver:

```sh
python -m pip install -e ".[dev,networkx,neo4j]"
```

Configure the environment for an existing isolated test server. The pytest fixtures read the following names; set them using your shell or environment manager:

| Test backend | Environment variables | Fixture defaults |
| --- | --- | --- |
| Neo4j | `AUTOCUT_NEO4J_URI`, `AUTOCUT_NEO4J_USER`, `AUTOCUT_NEO4J_PASSWORD` | `bolt://localhost:7689`; historical test credentials are in the fixture |
| Memgraph | `AUTOCUT_MEMGRAPH_URI`, `AUTOCUT_MEMGRAPH_USER`, `AUTOCUT_MEMGRAPH_PASSWORD` | `bolt://localhost:7688`; empty user/password |

Then select integration tests explicitly:

```sh
python -m pytest -q -m integration tests/integration
```

These fixtures skip on missing dependencies or unreachable servers. Inspect the summary: **skipped is not passed**. The current Memgraph smoke fixture uses a `Neo4jAdapter` pointed at a Bolt endpoint; it does not validate all `MemgraphAdapter` MAGE translations. Current integration files cover Neo4j and Memgraph, not a complete backend matrix.

The CLI uses `AUTOCUT_BOLT_URI`, `AUTOCUT_BOLT_USER`, and `AUTOCUT_BOLT_PASSWORD` for its primary Bolt endpoint; these are different from the Neo4j pytest fixture names. Consult the relevant command's help before reusing fixture configuration.

Kuzu needs `[kuzu]` and a compatible embedded wheel, not an external server. FalkorDB needs `[falkordb]` and its server. Neo4j GDS and Memgraph MAGE need their respective server extensions. No installation recipe is certified here for the experimental NeuG/LadybugDB adapters.

## Historical experiment reproduction

The [triage ledger](bug-triage-summary.md) is the authoritative inventory for the 14 author-reported cases. Its SQL-like code blocks are engine-specific Cypher notes, not universally runnable shell commands. Each specifies the reported version, expected observation and missing evidence. GDBMS-03 lacks its driver harness; GDBMS-14 lacks the original graph/query. Those gaps are explicit TODOs.

The June 6 replay archive is a different dataset: 36 executions, 34 unique signatures, 1 internally repeated symptom. Its separate remote harness and all container images are not distributed in the public baseline. The [retained extract](evidence/clean-replay-20260606.json) preserves the record-level distinction; the same symptom is not counted again as another discovery.

Repository-native replay supports stored campaign payloads through `triage`; inspect its help before choosing a backend and input folder. A payload accepted by an old or external replay harness is not guaranteed to be replayable by the current CLI. Graph shrinking reduces node-induced subgraphs, not arbitrary Cypher expressions or all edge/property combinations.

For a future reproducible evaluation, record the commit, Python/driver versions, engine image/version, extensions, configuration, isolation scheme, seed, exact query/options, corpus and raw output together. Current selected telemetry is insufficient to reconstruct a controlled benchmark or compare AutoCutting against another research tool.
