# 通过 OneBot v11 接入 QQ

[English](qq-adapter.md) · [中文文档目录](README.zh.md)

安装 `azimuthd[qq]`，自行准备一个 **OneBot v11 桥**（例如 NapCat、LLOneBot、
Lagrange）。Azimuthd 不安装或操作 QQ 客户端。同一账号和路由选择一种 Gateway：

- **内置本地 Gateway（新装推荐）**：运行
  `azimuth-qq-gateway --config ./qq-state/config.json`。它连接桥的正向 WebSocket，
  用本地 SQLite 保存消息和 ACK 位置，并通过 OneBot 标准 HTTP 动作发送消息、取回媒体。
- **已有外接 Gateway**：保持 `providers.qq.base_url`（或 `CORTEX_QQ_GATEWAY_URL`）、
  独立 QQ 监听进程及现有凭据不变，不启动内置 Gateway。不要为同一账号、路由同时运行两套监听。

## 使用内置 Gateway

1. 运行 `azimuthctl init --data-dir ./qq-state --platform qq --harness dsh`。
2. 在生成的 `config.json` 中加入以下配置。HTTP 和 WS 地址换成你自己的桥。
   如桥启用了 Access Token，把它放在配置文件旁的 `onebot.token`，
   使用仅服务账号可读的权限，不放入 Agent 工作区；没有令牌则省略 `onebot_token_file`。
   下例相对路径以 `config.json` 所在目录为准。

```json
{
  "entrypoints": {
    "qq-private": "cortex_qq.service:run_private",
    "qq-public": "cortex_qq.service:run_public"
  },
  "providers": {
    "qq": {
      "base_url": "http://127.0.0.1:9088",
      "bot_user_id": "100000001",
      "factory": "cortex_qq.provider:create_provider",
      "binding_factory": "cortex_qq.bindings:create_bindings",
      "onebot_token_file": "onebot.token",
      "local_gateway": {
        "onebot_http_url": "http://127.0.0.1:3000",
        "onebot_ws_url": "ws://127.0.0.1:3001/",
        "media_roots": ["/absolute/path/to/bridge-media-cache"],
        "media_origins": []
      }
    }
  }
}
```

3. 把获授权的 QQ 群加入 `routes.json` 的 `platforms.qq.groups`。下例是一个私域群，
   替换其中的 ID、私有路径和可执行文件。消费 ID 和 channel 是稳定标识，不随重启改动。
   `archive_source` 和路由的业务 `db_path` 不要指向网关收件库。
   内置模式中把路由的直连 OneBot HTTP（`napcat_base_url`）设为 `null`，让媒体经过网关校验。

```json
{
  "schema_version": 2,
  "platforms": {
    "qq": {
      "groups": {
        "100000011": {
          "scope": "private",
          "workspace": "/srv/azimuth/work",
          "agent": "dsh",
          "archive_source": "/srv/azimuth/state/qq-business.sqlite3",
          "reliable_consumer_id": "local-group-100000011",
          "reliable_consumer_channel": "local-qq",
          "configuration": {
            "qqbot_base_url": "http://127.0.0.1:9088",
            "napcat_base_url": null,
            "db_path": "/srv/azimuth/state/qq-business.sqlite3",
            "media_root": "/srv/azimuth/state/qq-media",
            "bot_qq_id": "100000001",
            "authorized_senders": ["100000002"],
            "codex": {"executable": "/usr/local/bin/codex"},
            "bindings": {
              "100000011": {"env_path": "/srv/azimuth/state/group.env"}
            }
          }
        }
      }
    }
  }
}
```

