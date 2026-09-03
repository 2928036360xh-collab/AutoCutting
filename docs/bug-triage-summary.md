# Bug triage summary

This is an **internal assessment**, not an upstream confirmation ledger. It transcribes and qualifies the author's *GDBMS候选问题.pdf* and cross-checks it against available repository and local archive evidence. Observations below are historical reports; the 14 DBMS cases were not rerun during this documentation audit.

## Provenance and counting rules

- Audit baseline: public `main`, `f500b265e1f57d4d12850d91743b3adf130eeb2b`; audit date: 2026-09-04.
- Primary input: *GDBMS候选问题.pdf*, 10 pages, supplied by the author. SHA-256: `4a574b67b694d9d92cedaccb7ccd577305f2c78c53a0dec00fc3b5d569086e00`. The internal PDF is not republished here. Page references identify the source of the transcribed observations and examples.
- Pages 1–2 enumerate 14 distinct IDs. Pages 2–9 describe GDBMS-01–13; GDBMS-14 appears in the table only. Page 10 reports internal reproduction for all 14.
- The PDF marks 01–11 as issues the author considers real implementation/specification problems; 12–14 are excluded from that group. This supports **14 manually triaged entries / 11 internally tracked issues**, not 11 new independent root causes or accepted upstream reports. The conservative ledger separates 7 likely implementation defects, 3 conformance issues, and 1 unresolved specification ambiguity/internal duplicate.
- GDBMS-08 is already described as an internal known duplicate. Its duplicate target and root-cause mapping are missing. GDBMS-04 and 06 concern different query symptoms, but their root-cause independence is also not established.
- No issue URL or maintainer acknowledgment establishing upstream confirmation was found in these materials. This is a statement about the evidence audited, not proof that no related upstream issue exists.

The status vocabulary separates the assessment from reproduction and external acknowledgment:

| Term | Meaning here |
| --- | --- |
| Reproduced internally | The author reports repeated execution; an attached raw output provides stronger inspectable evidence where available |
| Likely implementation defect | A reduced symptom suggests an implementation problem; exact root cause and upstream acceptance remain unverified |
| Specification / conformance issue | A reported behavior differs from the stated reference semantics; applicability to the target dialect/version still needs checking |
| Specification ambiguity | The expected semantic contract is unresolved; retained for investigation, not treated as an established implementation bug |
| Candidate discrepancy | An oracle/differential signal without sufficient adjudication |
| Known limitation / Configuration limit | Expected or configured behavior excluded from the internally tracked defect group |
| False positive / Fixed / invalid | Requires evidence of a harness error, invalid assumption, or a specific fix; non-reproduction alone is insufficient |
| Under investigation / Not verified | Required evidence is missing or has not been checked |
| Confirmed defect / Upstream confirmed / Confirmed by maintainers | Reserved in this public ledger for explicit linked upstream acknowledgment. No current entry qualifies |

The program's `BugClassification.confirmed` and archived reports headed “Confirmed” mean local replay classification. They **do not** populate an upstream confirmation field.

## Evidence inventory

| Material | What it supports | What it cannot establish |
| --- | --- | --- |
| Internal PDF, pages 1–10 | 14-item author triage inventory, reported versions and outcomes | Maintainer acceptance, all raw outputs, or independent root-cause count |
| [Tracked Kuzu oracle sample](../remote_log/bug_found/high_quaility/kuzu1.json) | `node_degree`, `case-000103-17533734`, lossy oracle signal and reproduction payload | A maintainer-confirmed defect; exact identity with another sample |
| [Archived minimal degree comparison](evidence/kuzu-degree-comparison.json) | Kuzu 0.11.3 degree symptom with explicit-count controls; Neo4j/Memgraph rejection of legacy syntax | Fresh execution on current releases |
| [Clean replay record extract](evidence/clean-replay-20260606.json) | 36 replay records, 34 unique signatures; 1 internally repeated symptom, 35 non-reproductions | 36 distinct bugs, or a measure of overall campaign precision |
| [Tracked noise samples](../remote_log/bug_found/noise/) | One Kuzu runtime-error payload and four Memgraph timeout payloads | Correctness defects |
| [Selected telemetry](../remote_log/) | 5,000 Kuzu, 8,000 Memgraph, 5,789 Neo4j JSONL records | Completed successful query totals, independent candidates, or controlled benchmark coverage |
| [Migration inventory](../meta/curation_summary.json) | Historical mention of `bug_reports/` | Availability of those files in a fresh clone |

