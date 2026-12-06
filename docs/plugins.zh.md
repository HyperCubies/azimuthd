# 插件注册表与 SDK

[English](plugins.md) · [中文文档目录](README.zh.md)

在宿主所有者管理的目录中，每个插件使用一个 `plugin.json`，例如 `plugins/notes/plugin.json`：

```json
{
  "name": "notes",
  "command": "notes",
  "access": "public",
  "operations": {
    "lookup": {"subcommand": "find", "access": "public"},
    "edit": {"subcommand": "edit", "access": "private"}
  }
}
```

`public` 表示在宿主授权的前提下可用于公开上下文；`private` 仅适用于私有 Controller；`scoped` 需要向指定 Controller 授权。宿主策略文件可为指定身份授权，也可拒绝某个插件或操作；拒绝优先。调用前，宿主工具必须用可信的调用者身份与命令参数调用 `cortex.plugins.registry.Registry.authorize()`。提示里的插件目录不是授权。

```sh
azimuthctl plugins list --plugins-dir plugins --controller-id local --access-tier private --json
azimuthctl plugins sync --plugins-dir plugins --controller-id local --access-tier private --workspace workspace
azimuthctl plugins verify --plugins-dir plugins --controller-id local --access-tier private --workspace workspace
```

生成步骤会为符合条件的操作创建 `.cortex/plugins/INDEX.md` 与工具卡。不要手动往该目录放文件。工作区由多个身份共用时，传入所有相关身份，计算共同可用的目录。另见[清单与访问控制示例](cortex/unified-subsystems.zh.md#插件注册表)。
