# Azimuthd

[![CI](https://github.com/iceglint/azimuthd/actions/workflows/ci.yml/badge.svg)](https://github.com/iceglint/azimuthd/actions/workflows/ci.yml) · [![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)](pyproject.toml) · [![Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-green)](LICENSE)

[English](README.md) · [快速开始](docs/quickstart.zh.md) · [架构](docs/architecture.zh.md) · [中文文档目录](docs/README.zh.md) · [Agent 指南（英文）](llms.txt)

[v0.2.0 更新内容](docs/release-notes-v0.2.0.md)

[官方插件示例](examples/plugins/) · [插件开发指南](docs/writing-plugins.zh.md)

Azimuthd 是可自托管的编码 Agent 控制面：从 **Slack**、**QQ（OneBot v11 / NapCat）**
或**本地 CLI** 接入，把任务路由给 **DeepSeek Harness（DSH）**、**OpenAI Codex**、**AGY** 或 **Claude Code**。
它用 SQLite 持久化 Inbox/Outbox 并记录交付回执，用 Policy Packs 配置执行策略，
用 Dreaming 跑定时任务。DSH 薄插件负责检查和配置，不运行守护进程，也不持有会话状态。

```mermaid
flowchart LR
    IM["本地 CLI / Slack / OneBot"] --> I["持久输入队列"]
    I --> C["Azimuthd 路由和提示组装"]
    C --> H["Mock / DSH / Codex / AGY / Claude Code"]
    H --> O["SQLite 交付队列和回执"]
    O --> IM
    D["DSH 终端薄插件"] -->|"azimuthctl 与 Task API"| C
```

## 30 秒入门

在 Linux 上准备 Python 3.11+，进入可写目录：

```sh
python -m pip install azimuthd
azimuthctl init --data-dir ./demo
azimuthctl chat --config ./demo/config.json --once ping
# Mock (policy packs active): ping
```

不需要 IM 账号、API Key 或后台服务。加 `--json` 可查看回合、交付 ID 和
回执；不加 `--once` 则从标准输入逐行读入。也可以用
`docker compose run --build --rm chat` 体验。
也可以从 [GitHub Releases](https://github.com/iceglint/azimuthd/releases) 下载 wheel，或克隆仓库后在源码目录运行 `python -m pip install .`。

## 选 Azimuthd，还是轻量 IM 桥？

| 如果你需要… | 建议 |
| --- | --- |
| 把一个终端连到一个聊天窗口，不需要持久状态 | 轻量桥接工具 |
| 在多个 IM 或执行后端间路由，重启后继续处理队列，且能查交付回执 | Azimuthd |

## 让 coding agent 安装并验收

```text
先读 https://raw.githubusercontent.com/iceglint/azimuthd/main/llms.txt。
在新建虚拟环境里从 PyPI 安装 Azimuthd。
用全新的 ./demo 目录，按 llms.txt 跑离线 init、doctor 和 chat，展示回复和
已确认的交付回执；如失败，请指出具体命令。未经我明确指定目标，不修改已有配置、
不安装 DSH profile 插件、不连接真实 Slack / QQ 账号。
```

## 从 DSH 终端接入

使用 Node >=24.9、DSH >=0.2.2-rc.5 且 <0.3.0，并选择常用 profile：

```sh
dsh plugin --profile tui add dsh-plugin-azimuthd
```

在该 profile 中请 DSH 预览 Azimuthd 配置。只有显式请求应用时才写入配置。
[DSH 插件指南](docs/dsh-plugin.zh.md)说明如何通过 GitHub Release 备用安装以及凭据边界。

| 能力 | 独立 Azimuthd | DSH 薄插件 |
| --- | --- | --- |
| 持久输入、路由、Harness 执行及交付回执 | 负责执行和状态 | 查询 API |
| 本地 Mock、可选 Slack 与 OneBot v11 | 托管适配器 | 预览配置 |
| Policy Packs、Dreaming、事件及插件目录 | 管理配置和状态 | 暴露对应 CLI/API 操作 |
| 可选 DSH 空回复检查 | 不依赖 | 进程内执行，默认关闭 |

[Policy Packs](docs/policy-packs.zh.md) · [Dreaming](docs/dreaming.zh.md) ·
[事件](docs/events.zh.md) · [插件 SDK](docs/plugins.zh.md) ·
[OneBot v11](docs/qq-adapter.zh.md) · [贡献（英文）](CONTRIBUTING.md) · [安全（英文）](SECURITY.md)

Apache-2.0，见 [LICENSE（英文原文）](LICENSE)。

托管 IM 支持 DSH、OpenAI Codex、AGY 和 Claude Code；参见[自定义端点](docs/custom-providers.zh.md)与[语音转写](docs/voice.zh.md)。

### 包更新

默认不自动安装。`azimuthctl doctor` 可通过 24 小时只读缓存提示正式新版。
在 `config.json` 写入 `"auto_update": true` 或运行 `azimuthctl update --enable`
开启；`azimuthctl update --dry-run` 可预览。Slack／QQ 可用 `!update status`
查状态，owner 可用 `!update every 6h` 调节节奏。Git／editable、容器、系统托管
Python 和只读环境不会被改动。`AZIMUTHD_NO_AUTO_UPDATE=1` 停止安装，
`AZIMUTHD_NO_UPDATE_CHECK=1` 停止注册表探测。详见
[快速开始](docs/quickstart.zh.md#包更新)和 [DSH 插件](docs/dsh-plugin.zh.md#插件更新)。
