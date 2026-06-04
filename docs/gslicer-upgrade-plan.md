# Gliscer/GSlicer 短期升级计划

本文不再按论文特性逐条做长期对照，而是按短期目标排序：尽快挖到真实 GDBMS logic bug。所有优化都应服从一个原则：优先增加 sound oracle 覆盖和高产输入，而不是优先做 bug 个案分析、漂亮报表或过重 triage。

当前项目已经有多后端执行、partitioner、coverage、telemetry、GDS lossless partition oracle、Cypher subtractive oracle、候选 invariant discovery 和 replay/shrinker 雏形。真正的瓶颈是：每轮运行成本高，但大部分模板没有强 oracle；跨后端 differential 容易被方言差异、adapter 差异和共享状态噪声稀释。下面的优先级用于纠偏。

## 优先级总览

| 优先级 | 目标 | 原因 | 完成信号 |
| --- | --- | --- | --- |
| P1 | lossy partition oracle | 最接近 GSlicer 的核心优势，能用单后端数学不变量判错，减少 cross-backend 误报 | 新增至少 3 类可证明 lossy spec，并在 fuzz lane 中默认启用 |
| P2 | 扩大 GDS/Cypher 模板覆盖 | oracle 有了以后需要更多能触发优化器/执行器缺陷的查询形态 | 新模板必须绑定 sound oracle、expected oracle 或明确进入隔离 differential lane |
| P3 | 候选 invariant 自动发现机制 | 降低为每个 API 手写 oracle 的成本，但不能先于人工高价值 oracle | discovery 能生成候选、跨样本验证、晋升到人工审核清单 |
| P4 | 边界图 / 特殊结构 seed | GSlicer 的很多产出来自小图、空图、单点、自环、并行边、断连结构 | 每个 lane 固定注入边界 seed，coverage 能看到 boundary bucket |
| P5 | 失败样本最小化与重跑稳定性 | 重要但不是第一瓶颈；没有真实候选前过度 shrink 会浪费时间 | 对 P1/P2 产出的候选可快速 replay 并生成最小可报告样例 |

## P1: Lossy Partition Oracle

目标：把当前以 lossless/WCC 为主的 GDS partition oracle，扩展成能够处理切边影响函数 `F` 的 lossy oracle。它应成为短期最高优先级，因为它可以在单个后端内部判错，避免跨系统语义差异。

### 1. 统一 spec 结构

在 `PartitionOracleSpec` 之上增加 lossy 需要的字段：

- `cutting_mode`: `lossy`
- `result_shape`: `rowset` / `scalar_count` / `per_node_value` / `component_map`
- `combine`: block 结果如何合并，例如 bag union、sum、per-node merge
- `cut_impact`: 如何从 full graph 和 cutting edges 计算被切掉的贡献
- `compare`: equality、subset、superset、implication、eps equality
- `proof_note`: 简短证明，不允许没有证明的 spec 进入 bug oracle

验收标准：bug payload、coverage metadata、telemetry 都能看到完整 spec；未注册 spec 的模板不能偷偷走 subtractive/differential 伪装成 partition oracle。

### 2. 第一批 lossy specs

优先实现这些低风险、高收益的 spec：

1. `path` / `var_path` / bounded path rowset  
   `res(G)` 去掉跨 cut edge 的路径后，应等于各 block 结果的 bag union。要求 query 返回 `path` 或 `path_edges`，否则不进入 lossy oracle。

2. `triangle` / triangle listing  
   full graph 中任一三角形如果三条边都不跨 cut，则必须出现在某个 block；跨 cut 三角形由 `cut_impact` 排除。这个 spec 对 Neo4j GDS triangle listing/counting 都是高价值入口。

3. `two_hop_pairs` / APR two-hop rowset  
   full graph 的 `(s, mid, t)` 行如果两条边都在同一 block，则必须由 block union 覆盖；任一边跨 cut 的行被 `cut_impact` 排除。

