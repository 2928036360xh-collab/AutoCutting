# Oracle Discovery and Stateful Fuzz Lanes

## Discover Oracle Candidates

`discover-oracles` mines reviewable graph-cutting oracle candidates. It runs
random graphs through full-graph and block-graph execution, evaluates candidate
relations, and writes statistics to JSON. It does not modify
`partition_oracle.py` or promote candidates into the formal oracle registry.

Example:

```bash
python -m autocutting discover-oracles --backend networkx --queries path,aggregate --samples 50 --out review/discovered_oracles.json
```

Useful options:

```bash
--backend networkx|neo4j|memgraph|kuzu|falkordb|neug|ladybug
--queries path,aggregate
--samples 50
--master-seed 0
--seed-min 6
--seed-max 80
--strategies k-way,community,spectral
--out review/discovered_oracles.json
```

The output JSON contains one row per candidate relation/template/backend/value
shape, with `samples_total`, `samples_passed`, `samples_failed`, limited
serializable failure examples, inferred result shape, and whether cut edges were
used.

## Stateful Fuzz

`stateful-fuzz` runs a safe mutation sequence before querying the full graph and
each block graph. V1 mutations are limited to node property changes, node label
changes, and backend-rendered index create/drop operations. It never creates or
deletes nodes or edges, so the partition cut-edge set is preserved.

Example:

```bash
python -m autocutting stateful-fuzz --backends neo4j,memgraph --queries aggregate,label_filter,property_filter --iterations 100 --out runs/stateful1
```

Every persisted payload includes `mutation_sequence` at top level and inside the
`reproduction` block. Triage replay applies that sequence before evaluating the
stored query/oracle. Backend parser or unsupported mutation failures are routed
as noise rather than logic bugs.
