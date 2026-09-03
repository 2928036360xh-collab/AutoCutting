# AutoCutting

AutoCutting is a research prototype for finding incorrect query results in graph database management systems (GDBMSs).
It combines structure-aware graph cutting with query-specific metamorphic checks, differential testing, and replay-based triage.
The implemented adapters target Neo4j, Memgraph, Kuzu, and FalkorDB; NetworkX provides a local reference for a limited query subset.
The author's internal triage reports 14 reproduced candidate issues; 11 remain under investigation for possible implementation or specification/conformance defects. **This is not an upstream-confirmed bug count.**

[Architecture](#architecture) · [Findings and evidence](#bug-findings--triage-results) · [Run locally](#quick-start) · [Contributions](#my-contributions)

## Overview

The prototype generates property graphs and Cypher queries, executes them on complete graphs and selected subgraphs, and checks whether their results obey the applicable relation. A discrepancy becomes a candidate for replay and manual investigation. Backend support and oracle eligibility depend on the query template; neither is universal.

## Research Motivation

Graph queries combine path semantics, relationship multiplicity, aggregation, and backend-specific behavior. Producing an expected answer for every generated query is difficult, while agreement between two engines alone cannot establish correctness. Graph cutting supplies additional checks within one engine when a query's behavior under partitioning is understood.

## Key Idea

Partition a graph into node-disjoint blocks and record the edges crossing block boundaries. Compare the full-graph result with the block results using a registered relation: for example, total edge count equals the sum of internal edge counts plus the number of cut edges. Path checks additionally need witnesses identifying cut-crossing paths.

The implementation also supports equivalent-query checks and cross-backend comparison. These are complementary test modes, with explicit template and compatibility restrictions.

## Architecture

```mermaid
flowchart TD
    C[CLI / fuzz campaign] --> G[Seed and random graph generation]
    G --> P[PropertyGraph]
    P --> Q[Template / schema-aware Cypher generation]
    P --> K[Partitioner: blocks and cut edges]
    Q --> E[QueryExecutor / backend adapters]
    K --> E
    E --> R[Full-graph and block results]
    R --> O[Subtractive / partition oracles]
    R --> D[Differential / equivalent-query checks]
    O --> T[Candidate records / corpus / coverage]
    D --> T
    T --> V[Replay and graph shrinking]
    V --> H[Manual triage and reproduction notes]
    R -. optional discovery mode .-> I[Candidate invariants for review]
```

These are alternative execution branches, not a requirement that every run use every oracle. Discovery does not automatically promote an invariant into a bug oracle.

| Component | Implementation |
| --- | --- |
| Shared graph representation | [`PropertyGraph`](src/autocutting/graph_model.py) |
| Graph and query generation | [`graph_generator/`](src/autocutting/graph_generator/), [`fuzz/randomizer.py`](src/autocutting/fuzz/randomizer.py), [`query_builder/`](src/autocutting/query_builder/) |
| Partition selection and cut edges | [`partitioner/factory.py`](src/autocutting/partitioner/factory.py), [`partitioner/base.py`](src/autocutting/partitioner/base.py) |
| Adapter contract and execution | [`GraphAdapter`](src/autocutting/adapters/base.py), [`adapters/`](src/autocutting/adapters/), [`runtime/query_executor.py`](src/autocutting/runtime/query_executor.py) |
| Oracles and result comparison | [`oracle/`](src/autocutting/oracle/), [`differential/`](src/autocutting/differential/) |
| Campaigns and compatibility rules | [`fuzz/campaign.py`](src/autocutting/fuzz/campaign.py), [`fuzz/multi_campaign.py`](src/autocutting/fuzz/multi_campaign.py), [`fuzz/multi_registry.py`](src/autocutting/fuzz/multi_registry.py) |
| Replay, canonicalization and shrinking | [`triage/`](src/autocutting/triage/) |

## Supported Systems

"Implemented" means an adapter and an execution path exist. It does not promise complete dialect compatibility or validation against every release. This audit reran the local NetworkX workflow only. Graph-partitioning routes also need the `[networkx]` extra alongside their backend driver.

| System | Current scope | Evidence / requirements |
| --- | --- | --- |
| NetworkX | Local reference evaluator for a restricted query subset | No server; `[networkx]` extra; used by the local smoke test |
| Neo4j | Bolt adapter, Cypher testing; selected GDS templates | Historical runtime evidence; `[neo4j]` extra and server; applicable algorithms require GDS |
| Memgraph | Bolt adapter and selected MAGE translations | Historical runtime evidence; `[neo4j]` driver extra and server; applicable algorithms require MAGE |
| Kuzu | Embedded adapter and compatible Cypher templates | Historical evidence includes 0.11.3; `[kuzu]` extra; fresh adapter installation not validated here |
| FalkorDB | Redis protocol adapter; compatible Cypher templates | `[falkordb]` extra and server; internal PDF reports v4.18.8 reproductions; full adapter validation was not rerun in this audit |
| NeuG / LadybugDB | Experimental adapter code and factory entries | **Not verified**; no usable-backend claim; no declared dependency extras |

`detect` and `triage` expose only NetworkX, Neo4j, Memgraph, and Kuzu. Other campaign commands expose broader pools. The [template registry](src/autocutting/fuzz/multi_registry.py) restricts queries further; a registry entry is not evidence that all backend versions accept it.

## Testing Methodology / Oracles

| Method | What it checks | Boundary |
| --- | --- | --- |
| Subtractive graph cutting | Recombines eligible block results with explicit cut-edge accounting | Registered result shapes only; arbitrary aggregates are not decomposable |
| Lossless / lossy partition checks | Query-specific equality, implication, or monotonicity | Requires applicable templates, witnesses and normalization assumptions |
| Cross-backend differential testing | Compares canonicalized results | Differences may come from dialects, adapters, ordering, or configuration |
| APR / plan-equivalence testing | Compares eligible query rewrites or planner variants | Equivalence assumptions require review; backend hint support varies |
| Expected-result checks | Uses the in-memory graph for two GQS-lite query families | A bounded reference evaluator, not a general Cypher interpreter |
| Replay and shrinking | Rechecks symptoms and reduces node-induced graphs | Repeatability does not establish a defect or a globally minimal reproducer |

`discover-oracles` mines candidates for review. `stateful-fuzz` adds property, label, and index mutations. Performance thresholds produce investigation signals, not published performance results.

## Current Results

The internal document *GDBMS候选问题.pdf* contains **14 separately described candidates** and reports internal reproduction for each. It places **11 in an implementation/conformance tracking group**, with **3 attributed to a documented dialect difference, a known limitation, or a configuration limit**. The conservative ledger below distinguishes 7 likely implementation defects, 3 conformance issues, and 1 unresolved specification ambiguity within that group.

Public evidence is uneven: GDBMS-09 has a tracked oracle sample and an archived raw comparison now included below; most other entries rely on the author's internal report. GDBMS-08 is marked as an internal known duplicate. These counts describe the triage inventory, not 11 distinct new root causes, accepted reports, or maintainer confirmations.

No upstream confirmation is evidenced in the audited materials. No controlled bug-yield comparison, speedup, or publication result is claimed. See the [evidence inventory and counting rules](docs/bug-triage-summary.md).

## Bug Findings / Triage Results

**Reproduced internally** describes repeatability reported by the author, not official acceptance. **Likely implementation defect** and **Specification / conformance issue** are internal assessments. **Known limitation** and **Configuration limit** are excluded from the 11. **Upstream confirmed / Confirmed by maintainers** requires an explicit linked acknowledgment; none of these entries currently has that evidence.

`PDF` means reproduction reported in the internal PDF and not freshly rerun during this audit. `Raw` means archived output is also supplied. Evidence links give queries, observations, provenance, and open questions.

| ID | Backend | Category | Oracle / testing method | Reproducible | Status | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| 01 | FalkorDB | String-to-float precision | Conversion vs. literal equality | PDF | Likely implementation defect | [GDBMS-01](docs/bug-triage-summary.md#gdbms-01) |
| 02 | Neo4j | Signed-zero ordering | Equality vs. closed-range filter | PDF | Likely implementation defect | [GDBMS-02](docs/bug-triage-summary.md#gdbms-02) |
| 03 | Memgraph | NaN range boundary | Parameterized numeric-range check | PDF | Likely implementation defect | [GDBMS-03](docs/bug-triage-summary.md#gdbms-03) |
| 04 | Kuzu | OPTIONAL MATCH multiplicity | Manual aggregate consistency check | PDF | Likely implementation defect | [GDBMS-04](docs/bug-triage-summary.md#gdbms-04) |
| 05 | Neo4j GDS | Harmonic singleton NaN | Algorithm boundary-case comparison | PDF | Likely implementation defect | [GDBMS-05](docs/bug-triage-summary.md#gdbms-05) |
| 06 | Kuzu | Empty SUM identity | Specification / conformance check | PDF | Specification / conformance issue | [GDBMS-06](docs/bug-triage-summary.md#gdbms-06) |
| 07 | Memgraph | Correlated EXISTS error | Minimal query and expected result | PDF | Likely implementation defect | [GDBMS-07](docs/bug-triage-summary.md#gdbms-07) |
| 08 | Kuzu | Relationship reuse | Path-semantics check | PDF | Specification ambiguity; internal duplicate | [GDBMS-08](docs/bug-triage-summary.md#gdbms-08) |
| 09 | Kuzu | Pattern degree | Lossy degree oracle + explicit count | PDF + Raw | Likely implementation defect | [GDBMS-09](docs/bug-triage-summary.md#gdbms-09) |
| 10 | Memgraph | Boolean ordering | Specification / conformance check | PDF | Specification / conformance issue | [GDBMS-10](docs/bug-triage-summary.md#gdbms-10) |
| 11 | Memgraph | Explicit exponent sign | Equivalent numeric-literal pair | PDF | Specification / conformance issue | [GDBMS-11](docs/bug-triage-summary.md#gdbms-11) |
| 12 | FalkorDB | Negative float conversion | Dialect comparison | PDF | Known limitation: documented dialect | [GDBMS-12](docs/bug-triage-summary.md#gdbms-12) |
| 13 | FalkorDB | Anonymous parallel edges | Named vs. anonymous relationship | PDF | Known limitation (internal classification) | [GDBMS-13](docs/bug-triage-summary.md#gdbms-13) |
| 14 | FalkorDB | Result row cap | Configuration comparison | PDF | Configuration limit | [GDBMS-14](docs/bug-triage-summary.md#gdbms-14) |

## Quick Start

### Minimal local smoke test

Requires Python 3.11+ and Git. From a terminal:

```sh
git clone --depth 1 https://github.com/2928036360xh-collab/AutoCutting.git
cd AutoCutting
python -m venv .venv
```

Activate the environment: PowerShell uses `.\.venv\Scripts\Activate.ps1`; bash/zsh uses `source .venv/bin/activate`. Then run:

```sh
python -m pip install -e ".[dev,networkx]"
python -m pytest -q
python -m autocutting --help
python -m autocutting detect --backend networkx --seed chain --seed-size 8 --strategy k-way --blocks 2 --query path --json
```

The demo cuts an 8-node chain into two 4-node blocks with one cut edge. Expected output includes `row_counts.full: 25`, block row counts `[6, 6]`, `oracle_violation: null`, and `bug_found: false`; timings vary. This demonstrates the pipeline, not a newly discovered DBMS bug.

Verified in a fresh Windows/Python 3.13.2 venv: **226 tests passed, 3 integration tests deselected**, and the demo passed. Public Git downloads were blocked by connection resets on the audit host, so installation was validated in a clean local clone matching the public commit. See the [validation record](docs/repository-audit.md#phase-2-verification-record).

### Integration testing

Integration tests are excluded by default. Neo4j and Memgraph tests require disposable databases and the Neo4j driver extra; graph loading clears the target data. Missing servers cause skips, which must not be reported as passes. Kuzu is embedded and installed separately. Follow the [backend setup and validation notes](docs/reproducibility.md#integration-testing).

## Reproducing Experiments

For a small, deterministic local campaign and coverage report:

```sh
python -m autocutting fuzz --backends networkx --iterations 5 --master-seed 0 --queries path --strategies k-way --out runs/local-demo
python -m autocutting coverage --corpus runs/local-demo/corpus.sqlite --top 10
```

Outputs belong under ignored `runs/` directories. The [reproducibility guide](docs/reproducibility.md) distinguishes runnable local examples, conditional integration tests, and archived experiments whose environments are not packaged. The [triage summary](docs/bug-triage-summary.md) contains the reported minimal examples and missing reproduction details. Historical [fuzzing operations](docs/fuzzing-ops.md) and [upgrade plans](docs/gslicer-upgrade-plan.md) describe development context, not a complete experiment artifact.

## Project Structure

```text
src/autocutting/    Graph model, generators, partitioners, adapters, oracles, CLI
tests/             Unit/regression tests; optional integration/ tests
scripts/           Campaign launchers, diagnostics and historical reproducers
docs/              Method notes, triage evidence and reproduction instructions
remote_log/        Selected historical telemetry, candidate and noise samples
meta/              Historical migration/curation inventory
```

`bug_reports/` is named in the migration inventory but absent from the tracked baseline and ignored by Git. Local archives and uncommitted experimental code are not included in the support claims above.

## My Contributions

**Attribution draft — needs author confirmation.** Git records changes under `tingfeng-6` (initial imported release) and `xihe` (subsequent changes). Those records do not establish who originated each research idea or how work was divided.

| Area | Repository evidence | Personal attribution |
| --- | --- | --- |
| Research problem formulation | Graph-cutting design notes and prototype | `[NEEDS CONFIRMATION]` |
| Testing framework architecture | Core modules imported in `0b55a4b` | `[NEEDS CONFIRMATION]` |
| Oracle design | Existing oracle modules; discovery/stateful changes in `e2fb202` by `xihe` | `[NEEDS CONFIRMATION]` |
| Backend integration | Adapters imported in `0b55a4b`; later changes in history | `[NEEDS CONFIRMATION]` |
| Query generation | Schema-aware generator and tests in `f500b26` by `xihe` | `[NEEDS CONFIRMATION]` |
| Experiment execution | Selected telemetry and internal reproduction reports | `[NEEDS CONFIRMATION]` |
| Bug triage | Author-provided 14-candidate internal report | Report supplied by the author; detailed division of work `[NEEDS CONFIRMATION]` |

Development includes AI assistance. The repository retains its [Copilot instructions](.github/copilot-instructions.md) and development records. Commit authorship is not a claim of unaided or independent implementation. See the [audit](docs/repository-audit.md) for attribution gaps.

## Limitations

- Oracles apply only to eligible templates and assumptions. Subtractive checks do not validate arbitrary aggregates; harmonic centrality is absent from the registered partition-oracle set because normalization depends on graph size.
- Compatibility is incomplete. NetworkX is a subset evaluator; backends reject syntax accepted elsewhere, and GDS/MAGE algorithms have different availability and normalization. Experimental NeuG/LadybugDB adapters are not validated support.
- The Kuzu loader uses generic `Entity`/`REL` tables and serialized property payloads rather than mirroring every native label/property schema. Schema-sensitive cross-backend comparisons need particular care.
- Replay can reproduce an unsound oracle or adapter artifact. Differential signals require semantic review, configuration checks, and isolated replay before defect attribution.
- The 14-item inventory relies mainly on internal analysis. Raw outputs, versioned specifications, discovery-to-reproducer mappings, and upstream acknowledgments remain incomplete. Root-cause independence is **Under investigation**.
- Telemetry is selected historical output, not a controlled evaluation. Coverage across releases, workloads and semantics is incomplete; no complete version matrix or performance comparison has been verified here.
- The shrinker does not guarantee a globally minimal query-and-data reproducer. Long campaigns need supervision; some drivers cannot reliably cancel queries. Spectral partitioning can fall back when optional numerical dependencies are unavailable.

## Related Work

Graph-cutting oracles are inspired by **GSlicer**, *Finding Logic Bugs in Graph-processing Systems via Graph-cutting* ([DOI: 10.1145/3725300](https://doi.org/10.1145/3725300)), as acknowledged in the [subtractive oracle source](src/autocutting/oracle/subtractive.py). AutoCutting is the project name; older GSlicer++/Gliscer labels remain in historical development materials.

The source also references GDsmith-style generation and GQS-lite expected-result checks. Those labels describe inspiration, not claims of reproducing those systems or outperforming them.

## Development Status

Active research prototype, package version `0.1.0`. Documentation was audited against public `main` at `f500b265e1f57d4d12850d91743b3adf130eeb2b`; [validation results and unresolved items](docs/repository-audit.md) distinguish executable checks from historical evidence. There is no verified publication or upstream-confirmed defect total to advertise.