4. `edge_count` / local pattern count  
   `edge_count(G) = sum(edge_count(G_i)) + |cut_edges|`。同类可扩展到 `forward_edge_count`，但必须明确方向和去重语义。

5. `bowtie_count` / local motif count  
   只在能从 full graph 枚举 cut-crossing witness 时启用。不能只比较 `full >= sum(blocks)`，否则信号太弱。

验收标准：每个 spec 至少有单元测试覆盖 positive、violation、cut-crossing filtered 三类样例。

### 3. Fuzz lane 调整

新增或重命名一个高优先级 lane：`lossy-oracle`。

推荐配置：

```bash
python -m autocutting multi-fuzz \
  --backends neo4j \
  --queries path,var_path,triangle,two_hop_pairs,apr_two_hop,union_in_out,unwind_collect \
  --per-round-min 1 --per-round-max 1 \
  --seed-min 6 --seed-max 80 \
  --block-min 2 --block-max 5 \
  --value-profile rich --small-case-rate 0.25 \
  --round-timeout 60 --max-consecutive-hangs 1
```

说明：先单后端跑 lossy oracle，等 oracle 产出稳定后再加入 Kuzu/Memgraph 做 differential 辅助。短期不要让 cross-backend differential 抢占 P1 lane 的时间预算。

## P2: 扩大 GDS/Cypher 模板覆盖

目标：扩大模板不是为了“更多随机性”，而是为了覆盖更高产的 planner/executor 组合。新增模板必须先说明 oracle 类型，否则默认不进入主 fuzz lane。

### GDS 模板优先顺序

1. Triangle listing / triangle count  
   对齐 GSlicer 已知高产方向，优先支持 concurrency、orientation、natural/synthetic partition。

2. WCC / SCC / K-core  
   保留现有 lossless spec，同时补充 lossy 场景下的 implication 或 monotonicity spec。

3. PageRank / harmonic centrality  
   只在规格明确的 backend 上启用。涉及归一化、全图节点数或浮点收敛的算法，不允许直接跨 backend 对拍当作 logic bug。

4. Shortest path / all shortest paths / path finding  
   只有在能返回 witness path 或能证明 cut impact 时进入 lossy oracle。

### Cypher 模板优先顺序

1. `COUNT(*)` 与 pattern count  
   包括 MATCH、OPTIONAL MATCH、WHERE、WHERE EXISTS、NOT pattern、label/type predicate。

2. Variable-length path  
   包括 `*0..k`、`*1..k`、undirected path、named path metrics。必须限制 seed size 和 hop cap。

3. WITH pipeline  
   `WITH`, `ORDER BY`, `SKIP`, `LIMIT`, `DISTINCT`, `UNWIND`, `COLLECT`，优先配 expected oracle 或 APR oracle。

4. APR / equivalent rewriting  
   例如单个 2-hop pattern 与拆分 MATCH 的等价性。适合单后端 planner bug，不依赖跨后端一致。

5. Backend-specific high-yield syntax  
   例如 Neo4j `CALL {}`、pattern comprehension；只放在专门 lane，避免污染通用结果。

验收标准：新增模板需要在 registry 中声明 `oracle_mode`、backend compatibility、row canonicalization 和是否允许 partition/block 执行。

## P3: 候选 Invariant 自动发现

目标：让 discovery 成为 oracle 扩展工具，而不是 telemetry 装饰。短期策略是“发现候选 - 离线验证 - 人工晋升”，不直接把未经审核的候选当成 bug oracle。

### Discovery 输入

- 小图优先：`n=0..8`、自环、并行边、两块断连、单 cut edge、clique bridge、bowtie。
- 每个候选至少跨多种 topology、partition strategy、seed bucket 验证。
- 记录 full rows、block rows、cut edges、query template、backend、result shape。

### 候选集合

优先枚举：

