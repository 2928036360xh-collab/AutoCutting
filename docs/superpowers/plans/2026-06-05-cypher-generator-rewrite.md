# Cypher Generator Rewrite Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace AutoCutting's default fixed-template fuzz query generation with schema-aware GDSmith/GSlicer-style graph and Cypher generation while preserving high-signal lossy oracle lanes.

**Architecture:** Add `autocutting.query_builder.cypher_generator` as the dynamic query generator and route default fuzz cases through generated query families. Keep fixed GDS/GQS/oracle-specific templates available, but make generated Cypher the default. Generated query cases carry deterministic seeds and shape metadata in `FuzzCase.extra` so replay, triage, and backfill rebuild the same query.

**Tech Stack:** Python 3.11, pytest, AutoCutting `PropertyGraph`, existing `CypherQueryBuilder`, `FuzzRandomizer`, `MultiBackendCampaign`, lossy partition oracle.

---

### Task 1: Tests For Generated Cypher Defaults

**Files:**
- Modify: `tests/test_cypher_query_builder.py`
- Modify: `tests/test_fuzz.py`
- Modify: `tests/test_seed_and_mutation.py`

- [ ] **Step 1: Write failing tests**

Add tests that assert:

```python
def test_cypher_generator_is_deterministic_and_diverse() -> None:
    from autocutting.query_builder.cypher_generator import CypherGenerator
    from autocutting.fuzz.randomizer import FuzzRandomizer

    case = FuzzRandomizer(
        master_seed=101,
        seed_size_range=(20, 20),
        block_range=(2, 2),
        queries=("cypher_generated",),
        topologies=("bridge",),
        value_profile="rich",
    ).next_case()
    gen = CypherGenerator()
    q1 = gen.generate(case.graph, seed=1234, shape="two_hop_path", max_hops=3)
    q2 = gen.generate(case.graph, seed=1234, shape="two_hop_path", max_hops=3)
    generated = {
        gen.generate(case.graph, seed=seed, max_hops=3).text
        for seed in range(20)
    }

    assert q1.text == q2.text
    assert q1.parameters == q2.parameters
    assert len(generated) >= 8
    assert all("RETURN" in text for text in generated)
```

```python
def test_default_fuzz_queries_prefer_generated_cypher() -> None:
    from autocutting.fuzz.randomizer import FuzzRandomizer

    randomizer = FuzzRandomizer(master_seed=202, seed_size_range=(10, 10))
    queries = [randomizer.next_case().query for _ in range(50)]

    assert queries.count("cypher_generated") >= 25
```

```python
def test_generated_cypher_case_is_replayable() -> None:
    from autocutting.fuzz.campaign import _build_query
    from autocutting.fuzz.randomizer import FuzzRandomizer
    from autocutting.query_builder import CypherQueryBuilder, SubgraphRange

    case = FuzzRandomizer(
        master_seed=303,
        seed_size_range=(12, 12),
        queries=("cypher_generated",),
        topologies=("chain",),
    ).next_case()
    query_a = _build_query(
        CypherQueryBuilder(), case.query, SubgraphRange(0, 11), case.hint or None,
        case_extra=case.extra, graph=case.graph,
    )
    query_b = _build_query(
        CypherQueryBuilder(), case.query, SubgraphRange(0, 11), case.hint or None,
        case_extra=case.extra, graph=case.graph,
    )

    assert query_a.text == query_b.text
```

- [ ] **Step 2: Run tests and observe failure**

Run:

```bash
pytest tests/test_cypher_query_builder.py tests/test_fuzz.py tests/test_seed_and_mutation.py -q
```

Expected: import/name/default-query failures before implementation.

### Task 2: Add `cypher_generator`

**Files:**
- Create: `src/autocutting/query_builder/cypher_generator.py`
- Modify: `src/autocutting/query_builder/__init__.py`

- [ ] **Step 1: Implement graph schema extraction and deterministic generation**

Create a focused module with:

```python
@dataclass(frozen=True, slots=True)
class GeneratedCypher:
    query: CypherQuery
    shape: str
    oracle_query_type: str
    lossy_safe: bool
```

