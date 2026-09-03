# AutoCutting

> Historical development overview. For current support, results and verified commands, use the [root README](../README.md) and [reproducibility guide](reproducibility.md).

用于图数据库逻辑漏洞检测的 Python 项目骨架。

## 模块布局

```text
src/autocutting/
  adapters/             # 图后端统一适配层
  adapter_layer.py      # 兼容导出入口
  graph_generator/      # 样本图/模板图生成
  mutators/iso/         # 保持同构的图变异器
  isomorphic_mutator.py # 兼容导出入口
  graph_model.py        # 后端无关的内存图表示
```

## 支持的后端

- Neo4j: `bolt://` 驱动，基于 `neo4j` Python driver
- Kuzu: 基于 `kuzu` Python API
- NetworkX: 基于 `networkx` 本地图对象

## 设计原则

- 所有后端通过 `GraphAdapter` 抽象基类暴露统一接口
- 图生成器通过 `GraphGenerator` 生成后端无关的 `PropertyGraph`
- 变异器通过 `IsomorphicMutator` 对 `PropertyGraph` 做保同构改写
- 外部依赖采用惰性导入，便于先搭结构再按需安装后端依赖

## 差分预言机语义

AutoCutting 的主要目标不是简单地把“同一个完整图 + 同一个查询”丢给多个
backend 做结果对拍；那只能作为辅助信号。核心 GSlicer-style 预言机是：

- 一个 backend 运行整体图 `G` 上的查询，得到 `res(G, Q)`
- 其它 backend 轮流运行不同切分子图 `G_i` 上的同一查询，得到 `res(G_i, Q)`
- `SubtractiveOracle` 检查整体结果和子图结果是否满足已证明的组合不变量

因此 multi-fuzz 中的 `subtractive_oracle` bug 会记录 `full_backend` 和
`block_backends`，用来说明整体图与各个子图分别由哪些 backend 执行。传统
cross-backend full-graph differential 仍保留，但优先级低于这个分区式预言机。

## Gliscer/GSlicer 对照升级

详见 [gslicer-upgrade-plan.md](gslicer-upgrade-plan.md)。这是历史升级计划；其中目标和验收条件不能直接视为当前已经验证的功能。

## 快速开始

安装开发依赖：

```bash
pip install -e .[dev,networkx]
```

示例：

```python
from autocutting.adapter_layer import NetworkXAdapter
from autocutting.graph_generator import SeedGraphGenerator
from autocutting.isomorphic_mutator import NodeRelabelMutator

generator = SeedGraphGenerator()
graph = generator.generate()

mutator = NodeRelabelMutator(prefix="variant")
mutated = mutator.mutate(graph)

adapter = NetworkXAdapter()
adapter.connect()
adapter.load_graph(mutated)
```