4. 全新安装时，先建好由服务账号持有的状态目录，用
   `sqlite3 /srv/azimuth/state/qq-business.sqlite3 'PRAGMA user_version=0;'`
   初始化示例路由的业务库；已有业务库不动。启动
   `azimuth-qq-gateway --config ./qq-state/config.json`，用
   `http://127.0.0.1:9088/health` 确认 `onebot_ws_connected: true`，
   用 `/api/groups` 查看群发现。网关可发现桥中的全部群，但只从 WS 采集已启用的配置群
   或明确声明的归档群。修改网关收集路由后重启网关。
   参照[托管部署配置](../deploy/cortex/config.example.json)运行 Core、Worker
   和对应 QQ Host，**不要再启动独立的 QQ WS 监听器**。用获授权的群消息验证实际回复。

### 数据、媒体和网络

- 默认监听 `127.0.0.1:9088`，数据库默认是本地文件系统上的
  `<data_dir>/qq-gateway/gateway.sqlite3`。可明确设置 `local_gateway.host`、
  `port`、`data_dir`；provider 和路由中的网关地址需与其对应。非回环绑定
  必须指定客户端访问地址 `providers.qq.base_url` 和 `local_gateway.token_file`；
  为 provider 和 QQ Host 配置对应的 Bearer 凭据，并用防火墙和 TLS 反代限制访问。
  这是受信任的适配器 API，不是供 Agent 或多租户直连的服务。
- 桥返回本地文件路径时，在 `media_roots` 中只列专用媒体缓存目录（不用就删掉示例）；
  网关与桥须能看到相同文件路径。桥返回 URL 时，在 `media_origins` 中列出信任的精确
  `scheme://host[:port]`。两项默认均为空。拒绝任意来源、越界路径和重定向。
  域名须解析为公网地址；如可信桥在私网提供媒体，显式使用其 IP 来源。
- 图片和语音按消息与媒体序号取回。每次媒体读取上限为 16 MiB、15 秒。网关优先向桥请求
  WAV；如果仅返回 SILK，可在网关环境安装可选的 `pilk`，网关将解码后的 PCM
  封装为 WAV（不需要网关侧 FFmpeg）；没有解码器时返回 `silk_decoder_unavailable`。
- 内置模式覆盖标准群消息、可靠入站、历史和图片/语音读取。桥特有的贴表情、移动端
  Presence、依赖扩展 API 的语音回传工作流，以及非标准文件/贴纸操作仍使用相应的外接网关。
  标准 OneBot `record` 消息段可通过规范发送 API 转发。
- SQLite 跨重启保留消息与各消费者确认位置；未收到匹配的 ACK 前，消息保持待交接。
  OneBot v11 不保证补发网关断线期间产生的 WS 事件，所以网关应独立于 Core 更新及重启。

## 路由隔离和回合超时

**私域：**只把获授权的所有者和协作者绑定到选定工作区，以便远程控制或在任务运行中交互。**公开群：**使用隔离的工作区、后端状态和工具策略，不得访问私域宿主。路由里的 `scope` 只标识类别，不会自动创建沙箱；启用该群监听前要配置并验证公开执行策略。不得回退到私域所有者的工作区或凭据。新部署投入使用前，在每条已授权路由上验证允许的消息确实收到回执。

在 QQ 群路由上设置 `turn_timeout_seconds`（与 `agent`、`configuration` 同级）可覆盖该群的回合预算。JSON `null` 关闭回合期限，包含重试和回退；设置为正数表示秒数。运行时仍会检查原生启动和传输，任务凭据仍使用由工作进程续期的租约。用户中断和工作进程丢失后的恢复机制不变。

群路由未覆盖时，`configuration.agy.turn_timeout_seconds` 可为持久会话及按请求建会话设定 AGY 回合预算。若也未设置，AGY 沿用该群生效的 `configuration.codex.turn_timeout_seconds`，与原来持久会话的行为相同。旧的 `print_timeout_seconds` 和 `process_timeout_seconds` 为兼容仍可读取，但不设定 ACP 回合期限。如果此前通过 `print_timeout_seconds` 为按请求会话刻意设置了期限，请将其显式迁到 `agy.turn_timeout_seconds`。

[语音转写与 QQ SILK 格式说明](voice.zh.md)。
