# QQ via OneBot v11 + QQ Gateway

[简体中文](qq-adapter.zh.md)

Install `azimuthd[qq]`. The QQ adapter uses two transport layers:

- **OneBot v11 bridge** (for example NapCat, LLOneBot or Lagrange):
  forward WebSocket (`providers.qq.onebot_ws_url`) ingests live events, and
  OneBot HTTP (`napcat_base_url`) handles native OneBot actions.
- **QQ Gateway HTTP API** (`providers.qq.base_url` or `CORTEX_QQ_GATEWAY_URL`):
  durable inbound recording, reliable consumption, group discovery, and
  confirmed outbound delivery require gateway endpoints (`/api/groups`,
  `/api/inbound/record`, reliable consume/ack, and `/api/outbound/send`).
  **Configuring only a bare OneBot URL and a route skeleton is not sufficient
  to run the full durable QQ path.**

Bridge and gateway setup are independent of Azimuthd; bind their endpoints to
loopback or a trusted private network, and never place tokens in routes or in an
agent's workspace.

1. Generate a starting config with
   `azimuthctl init --data-dir ./qq-state --platform qq --harness dsh`.
2. Start from the [managed deployment example](../deploy/cortex/config.example.json)
   for the listener, ingress, worker and independent private/public hosts.
   Set `providers.qq.base_url` (or `CORTEX_QQ_GATEWAY_URL`),
   `providers.qq.onebot_ws_url`, `napcat_base_url` for HTTP actions,
   `onebot_token_file`, bot identity (`bot_qq_id`), and registry paths to
   deployment-owned values.
3. Configure each bound group completely in `routes.json`. In addition to
   `scope` and `workspace`, `parse_route` requires deployment-specific runtime
   fields such as `configuration.bindings[gid]`, `authorized_senders`, and
   `bot_qq_id`. Omit real IDs from files you distribute.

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

**Private:** bind only authorized owners/collaborators to the intended workspace
for remote control and in-flight interaction. **Public:** give the group a
separate sandboxed workspace, backend state and tool policy without private host
access. A route scope is classification, not a sandbox implementation: configure
and validate the public execution policy before enabling the listener for that
group. Never use the private owner's workspace or credentials as a fallback.
Check actual receipt of an allowed message in each authorized route before
putting a new deployment in service.

Set `turn_timeout_seconds` on a QQ group route (alongside `agent` and
`configuration`) to override the Azimuthd turn budget for that group. JSON
`null` disables the turn deadline, including on retry/fallback; a positive
number sets a budget in seconds. The runtime still checks native startup and
transport operations, and keeps the task credential on an expiring lease that
the running worker renews. User interrupts and lost-worker recovery still apply.

Without a group-level override, `configuration.agy.turn_timeout_seconds` is the optional
Azimuthd turn budget for both persistent and per-request sessions. When omitted,
AGY uses the effective `configuration.codex.turn_timeout_seconds` for the group,
as persistent sessions did before. Legacy AGY `print_timeout_seconds` and
`process_timeout_seconds` are accepted for configuration compatibility but do
not set the deadline for an ACP turn. To retain a deliberate per-request
deadline previously specified as `print_timeout_seconds`, set it explicitly
as `agy.turn_timeout_seconds`.

See [Voice transcription](voice.md) for ASR setup and QQ SILK conversion.
