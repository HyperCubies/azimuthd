# Slack 独立部署

[English](README.md) · [中文文档目录](../../docs/README.zh.md)

安装 Azimuthd 及 Slack 依赖。使用示例 JSON 作为模板，替换工作区、可执行文件和凭据文件路径。将 `cortex-config.example.json`、`slack-config.example.json`、`profile-preferences.v1.json` 分别配置到 `/srv/cortex/config.json`、`/srv/cortex/slack-adapter/config.json`、`/srv/cortex/profile-preferences.json`。创建 Slack 配置中引用的工作区和 Codex home，将 `workspace-template` 复制到工作区。使用其他配置位置时，设置 `CORTEX_CONFIG`。示例只启用选定的频道，不会启用全部已加入频道；确保仅服务用户能读取运行配置和凭据文件。

根据 [Slack 应用清单](slack-app-manifest.yaml)创建应用、启用 Socket Mode，并将安装好的应用邀请到目标频道。在服务用户的 `~/.config/cortex/slack.env` 填写应用令牌和机器人令牌。`cortex-setup-slack` 是仓库脚本，不是 wheel 命令。下载 [脚本](https://raw.githubusercontent.com/iceglint/azimuthd/v0.3.1/deploy/standalone/cortex-setup-slack)，在已安装 `azimuthd[slack]` 的虚拟环境运行 `python ./cortex-setup-slack --help`，正式运行时用 `CORTEX_CONFIG` 指向已准备好的 Core 配置。只授权明确选定的协作者管理共享服务器凭据，分别启动已配置的监听器和工作进程。

`workspace-template` 提供状态命令和无界面登录说明。使用已认证的执行后端前，先在选定频道用 `!help` 验证。

## 路径与可选集成

- Core 配置用参数或 `CORTEX_CONFIG` 指定；状态目录用 `CORTEX_DATA_DIR` 指定。不指定时优先使用已存在的 `/srv/cortex`，否则使用 XDG 状态目录。用户级配置位于 XDG 配置目录。
- 执行后端按显式配置、`CORTEX_CODEX_EXECUTABLE` / `CORTEX_AGY_EXECUTABLE` / `CORTEX_DSH_EXECUTABLE`、PATH 的顺序查找。自定义 OpenAI 兼容端点见[接入指南](../../docs/custom-providers.zh.md)。
- 私域基础设施指导可用 `CORTEX_INFRASTRUCTURE_CONTEXT` 指向 Markdown 文件；为私域会话配置 `infrastructure_guide` 时，可指向部署的工具索引。`CORTEX_SHARED_TOOLS_DIR` 可指定外部工具集。
- 可选路由目标不预填。`CORTEX_FEED_CHANNEL` 用于偏好通知，`CORTEX_INCIDENT_REPAIR_CHANNELS` 用于故障优先路由，`CORTEX_NON_COORDINATOR_CHANNELS` 用于上游会话解析；后两项接受逗号分隔的频道 ID。
- 本地公式渲染配置可使用 `CORTEX_RENDER_SERVICE_ROOT`（Markdown/KaTeX 模块）、`CORTEX_PLAYWRIGHT_RUNTIME`（Node、Chromium 和 Playwright）及 `CORTEX_RENDER_TIMEOUT`（秒，默认 30）。

## 平台路由

Slack 和 QQ 沿用现有频道／群组配置结构。本地平台也使用同一声明式文件：

```json
{"platforms":{"cli":{"routes":{"local":{"workspace":"/srv/cortex/workspace"}}}},
 "defaults":{"policy_packs":"all"}}
```

适配器可直接注册 `PlatformAdapter` 对象，也可通过 Python 入口点组 `cortex.platforms` 暴露。Core 按需启用平台扩展；`RouteTable.session_policy(platform, channel)` 按路由、平台、全局的顺序查找策略。显式空列表不等于未设置。

### 可选 Dreaming 定时示例

`dreaming.cron.example` 和 `dreaming-preview.{service,timer}.example` 仅展示
本地定时**干跑**。安装前需改成实际路径；初始化不会复制或启用它们。
真实派发需要配置任务并满足执行器授权（Task API 还需有效租约），不要在
cron 或 unit 中写入 task token。

## 富排版

wheel 自带渲染源码，不捆绑 Node 依赖、Chromium 或 Emoji 字体。

```sh
pip install 'azimuthd[rendering]'
azimuthctl init --data-dir ./demo
export CORTEX_DATA_DIR="$PWD/demo"
azimuthctl render setup
azimuthctl render status --json
azimuthctl serve
# 在使用相同数据目录的另一个终端中：
md-render render report.md --layout landscape -o ./images
```

安装需要 Node.js 22.12+、npm 和 Chromium 的[系统依赖](https://playwright.dev/docs/browsers)。
最小 Linux 镜像还需安装 CJK 字体（如 Noto Sans CJK）。浏览器会按系统查找字体，
也可用 `RENDER_SERVICE_SANS_FONT`、`RENDER_SERVICE_CJK_FONT`、
`RENDER_SERVICE_MONO_FONT` 指定本机字体族。安装器下载并校验
[Noto Emoji COLRv1](https://github.com/googlefonts/noto-emoji/tree/v2.051/fonts)，
按 [OFL 1.1](../../src/cortex/rendering/service_assets/Noto-Emoji-OFL.txt) 授权；
实际渲染不访问 Mermaid CDN。

离线时用 `render setup --chromium PATH --emoji-font PATH` 复用现有文件，并
预填锁定依赖对应的 npm 缓存后设置 `npm_config_offline=true`。仅字体下载失败时
会明确报告回退到系统 Emoji。默认运行时位于 `<data_dir>/render-runtime`，
用 `CORTEX_RENDER_RUNTIME_DIR` 或 `--runtime-dir` 可覆盖。

`azimuthctl serve` 在可用时自动启动本机渲染器、退出时回收；未安装仍能正常
处理文本。端口默认由系统选取，也可用 `renderer_port` 固定。显式
`renderer_url` 优先，`renderer_enabled: false` 则关闭自动启动。
独立部署可用 `azimuthctl render serve --port 18186` 并为各 Slack/QQ
进程配置 `renderer_url`；Slack 局部公式默认发现同一份源码和运行时。

默认 Compose 镜像仍不安装浏览器。可通过 `renderer_url` 接入私网渲染器，
或在自定义镜像中安装 Node/Chromium 依赖后，以服务用户运行 setup。
不要把无认证的渲染端口暴露到公网。
