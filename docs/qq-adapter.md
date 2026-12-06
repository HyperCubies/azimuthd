# QQ via OneBot v11

[简体中文](qq-adapter.zh.md)

Install `azimuthd[qq]` and run a **OneBot v11 bridge you provision yourself**
(such as NapCat, LLOneBot, or Lagrange). Azimuthd does not install or operate a
QQ client. Choose one gateway for the bridge account:

- **Built-in gateway (recommended for a new local setup):** run
  `azimuth-qq-gateway --config ./qq-state/config.json`. It connects to the bridge's
  forward WebSocket, stores messages and ACK positions in local SQLite, and uses
  standard OneBot HTTP actions to send messages and fetch media.
- **Existing external gateway:** leave it running and keep
  `providers.qq.base_url` (or `CORTEX_QQ_GATEWAY_URL`), the independent QQ listener,
  and existing credentials unchanged. Do not start the built-in gateway or
  run both listeners for the same account/routes.

## Built-in setup

1. Run `azimuthctl init --data-dir ./qq-state --platform qq --harness dsh`.
2. Add the following `providers.qq` entry in the generated `config.json`.
   Set the two endpoints to your bridge's HTTP and forward WS addresses.
   Put the bridge's access token in `onebot.token` beside the config, outside
   agent workspaces (owner-only permissions); omit `onebot_token_file` if your
   bridge has no access token. File paths here are relative to `config.json`.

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

3. Add each authorized QQ group to `platforms.qq.groups` in `routes.json`.
   Below is one private-group example (replace all IDs, owner paths and the
   executable). The consumer ID and channel are stable labels: keep them when
   restarting the host. Do not point `archive_source` or the route's business
   `db_path` at the gateway inbox database. Leave the route's direct OneBot
   HTTP transport disabled (`napcat_base_url: null`) in built-in mode so QQ
   media uses the gateway checks.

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

4. On a fresh setup, initialize the example route's business source with
   `sqlite3 /srv/azimuth/state/qq-business.sqlite3 'PRAGMA user_version=0;'`
   after creating the service-owned state directory. Leave an existing
   business database unchanged. Start `azimuth-qq-gateway --config ./qq-state/config.json`. Check
   `http://127.0.0.1:9088/health` for `onebot_ws_connected: true` and
   `/api/groups` for discovery. It discovers all bridge groups but only
   collects WS messages for enabled configured routes (or explicit archive
   routes). Restart the gateway after altering its source routes. Run the
   Core, workers and appropriate QQ host as in the
   [managed example](../deploy/cortex/config.example.json), **without** also
   starting the separate QQ WS listener. Send an authorized group message and
   check its reply in QQ.

### Data, media and network

- Default bind is `127.0.0.1:9088`, and the default database is
  `<data_dir>/qq-gateway/gateway.sqlite3` on a local filesystem. Override
  `local_gateway.host`, `port`, or `data_dir` explicitly. Match the URL in the
  provider and route config to the bind. Non-loopback requires an explicit
  client-facing `providers.qq.base_url` and `local_gateway.token_file`; set
  the corresponding bearer credential on the provider and host, and restrict
  access with a firewall and TLS termination. This is a trusted adapter API,
  not an agent-facing or multi-tenant service.
- For a local bridge, list only dedicated media cache directories in
  `media_roots` (remove the example if not used); the gateway must see the
  same paths as the bridge. For a bridge returning media URLs, list the
  exact approved `scheme://host[:port]` origins in `media_origins`. Both
  lists default to empty. Redirects and arbitrary URLs/paths are rejected.
  DNS origins must resolve to public addresses; use an explicit address
  origin if your trusted bridge serves media on a private address.
- Image and voice can be fetched by message and media index. Each media read
  is limited to 16 MiB and 15 seconds. The gateway requests WAV from OneBot;
  if the bridge returns SILK, optional `pilk` in the gateway environment
  decodes it and the gateway wraps the PCM as WAV (no gateway-side FFmpeg
  required). A missing decoder reports `silk_decoder_unavailable`.
- Built-in mode covers standard group messaging, reliable intake, history
  and image/voice retrieval. Provider-specific reactions, mobile presence,
  voice send-back workflows that require bridge-specific endpoints, and
  nonstandard file/sticker actions need the corresponding external gateway.
  Standard OneBot `record` segments are supported on the canonical send API.
- SQLite preserves records and independent consumer positions across
  restarts. An event remains pending until its matching ID and position are
  ACKed. OneBot v11 does not guarantee WS replay for events emitted while
  the gateway itself is disconnected; run it independently of Core updates.

## Route isolation and turn timeouts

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