Implement `CypherGenerator.generate(graph, seed, shape=None, max_hops=3, optimizer_hint=None)` with shape families:

- `path`: returns path rows with `path_edges`, lossy-safe.
- `two_hop_path`: returns `s, mid, t, path_edges`, lossy-safe.
- `edge_count`: scalar `edge_count`, lossy-safe.
- `node_degree`: monotone per-node `node_id, degree`, lossy-safe.
- `optional_partner`: partner subset rows, lossy-safe.
- `pipeline_pairs`: `WITH ... ORDER BY ... SKIP/LIMIT`, differential only.
- `optional_degree`: OPTIONAL MATCH aggregate, differential only.
- `exists_cycle`: EXISTS subquery rowset, differential only.
- `unwind_collect`: collect/unwind pair rows, lossy-safe when it emits `s,t,path_edges`.

The generator should sample labels, relationship types, directions, clause decorations, and return shape from graph schema but keep Kuzu-safe fallback forms when backend compatibility requires generic `Entity/REL`.

- [ ] **Step 2: Export public names**

Update `query_builder/__init__.py` to export `CypherGenerator` and `GeneratedCypher`.

### Task 3: Route Defaults Through Generated Query Families

**Files:**
- Modify: `src/autocutting/fuzz/randomizer.py`
- Modify: `src/autocutting/fuzz/campaign.py`
- Modify: `src/autocutting/triage/replay.py`
- Modify: `src/autocutting/cli.py`

- [ ] **Step 1: Update `FuzzRandomizer` defaults**

Make `cypher_generated` the dominant default query entry by repeating it in `_DEFAULT_QUERIES`, and keep a smaller set of fixed oracle templates.

- [ ] **Step 2: Store deterministic generator metadata**

When `query == "cypher_generated"`, store:

```python
extra["cypher_generator_seed"] = rng.randrange(1, 2**31 - 1)
extra["cypher_generator_shape"] = ...
extra["cypher_oracle_query_type"] = ...
extra["cypher_lossy_safe"] = ...
```

- [ ] **Step 3: Build generated queries**

Change `_build_query(..., graph=None)` to call `CypherGenerator` for `cypher_generated`, requiring a graph. Update all campaign, replay, planner-diff, backfill, and CLI call sites to pass the case graph.

### Task 4: Oracle And Compatibility Wiring

**Files:**
- Modify: `src/autocutting/fuzz/multi_registry.py`
- Modify: `src/autocutting/fuzz/multi_campaign.py`
- Modify: `src/autocutting/oracle/subtractive.py`
- Modify: `src/autocutting/differential/partition_oracle.py`
- Modify: `src/autocutting/triage/canonicalizer.py`

- [ ] **Step 1: Register generated Cypher**

Add `cypher_generated` to compatibility as GDBMS-only by default. Treat it as lossy-oracle eligible when `case.extra["cypher_lossy_safe"]` is true and dispatch verification using `case.extra["cypher_oracle_query_type"]`.

- [ ] **Step 2: Canonicalize generated row shapes**

Make canonicalizer treat `cypher_generated` by shape metadata where possible and fall back to generic sorted mappings.

- [ ] **Step 3: Avoid noise**

Keep path caps small, skip generated Cypher for NetworkX unless the shape is in the NetworkX-supported subset, and keep unsupported parser errors in noise rather than bug payloads.

### Task 5: Verification

**Files:**
- All modified files above.

- [ ] **Step 1: Run focused tests**

Run:

```bash
pytest tests/test_cypher_query_builder.py tests/test_fuzz.py tests/test_seed_and_mutation.py -q
```

- [ ] **Step 2: Run broader non-integration test suite**

Run:

```bash
pytest -q
```

- [ ] **Step 3: Smoke generated fuzz with NetworkX-safe paths disabled only if needed**

Run:

```bash
pytest tests/test_cli.py tests/test_networkx_cypher_subset.py -q
```

Expected: no large noise regressions in test harness, generated query tests pass, old oracle-specific fixed templates remain available.
