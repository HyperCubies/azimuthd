# 快速开始

[English](quickstart.md) · [中文文档目录](README.zh.md)

## 1. 跑一次离线对话

准备 Python 3.11+，在可写目录执行下方命令。备用方式：从 [GitHub Releases](https://github.com/iceglint/azimuthd/releases) 安装 wheel，或克隆仓库后在源码目录运行 `python -m pip install .`。

```sh
python -m pip install azimuthd
azimuthctl init --data-dir ./demo --dry-run --json
azimuthctl init --data-dir ./demo
azimuthctl doctor --config ./demo/config.json
azimuthctl chat --config ./demo/config.json --once "ping" --json
```

JSON 结果包含回复文本、回合 ID、交付 ID 和已确认的终端回执。初始化会将数据目录权限设为 0700，配置文件权限设为 0600。默认在 `$CORTEX_DATA_DIR` 或 `./cortex-data` 下保存数据和工作区，并启用 Mock 路由与默认策略包。

API 未启动时，doctor 给出警告；API 能响应但自报故障时，doctor 返回错误。复用非默认位置的配置可设置 `CORTEX_CONFIG`。`--force` 会替换生成的路由与配置，先检查或备份本地改动。`--enable-dreaming` 只生成空任务列表，配置并调用任务前不会运行。

容器方式：`docker compose run --build --rm chat` 运行同样的离线对话；`docker compose up --build -d --wait cortex` 启动本地 Core API，不启动 IM 监听。API 默认绑定容器回环地址，不向宿主发布端口；该入口不启动托管路由器、工作进程或故障处理桥。API 和演示对话各有发件队列消费者，应使用不同的存储。

## 2. 使用 DSH 代替 Mock

终端插件可用 `dsh plugin --profile tui add dsh-plugin-azimuthd` 安装；离线备用包见 [DSH 插件指南](dsh-plugin.zh.md)。

先安装 DSH。默认 DSH 在后台无头运行，必须设置 `DEEPSEEK_API_KEY`，
只登录网页不够。把密钥设在运行 Azimuthd 的环境中；作为服务运行时，
也可写入权限为 0600 的 `deepseek.env`，并通过 `config.json` 的
`deepseek_api_key_file` 指定路径。然后创建独立状态目录：

```sh
azimuthctl init --data-dir ./dsh-demo --dsh-executable "$(command -v dsh)"
azimuthctl doctor --config ./dsh-demo/config.json
azimuthctl chat --config ./dsh-demo/config.json --harness dsh --once "Say hello"
```

最后一条会通过 DSH 调用已配置的模型服务，不是离线 Mock，可能产生模型用量。本机所有者的终端属于可信入口；请选择你确实要让 DSH 访问的工作区。另见 [DSH 插件指南](dsh-plugin.zh.md)。

托管 IM 支持 DSH、OpenAI Codex、AGY 和 Claude Code。另见[自定义端点](custom-providers.zh.md)
与[语音配置](voice.zh.md)。

**WSL2：** SQLite 和 Unix socket 的状态目录请放在 Linux 文件系统
（如 `~/azimuthd-data`），避开 `/mnt/*`。Windows 11 22H2 及以上可在
`%USERPROFILE%/.wslconfig` 的 `[wsl2]` 段设置
`networkingMode=mirrored`，通过 `127.0.0.1` 访问 Windows 侧 OneBot 桥；
使用默认 NAT 时改用 Windows 主机 IP。
参见 [Microsoft WSL 网络文档](https://learn.microsoft.com/windows/wsl/networking)。

## 3. 添加真实 IM 适配器

`azimuthctl init --platform slack` 或 `--platform qq` 仅生成路由骨架，不会注册机器人、生成凭据或启动工作进程。开发时可以保留 Mock 路由作为本地入口；不要让本地对话与 IM 发件队列共用同一存储。

- **Slack：**安装 `azimuthd[slack]`，按 [Socket Mode 清单和独立部署指南](../deploy/standalone/README.zh.md) 创建应用，并绑定明确选定的频道和工作区。托管服务与监听器布局参照[部署示例](../deploy/cortex)。
- **QQ / OneBot v11：**安装 `azimuthd[qq]`，按 [QQ 适配器指南](qq-adapter.zh.md) 配置桥接、监听和各群路由。

按适配器要求配置凭据文件。Compose 可以把部分宿主环境变量传给容器，但仅设置变量不会完成适配器配置或启动其进程。