The two archived extracts were copied from the locally available `runs/manual_repro_20260606_122152/manual_confirmation/remote_final/` materials. The comparison is preserved verbatim; the replay extract retains outcome fields and hashes its source while omitting machine-specific paths. Neither is upstream evidence.

Additional read-only checks of the older supplied workspace found 83 raw candidate/error JSONs and 19 `bug_reports` JSONs. The latter include duplicate triage files, 6 local `confirmed` labels and 2 `oracle_internal_error` labels. They have no reliable mapping to the PDF IDs and are **not added to the 14/11 counts**. Some copies of the same signature have different local classifications.

The June 6 clean replay snapshot is a separate dataset. Its internally repeated signature is `c151ba8cd3d36cf779b8789aa7430165580bf5bae94012a1b50e4369bc5ca272`, concerning the same degree symptom as GDBMS-09. Two GDS WCC signals and the planner-difference signals in that snapshot did not reproduce. Non-reproduced records remain historical non-reproductions, not automatically “fixed” or proven false positives.

## Candidate details

All snippets below assume a **fresh disposable database/graph**, the stated engine version, and one statement per execution. They are transcribed reproduction notes, not a validated portable runner. Expected results are the internal analyst's expectations unless an external reference is linked. For every entry, upstream confirmation is **Not verified — no acknowledgment supplied**.

### GDBMS-01

**FalkorDB toFloat(string) precision loss** — FalkorDB v4.18.8. Status: **Likely implementation defect**. Source: PDF pp. 1–2, reproduction statement p. 10.

```cypher
CREATE (:T0 {C0: 0.570695});
RETURN toFloat('0.570695') AS f;
MATCH (t0:T0)
WHERE toFloat('0.570695') = t0.C0
RETURN count(t0) AS c, collect(t0.C0) AS vals;
```

