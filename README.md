# GSlicer++

这是从原始 `AutoCutting` 工作区中提炼出的精简迁移目录，用于迁移到远程服务器。

## 保留内容

- `src/`: 核心实现
- `tests/`: 测试与回归样例
- `scripts/`: 实用脚本
- `docs/`: 原始说明文档与实验说明
- `bug_reports/`: 人工筛选后的高价值 bug/triage 样本
- `meta/`: 精简迁移说明

## 已排除内容

- 运行日志、stdout 捕获、supervisor 日志
- `timeout:hang` 等低质量结果
- fuzz corpus 的 `.sqlite` 数据库文件
- Kuzu 临时数据库目录与 WAL/shadow 文件
- `runs/` 和 `experiments/` 下的归档运行产物

## 迁移建议

优先在远程机器上以这个目录为基础继续开发和复现问题；如果后续需要重新 fuzz，相关日志、数据库和 corpus 都可以重新生成。