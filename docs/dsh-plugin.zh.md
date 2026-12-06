# 在 DeepSeek Harness 中使用 Azimuthd

[English](dsh-plugin.md) · [中文文档目录](README.zh.md)

准备 Node **≥24.9**、PATH 上的 pnpm，以及符合 `>=0.2.2-rc.5 <0.3.0-0` 的 DSH。把下面的 `tui` 换成你使用的 profile：

```sh
# 从 GitHub Release v0.2.0 下载 tarball 后，以绝对路径安装：
dsh plugin --profile tui add /absolute/path/to/dsh-plugin-azimuthd-0.2.0.tgz
# 上架 npm 后，也可按包名安装：
dsh plugin --profile tui add dsh-plugin-azimuthd
```

应用配置前，在运行 DSH 的主机上安装对应的 Python wheel；插件从 PATH 调用 `azimuthctl`。在选定的 profile 中，请 DSH 先预览配置。要应用时，明确提供数据目录的绝对路径并请求写入。将 `CORTEX_CONFIG` 指向生成的配置，再重新打开 DSH。使用 `CORTEX_API_URL` 或插件的 `apiUrl` 选择可信的 API 地址。离线配置不会启动 Core，也不会调用模型。

| 工具 | 行为 |
| --- | --- |
| `cortex_status` | 读取 CLI 和配置，分别报告本地是否可用、API 是否健康。 |
| `cortex_setup` | 默认只预览；明确应用才运行 init 和 doctor，并核对生成文件的权限。 |
| `cortex_control` | 查看策略包、Dreaming 计划与状态、插件目录；使用有权的任务租约或服务凭据访问事件。 |

进程内的可选 `enableTurnCritic` 默认关闭；它只在最终回复为空时请求补答，不做事实核查。不要在不可信的 DSH profile 中安装这个宿主管理插件；它不会在 Azimuthd 的公开或桥接环境中注册。设置、验证和卸载方法见[插件包中文说明](../packages/dsh-plugin-azimuthd/README.zh.md)。