Reported: converted value `0.570694983005524`, equality count `0`. Internal expectation: preserve double precision and count `1`. Method: conversion-versus-literal consistency. The current [FalkorDB Cypher coverage documentation](https://docs.falkordb.com/cypher/cypher-support.html) describes 64-bit doubles, supporting the precision concern without confirming this case.

**Open:** archive raw output and driver/version details. A float32 conversion path is a hypothesis, not a verified source-level cause. Original fuzz signature and exact discovery lane: **Not verified**.

### GDBMS-02

**Neo4j signed-zero range exclusion** — Neo4j 5.26.26. Status: **Likely implementation defect**. Source: PDF pp. 2–3, 10.

```cypher
CREATE (:Entity {node_id: 'n0', score: -0.0});
RETURN -0.0 = 0.0 AS eq, -0.0 <= 0.0 AS le, -0.0 >= 0.0 AS ge,
       toString(-0.0) AS neg_string, toString(0.0) AS pos_string;
MATCH (n)
WHERE n.score >= 0.0 AND n.score <= 0.0
RETURN count(n) AS c, collect(n.node_id) AS ids, collect(toString(n.score)) AS scores;
MATCH (n)
WHERE n.score = 0.0
RETURN count(n) AS c, collect(n.node_id) AS ids, collect(toString(n.score)) AS scores;
```

Reported: `eq=true`, `le=true`, `ge=false`; the closed range returns 0 rows while equality returns 1. Internal expectation: `ge=true` and the closed interval includes negative zero. Method: equality-versus-range consistency. The destructive reset statement from the PDF is omitted; use a fresh database.

**Open:** raw output, precise runtime/planner configuration, target-version comparison contract, and original candidate signature. Persistence on newer releases: **Not verified**.

### GDBMS-03

**Memgraph NaN lower bound includes a negative-zero edge** — Memgraph 2.18.0. Status: **Likely implementation defect**. Source: PDF pp. 3–4, 10.

```cypher
CREATE (:N {node_id: 'a'})-[:R {weight: -0.0}]->(:N {node_id: 'b'});
WITH $property_key AS property_key, $min_value AS lo, $max_value AS hi
MATCH ()-[r]->()
WHERE r.`weight` >= $min_value AND r.`weight` <= $max_value
RETURN property_key, lo, hi, count(r) AS c;
```

Parameters in the reported case: `property_key="weight"`, `min_value=NaN`, `max_value=-0.0`. NaN needs a driver value, not a quoted Cypher string. Reported count: `1`; expected under the analyst's unordered-NaN comparison model: `0`.

**Open:** the PDF does not include the driver harness or raw parameter serialization. Verify the value received by the engine and its documented NaN ordering before attributing a cause. A run with these parameters was **not** performed in this audit.

### GDBMS-04

**Kuzu chained OPTIONAL MATCH row count** — Kuzu 0.11.3. Status: **Likely implementation defect**. Source: PDF pp. 1, 4, 10.

```cypher
CREATE NODE TABLE Entity(node_id STRING, PRIMARY KEY(node_id));
CREATE REL TABLE REL(FROM Entity TO Entity);
CREATE (:Entity {node_id: 'n0'});
MATCH (n0:Entity {node_id: 'n0'}) CREATE (n0)-[:REL]->(n0);
MATCH (n)
OPTIONAL MATCH (n)-[out_r]->()
OPTIONAL MATCH ()-[in_r]->(n)
WITH n, count(DISTINCT out_r) AS out_degree,
     count(DISTINCT in_r) AS in_degree, count(*) AS row_product
RETURN n.node_id AS id, out_degree, in_degree, row_product
ORDER BY id;
```

Reported row: `['n0', 1, 1, 0]`; expected row product: `1`. Method: manual multiplicity/aggregate consistency. The self-loop supplies matches on both sides; this particular reproducer alone does not prove that null-padding is the failing implementation mechanism.

**Open:** raw output, execution plan and source-level cause. The PDF's row-materialization explanation is a hypothesis. Independence from GDBMS-06: **Under investigation**.

### GDBMS-05

**Neo4j GDS harmonic centrality on a singleton** — Neo4j 5.18.0 + GDS 2.8.0; Neo4j 5.9.0 + GDS 2.5.7. Status: **Likely implementation defect**, with a normalization/specification question. Source: PDF pp. 4–5, 10.

```cypher
CREATE (:Group {node_id: 'n0'});
CALL gds.graph.project('h_singleton', '*', '*')
YIELD graphName, nodeCount, relationshipCount;
CALL gds.closeness.harmonic.stream('h_singleton')
YIELD nodeId, score
MATCH (n) WHERE id(n) = nodeId
RETURN n.node_id AS node_id, score;
```

Reported score: `NaN` on both version pairs; the analyst expects finite `0.0` consistent with isolated nodes in a larger graph. Method: algorithm boundary-case analysis. The PDF's database reset is omitted; use fresh data and an unused projection name.

**Open:** raw output and the algorithm's singleton normalization contract. This is **not** evidence for generic full-graph/block harmonic equality: harmonic centrality is explicitly excluded from [`PARTITION_ORACLE_SPECS`](../src/autocutting/differential/partition_oracle.py). No current automated harmonic discovery lane is claimed.

### GDBMS-06

**Kuzu empty-match SUM identity** — Kuzu 0.11.3. Status: **Specification / conformance issue** (internal). Source: PDF pp. 1, 5, 10.

```cypher
CREATE NODE TABLE N(id STRING, PRIMARY KEY(id));
CREATE REL TABLE R(FROM N TO N);
MATCH (n) RETURN sum(1) AS s;
```

Reported: `NULL`; the internal Cypher/Neo4j reference expectation is `0`. Method: empty-input aggregate semantics. This is a different symptom from GDBMS-04, not a proven different root cause.

**Open:** archive the raw result and pin the target engine's aggregate specification. Do not substitute SQL aggregate conventions for the intended Cypher contract.

### GDBMS-07

**Memgraph correlated EXISTS planning error** — Memgraph 3.9.0. Status: **Likely implementation defect**. Source: PDF pp. 1, 6, 10.

```cypher
CREATE (:T0 {C0: 10}), (:T0 {C0: 20}), (:T1 {C0: 10});
MATCH (t0:T0)
WHERE EXISTS { MATCH (t1:T1) WHERE t1.C0 = t0.C0 }
RETURN t0.C0 AS c
ORDER BY c;
```

Reported error: `Expected to generate all filters!`; expected result: `10`. Method: reduced correlated-subquery query with a hand-checkable answer.

**Open:** raw error/stack trace and planner details. The PDF calls this a “crash”, but its recorded evidence establishes a query/planning error, not that the DBMS process terminated. Process crash: **Not verified**.

### GDBMS-08

**Kuzu relationship reuse in a two-hop pattern** — Kuzu 0.11.3. Status: **Specification ambiguity; internal known duplicate**. Retained in the PDF's 11-item tracking group. Source: PDF pp. 1, 6–7, 10.

```cypher
CREATE NODE TABLE N(id STRING, PRIMARY KEY(id));
CREATE REL TABLE R(FROM N TO N);
CREATE (:N {id: 'n0'});
MATCH (n:N {id: 'n0'}) CREATE (n)-[:R]->(n);
MATCH (n)
WHERE EXISTS { MATCH (n)-[]->()-[]->(n) }
RETURN n.id AS id;
```

Reported: `['n0']`; expected under relationship-unique pattern matching: no rows. The only two-hop route reuses the self-loop. Method: path-semantics comparison.

**Open:** verify the default path-match contract for this Kuzu syntax/version, and link the internal duplicate/root-cause record. “Known duplicate” here does not mean a linked upstream issue exists. It must not be advertised as a newly discovered independent bug.

### GDBMS-09

**Kuzu legacy size(pattern) returns an incorrect degree** — Kuzu 0.11.3. Status: **Likely implementation defect**. Sources: PDF pp. 1, 7, 10; tracked sample and archived comparison below.

```cypher
CREATE NODE TABLE N(id STRING, PRIMARY KEY(id));
CREATE REL TABLE R(FROM N TO N);
CREATE (:N {id: 'n0'});
MATCH (n) RETURN n.id AS id, size((n)--()) AS degree;
```

Reported isolated-node row: `['n0', 5]`; expected degree: `0`. The [archived raw comparison](evidence/kuzu-degree-comparison.json) also records the same symptom using an `Entity/node_id` schema and explicit OPTIONAL MATCH counts:

| Graph | Kuzu size(pattern) | Explicit count |
| --- | --- | --- |
| Isolated node | 5 | 0 |
| One directed edge | 4 at both endpoints | 1 at both endpoints |
| Three-edge star | 4 at every node | Center 3, leaves 1 |

The historical lossy signal compared full graph degree `4` to isolated block degree `5`, contrary to degree monotonicity. The [tracked sample](../remote_log/bug_found/high_quaility/kuzu1.json) is another node-degree case; do not treat different signatures as different root causes. The [clean replay extract](evidence/clean-replay-20260606.json) identifies the repeated `c151ba8...` case.

The archive records Neo4j 5.15 rejecting legacy `size(pattern)` syntax and Memgraph reporting it unimplemented, while their explicit-count controls work. Those rejections are **not** bugs counted here. The raw comparison file itself does not pin a Memgraph version.

**Open:** a version-pinned standalone runner, current-release check, and upstream acknowledgment. The archived remote replay harness is not included in the public baseline; existing CLI triage is not asserted to reproduce all formats in that separate archive.

### GDBMS-10

**Memgraph Boolean ordering rejection** — Memgraph 3.9.0. Status: **Specification / conformance issue** (internal). Source: PDF pp. 1, 7–8, 10.

```cypher
RETURN true > false AS v;
RETURN true >= false AS v;
RETURN true < false AS v;
RETURN true <= false AS v;
```

Reported: all four reject with `Invalid types: bool and bool`. Internal reference expectation (`false < true`): `true`, `true`, `false`, `false`.

**Open:** raw errors and a versioned specification applicable to Memgraph. Neo4j's behavior alone is not proof of a target-engine implementation defect. This is query rejection, not a silent wrong result.

### GDBMS-11

**Memgraph scientific notation with explicit positive exponent** — Memgraph 3.9.0. Status: **Specification / conformance issue** (internal parser gap). Source: PDF pp. 1, 8, 10.

```cypher
RETURN -9.7958605E8 AS control;
RETURN -9.7958605E+8 AS v;
```

Reported: the control returns `-979586050.0`; `E+8` produces a parser error. Internal expectation: the two literals denote the same number. Method: equivalent-literal pair.

**Open:** raw parser error and applicable grammar/version. Removing the plus sign is a reported workaround, not an upstream fix or acceptance.

### GDBMS-12

**FalkorDB negative float to integer** — FalkorDB v4.18.8. Status: **Known limitation: documented dialect difference**; excluded from the 11. Source: PDF pp. 1, 8–10.

```cypher
RETURN toInteger(-0.85) AS val;
```

Reported: `-1`; truncation-toward-zero would yield `0`. FalkorDB's [type conversion documentation](https://docs.falkordb.com/cypher/functions.html) explicitly describes flooring toward negative infinity (checked during the audit). Therefore this observation is not presented as an unknown implementation defect.

**Open:** attach the v4.18.8 raw result and a version-pinned documentation link. Documentation of intended behavior is not maintainer confirmation of a bug.

### GDBMS-13

**FalkorDB anonymous relationship multiplicity** — FalkorDB v4.18.8. Status: **Known limitation (internal classification)**; excluded from the 11. Source: PDF pp. 2, 9–10.

```cypher
CREATE (:N {node_id: 'a'}), (:N {node_id: 'b'});
MATCH (a {node_id: 'a'}), (b {node_id: 'b'})
CREATE (a)-[:R]->(b), (a)-[:S]->(b);
MATCH (a {node_id: 'a'})-[r]->(b) RETURN count(r) AS c;
MATCH (a {node_id: 'a'})-[]->(b) RETURN count(*) AS c;
```

Reported: named relationship count `2`, anonymous count `1`. The PDF attributes this to documented endpoint-existence behavior for unreferenced relationships. The repository's [compatibility registry](../src/autocutting/fuzz/multi_registry.py) also excludes FalkorDB from multiplicity-sensitive templates, though that is broader than this exact example.

**Open:** attach the exact official limitation reference and raw output. That specific external documentation statement was **Not verified** in this audit; the classification is preserved with its internal provenance, not promoted to official acknowledgment.

### GDBMS-14

**FalkorDB 10,000-row result cap** — FalkorDB v4.18.8. Status: **Configuration limit**; excluded from the 11. Source: PDF p. 2 table and p. 10 reproduction statement.

Reported: `RESULTSET_SIZE=10000` returns 10,000 rows; setting it to `-1` returns all 10,011 rows. Method: configuration comparison. The current [official configuration documentation](https://docs.falkordb.com/getting-started/configuration#resultset_size) describes this setting as a result-record limit and negative values as unlimited. It does **not** describe 10,000 as the default.

**Open:** the PDF contains no per-item graph/query/harness for this entry. Original query, configuration commands, raw before/after output and runtime metadata are **TODO**. No guessed reproducer is supplied. The configuration mechanism is documented; this particular execution remains PDF-reported evidence.

## Next evidence needed

For each candidate, preserve the exact version/image, fresh database setup, query and parameters, raw result/error, expected-semantics reference, original candidate signature, replay count, and duplicate mapping. Add an upstream status only when a specific issue/reply or fix explicitly establishes it. Revisit the 11-item internal classification when new evidence warrants it; do not preserve a count just to match a CV.