- row count equality / sum / inequality
- bag union after cut filtering
- per-node equality / monotonicity
- same-component implication
- scalar decomposability with explicit cut adjustment
- equivalent-query equality for APR

### 晋升规则

候选 invariant 只有满足以下条件才进入人工审核清单：

- 至少通过 30 个不同小图样本。
- 覆盖至少 3 种 partition strategy。
- 覆盖 natural cut 和 synthetic cut。
- 失败样本能解释为 unsound spec，而不是 backend bug。
- 有一段 `proof_note` 能说明 `combine`、`compare`、`cut_impact` 为什么成立。

验收标准：生成 `candidate_specs.jsonl`，其中每条候选都有 pass/fail 统计、覆盖摘要和可复现实例。

## P4: 边界图 / 特殊结构 Seed

目标：把 GSlicer 高产的边界输入重新放回主路径。当前默认随机图偏大、偏普通，容易消耗时间但不触发真实缺陷。

### 必须注入的 seed families

- empty graph
- single node
- single node with self-loop
- two nodes with one edge
- two nodes with parallel edges
- disconnected two components
- one bridge connecting two dense components
- clique plus isolated nodes
- directed cycle / SCC pair
- DAG chain / star / high-degree hub
- bowtie motif
- triangle across cut
- variable-length path explosion guard graph

### 运行策略

- `small_case_rate` 在 bug-hunting lane 中不低于 0.20。
- 边界 seed 不只用于 tests，也要进入 fuzz randomizer。
- 每个 seed family 写入 coverage event，例如 `seed_family:single_self_loop`。
- 对不支持自环/并行边的 backend，必须在 compatibility 层显式跳过，而不是让 parser/runtime error 进入 bug 流。

验收标准：coverage report 能按 seed family 展示执行次数、oracle pass/violation、backend error。

## P5: 失败样本最小化与重跑稳定性

目标：只做足够支撑真实 bug 上报的最小化和 replay，不把大量时间投入低质量候选。

### 最小化策略

- P1/P2 oracle violation 优先 shrink。
- 保留 query text 不变，优先删节点/边。
- 对 lossy oracle，shrink 不能破坏 witness cut；必须保留 violation 中涉及的 full row、block row、cut edge。
- 对 APR/planner diff，保留等价 query pair 和 hint pair。

### 重跑策略

- 默认 3 次 replay，3/3 才进入 `confirmed_candidate`。
- 1/3 或 2/3 标为 `flaky_candidate`，不丢弃但不优先人工分析。
- `entity_not_found`、shared-state deadlock、backend unavailable 默认归为 harness noise。

### 输出策略

候选 bug payload 必须包含：

- create script
- query
- oracle spec
- full/block result summary
- witness rows
- cut edges
- replay result
- minimized graph summary

验收标准：对一个 confirmed candidate，可以在 5 分钟内生成可提交 issue 的最小复现。

## 当前已落地内容

- `src/autocutting/differential/partition_oracle.py` 已有结构化 `PartitionOracleSpec`，并在 `PartitionOracleResult` 暴露规格。
- `src/autocutting/differential/oracle_discovery.py` 已有小样本候选规格发现器。
- `src/autocutting/fuzz/multi_campaign.py` 已将人工规格和自动发现候选写入 bug payload、coverage metadata、telemetry。
- `src/autocutting/fuzz/multi_registry.py` 已集中声明 query compatibility、oracle mode、subtractive reducers。
- `tests/test_partition_oracle.py` 和 `tests/test_oracle_discovery.py` 已覆盖部分元数据与 discovery 行为。

## 短期不做

- 不优先扩展漂亮 dashboard。
- 不优先分析每个 differential discrepancy。
- 不把 parser error、unsupported feature、shared-state error 当成主要成果。
- 不把未经证明的候选 invariant 直接用于报 bug。
- 不为了泛化架构牺牲单后端 sound oracle 的执行效率。
