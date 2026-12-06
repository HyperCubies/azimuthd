# 声明式 Dreaming

[English](dreaming.md) · [中文文档目录](README.zh.md)

Dreaming 将增量证据交给任务处理，分五步：

1. **探查：**从上次游标之后收集增量。
2. **准入：**没有增量、目标仍在运行、处于冷却期或日额度耗尽时，在调用模型前停止。
3. **派发：**通过 Task API 或配置的回调运行隔离的工作进程。
4. **报告并提交：**保存 JSON 和 Markdown；成功后才推进游标，并保留此前游标供回滚。
5. **摘要：**产生简短摘要和结构化生命周期事件。

`project` 模板读取 Git 工作树，`preference` 读取 SQLite 中待处理的行，`group_memory` 读取指定群的只追加数据源。先运行 `azimuthctl init --enable-dreaming`，再编辑生成的 `dreaming.json`：

```json
{
  "jobs": [
    {"id": "docs", "template": "project", "path": "workspace", "cooldown_seconds": 3600}
  ]
}
```

路径以配置文件为基准；此例要求 `workspace` 是 Git 工作树。可用 `azimuthctl dream list --config dreaming.json` 和 `azimuthctl dream plan docs --config dreaming.json` 查看；`azimuthctl dream run docs --config dreaming.json --dry-run` 同样只读。

运行器设置、状态、结算与回滚见[子系统参考](cortex/unified-subsystems.zh.md#dreaming)。初始化和生成计划不会自动调度任务；回滚游标也无法撤销外部副作用。
