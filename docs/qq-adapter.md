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
      "owner_user_id": "100000002",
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

3. In schema v3 `routes.json`, add a group under `platforms.qq.groups`. The
   group ID is the object key; the bot must already be a member of the group.
   A private workbench:

```json
{"100000011": {
  "name": "research",
  "access": "private",
  "authorized_senders": ["100000002"]
}}
```

   A public community (az-like):

```json
{"100000022": {
  "access": "public",
  "preset": "az_like"
}}
```

   Set `providers.qq.bot_user_id` and `providers.qq.owner_user_id` in
   `config.json`. Authorized private senders do not gain owner privileges.
   Models inherit `defaults.qq.model` then `model_roles.default`. By default
   each private group gets its own workspace under `defaults.workspace_root`
   (or `<data_dir>/workspaces`), and each public group has its own
   `<data_dir>/public/<group_id>/{workspace,codex-home,agy-home}`.

4. Run the gateway, Core, worker and the QQ host for the chosen access tier.
   Check gateway `/health` and `/api/groups`. The built-in gateway reads group
   collection changes from `routes.json` without reconnecting to OneBot.
   An external gateway still needs to collect the configured group.

### Multiple groups, separate workbenches; one group, parallel work

Private groups default to one coordinator. Ask it to take on work, ask
“what is running?”, or request a merged card of the steps. The background
workers use `model_roles.worker`, falling back to the default role if no
worker role is declared. Routing and progress cards use deterministic rules
without a separately configured `fast` role or when its call fails.
Explicit `routed` (route each message to a work thread) and `direct`
(no coordinator policy) remain available.

From a private coordinator, the owner can ask to add a group or change an
existing group's execution mode. The assistant displays the route, workspace
and model before asking for a separate confirmation. Reply with the short
confirmation sentence it shows; an “okay” from a different user, an earlier
turn, or about a different preview does not write configuration.
Terminal equivalents: `azimuthctl qq groups`,
`azimuthctl qq add-group 100000011 --access private`, and
`azimuthctl qq set-mode 100000011 --mode direct`. In-place mode changes do
not change the access tier of an existing group.

The public preset responds to @mentions, uses independent request sessions
with same-sender reply/short-window continuation (900s for quoted replies,
180s for explicit unquoted continuation, six turns), and uses compact group
context and native mentions. It forwards text over 450 characters as a
merged card when the bridge supports native forwarding. Model listing and
member calibration/configuration are not available in public; the
configured QQ owner can switch the public group's model. Optional top-level
switches: `status_reactions`, `active_participation`, `group_schedules`.
The built-in gateway uses the configured bridge's merged-forward actions;
a bridge without those extensions cannot deliver a native process card.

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

### Help and personal calibration

Send !help, !h, or /help; append commands, models, or integrate for a
topic. Full-width ！ is accepted. Where subscription is set to at-only,
mention the bot on the command **and on each questionnaire reply**; this
does not change which messages the gateway admits. Quote a previous bot
message to continue that conversation where the route permits it.

!m and !m list show the current model and the enabled directory. If you
are allowed to switch models, copy an exact !m HARNESS/MODEL command
from help (the command may also use /model). A group with
model_list_enabled: false still supports looking up the current model.

Use !calibrate or /calibrate to start; optional arguments are start,
status, reset and cancel. Replies advance only your draft in that group.
A public group must explicitly set allow_member_calibration: true on the
binding. Answers and cards are ordinary visible group messages; choose a
restricted group if you do not want other members to see them.

### Turn status reactions

Version 3 QQ routes show turn status reactions by default in private and
public groups. Set `"status_reactions": false` on a group to disable the
built-in status sequence. Routes with their own working or completion emoji
keep their existing custom behavior unless they explicitly enable the sequence.
The built-in gateway uses the OneBot `set_msg_emoji_like` extension. It only
writes reactions for messages in configured chats, never for archive-only
groups. If the protocol endpoint lacks the extension, replies still work;
they just have no turn status reactions.
