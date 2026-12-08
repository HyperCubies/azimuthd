# DSH 原生 Azimuthd 插件

在当前 DSH profile 中调用独立的 Azimuthd 控制面。插件本身不启动服务，也不会在安装时执行构建脚本。[English](README.md)

## 安装与第一次使用

使用 Node ≥24.9、DSH 0.2.2-rc.5 或兼容的 0.2.x 和 pnpm。把示例的 `tui` 换成你实际使用的 profile：

```sh
dsh plugin --profile tui add dsh-plugin-azimuthd
```

若 npm 不可用，可从 v0.4.0 起的稳定版 [GitHub Releases](https://github.com/iceglint/azimuthd/releases) 下载插件 tarball，将绝对路径传给 `dsh plugin --profile tui add`。

打开同一 profile，说「帮我安装 Azimuthd，把当前工作区接到 DSH」。如果该 profile 已启用 DSH 插件管理工具，也可以先让它按包名安装插件。

1. **cortex_status** 检查 CLI、API 健康状况、适配器、工作区和当前会话是否受 Azimuthd 托管；未启动与未安装会分别报告。
2. **cortex_setup** 默认只预览。使用 Python ≥3.11，在目标环境执行返回的 pip 命令；未发布时请安装本次发布的 wheel。可指定 `dataDir`、`workspace`、`platforms`（mock/slack/qq）、`policyPacks` 和 `enableDreaming`。明确给出绝对目标目录和 `apply: true` 后才会调用 `azimuthctl init`，不传强制覆盖参数，随后检查 0700/0600 权限并运行 doctor。将 `CORTEX_CONFIG` 指向生成的配置再启动下次会话；Slack、QQ 凭据单独配置。
3. **cortex_control** 支持 `packs`（可传策略包 id 查看正文）、`dream_status`、`dream_plan`（必传任务 id）、`plugins_list`、`events_list`、`events_publish`。事件发布需具备服务身份；传入含 `event_id/type/subject/payload` 的 event 对象。一次发布结果不确定时不会再次发送。

在 profile 的 `cordis.patch.yml` 可配置：

```yaml
- id: azimuthd
  config:
    apiUrl: http://127.0.0.1:18184
    enableTurnCritic: false
```

API 地址优先级为插件配置、`CORTEX_API_URL`、本机默认地址。远端认证连接请使用 HTTPS；CLI 仍在 DSH 本机执行。订阅读取使用 `CORTEX_TASK_TOKEN`，事件发布使用 `CORTEX_SERVICE_TOKEN`，请勿在聊天中粘贴令牌。可配置 `pluginsDir/controllerId/accessTier/pluginPolicy` 以匹配部署的注册表策略，`dreamConfig` 可覆盖 Dreaming 配置路径。

非完全访问模式遵守 DSH 单次调用审批。不要在不受信任的 profile 中启用此宿主管理插件；Azimuthd 公开／桥接环境不注册。可选 critic 只对当前轮的空答复提醒一次，不判断答案真假；卸载后不再监听。源码测试和隔离实装命令见英文说明。

## 可选 npm 自动更新

在 `cordis.patch.yml` 已有 `azimuthd` 插件的 `config` 下加
`autoUpdate: true`（默认关）。可选 `autoUpdateIntervalHours`（1–168，默认
24）、`autoUpdateScope`（`stable`、`minor`、`patch`）、
`autoUpdateProfile`（通常自动推断）和 `npmRegistryUrl`（HTTP(S) origin）。
更新通过 `dsh plugin --profile <name> add` 安装固定正式版，并使用 Linux
`flock`；不重启当前会话。跳过 `desktop`、公开／半公开和托管任务。
`AZIMUTHD_NO_AUTO_UPDATE=1` 停安装，`AZIMUTHD_NO_UPDATE_CHECK=1` 停注册表探测。
用 `cortex_status` 或 `cortex_control update_status` 查看本地、远端版本及漂移。
