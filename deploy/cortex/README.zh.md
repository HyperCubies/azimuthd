# Linux 托管进程

[English](README.md)

新装请在虚拟环境安装 wheel，再初始化数据（以下路径均为示例）：

```sh
python3 -m venv /opt/azimuthd
/opt/azimuthd/bin/python -m pip install 'azimuthd[qq]'
/opt/azimuthd/bin/azimuthctl init --data-dir /var/lib/azimuthd --platform qq --harness codex
```

让对应目录的所有者安装与初始化。unit 示例使用专用账号和组 `azimuthd`，
请按环境调整路径、服务账号、凭据和 Harness 的 PATH。数据及凭据仅对服务账号
开放。wheel 模式不设 `checkout`；新装无需启动源码部署用的 router、activity、
watchdog 或 scheduler 示例。

| 模式 | 按顺序启动 | 检查点 |
| --- | --- | --- |
| 内置 QQ | OneBot 桥 → `azimuth-qq-gateway` → `azimuthctl service` → `azimuthctl workers` → 按群类型运行 `azimuthctl qq-private`、`qq-public` | 网关 WS 已连接；Core、QQ Host 的 `/health` 正常；`workers-health.json` 有近期心跳；群里收到 `!help` 回复，回执已确认。[完整 QQ 步骤](../../docs/qq-adapter.zh.md)。 |
| 已有 QQ 网关 | 保持现有网关和独立 OneBot listener → service → workers → 对应 QQ Host | 不改订阅和凭据；同一路由不要再开内置网关。 |
| Slack | 配置 Socket Mode 应用和路由 → `python -m cortex_input.daemon slack --config …` → service → workers → `azimuthctl slack --config … --host-config …` | listener 已连接、Core 和 Host 健康、指定频道能收到 `!help` 回复。[Slack 配置](../standalone/README.zh.md)。 |

Azimuthd 进程都使用同一个 `--config /var/lib/azimuthd/config.json`。
安装 unit 前先编辑并移除 `.example` 后缀；不使用 systemd 也可用前台命令运行。
如果开启包更新，wheel 替换后重启所有仍在使用旧包的进程，或在更新策略中
显式配置完整 unit 列表。Git 模式保留 `checkout`、对应源码导入路径及原有的
代次切换机制，不走 pip 自动更新。

## Git checkout 命令入口

wheel 安装会自动生成 `azimuthctl` 与 `azimuth-task`；本机 Git checkout 模式不安装 wheel。
将已部署版本的 `bin/azimuthctl`、`bin/azimuth-task` 链接到宿主服务使用的共享 Python 环境
`bin/`（与原 `cortex-*` 链接并存，不覆盖既有文件）。先把示例变量改为实际路径：

```sh
runtime=/path/to/deployed/checkout
cli_dir=/path/to/service/python/bin
ln -sT "$runtime/bin/azimuthctl" "$cli_dir/azimuthctl"
ln -sT "$runtime/bin/azimuth-task" "$cli_dir/azimuth-task"
```

Controller Center 的 `cortex-plugin sync` 生成公开目录，
将 `azimuth-task` 和 `cortex-task` 指向同一租约客户端，不投影宿主管理命令。
可在私域工作线程运行 `azimuthctl --help`、`azimuthctl watch list` 和 `azimuth-task --help`；
沙盒也可通过 `cortex_task.help`、`cortex_task.request` 调用现有任务接口。
