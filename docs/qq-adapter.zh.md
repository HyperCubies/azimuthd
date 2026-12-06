# 通过 OneBot v11 和 QQ Gateway 接入 QQ

[English](qq-adapter.md) · [中文文档目录](README.zh.md)

安装 `azimuthd[qq]`。QQ 适配器通过两层传输接入：

- **OneBot v11 桥**（例如 NapCat、LLOneBot 或 Lagrange）：正向 WebSocket（`providers.qq.onebot_ws_url`）接收实时事件；OneBot HTTP（`napcat_base_url`）执行原生 OneBot 操作。
- **QQ Gateway HTTP API**（`providers.qq.base_url` 或 `CORTEX_QQ_GATEWAY_URL`）：入站持久记录、可靠消费、群发现及带确认的发送均需 Gateway 接口（`/api/groups`、`/api/inbound/record`、可靠消费与确认接口、`/api/outbound/send`）。**只填 OneBot URL 加路由骨架，无法跑通完整的可靠 QQ 链路。**

桥接和 Gateway 独立于 Azimuthd 配置。请将端点绑定到回环地址或可信私网，不要在路由或 Agent 工作区放入令牌。

1. 运行 `azimuthctl init --data-dir ./qq-state --platform qq --harness dsh` 生成初始配置。
2. 参照[托管部署配置示例](../deploy/cortex/config.example.json)配置监听、入口、工作进程及独立的公私域宿主。设置 `providers.qq.base_url`（或 `CORTEX_QQ_GATEWAY_URL`）、`providers.qq.onebot_ws_url`、用于 HTTP 操作的 `napcat_base_url`、`onebot_token_file`、机器人身份 `bot_qq_id` 和插件注册表路径，值由部署方填入。
3. 在 `routes.json` 为每个绑定的群提供完整路由。除 `scope` 与 `workspace`，`parse_route` 还需要部署相关的运行字段，例如 `configuration.bindings[gid]`、`authorized_senders` 和 `bot_qq_id`。不要在对外分发的文件中填入真实 ID。

```json
{
  "schema_version": 2,
  "platforms": {
    "qq": {
      "groups": {
        "100000011": {
          "scope": "private",
          "workspace": "/srv/cortex/work/private",
          "bot_qq_id": "100000001",
          "authorized_senders": ["100000002"],
          "configuration": {
            "bindings": {
              "100000011": {"workspace": "/srv/cortex/work/private"}
            }
          }
        },
        "100000012": {
          "scope": "public",
          "workspace": "/srv/cortex/work/public",
          "session_mode": "per_request",
          "bot_qq_id": "100000001",
          "configuration": {
            "bindings": {
              "100000012": {"workspace": "/srv/cortex/work/public"}
            }
          }
        }
      }
    }
  }
}
```

**私域：**只把获授权的所有者和协作者绑定到选定工作区，以便远程控制或在任务运行中交互。**公开群：**使用隔离的工作区、后端状态和工具策略，不得访问私域宿主。路由里的 `scope` 只标识类别，不会自动创建沙箱；启用该群监听前要配置并验证公开执行策略。不得回退到私域所有者的工作区或凭据。新部署投入使用前，在每条已授权路由上验证允许的消息确实收到回执。

在 QQ 群路由上设置 `turn_timeout_seconds`（与 `agent`、`configuration` 同级）可覆盖该群的回合预算。JSON `null` 关闭回合期限，包含重试和回退；设置为正数表示秒数。运行时仍会检查原生启动和传输，任务凭据仍使用由工作进程续期的租约。用户中断和工作进程丢失后的恢复机制不变。

群路由未覆盖时，`configuration.agy.turn_timeout_seconds` 可为持久会话及按请求建会话设定 AGY 回合预算。若也未设置，AGY 沿用该群生效的 `configuration.codex.turn_timeout_seconds`，与原来持久会话的行为相同。旧的 `print_timeout_seconds` 和 `process_timeout_seconds` 为兼容仍可读取，但不设定 ACP 回合期限。如果此前通过 `print_timeout_seconds` 为按请求会话刻意设置了期限，请将其显式迁到 `agy.turn_timeout_seconds`。

[语音转写与 QQ SILK 格式说明](voice.zh.md)。
