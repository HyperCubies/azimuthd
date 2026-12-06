# Quickstart

[简体中文](quickstart.zh.md)

## 1. Run an offline turn

Install Python 3.11+ and run the commands below from a writable directory. You can also install the wheel from [GitHub Releases](https://github.com/iceglint/azimuthd/releases), or clone the repository and run `python -m pip install .` in the checkout.

```sh
python -m pip install azimuthd
azimuthctl init --data-dir ./demo --dry-run --json
azimuthctl init --data-dir ./demo
azimuthctl doctor --config ./demo/config.json
azimuthctl chat --config ./demo/config.json --once "ping" --json
```

The JSON result contains text, a turn ID, a delivery ID and a confirmed terminal
receipt. Initialization makes the data directory private (0700) and writes
configuration files at 0600. Defaults: `$CORTEX_DATA_DIR` or `./cortex-data`,
a workspace under that directory, a Mock route and the default Policy Packs.
An API that is offline is a doctor warning; an API that responds but reports a
failure is an error. Set `CORTEX_CONFIG` when reusing a non-default location.
`--force` replaces the generated routes and config, so review or back up any
local edits first. `--enable-dreaming` creates an empty job list; nothing runs
until you configure and invoke a job.

Container: `docker compose run --build --rm chat` runs the same turn. To run
the local Core API (no IM listeners), use `docker compose up --build -d --wait cortex`.
The API binds to container loopback by default, with no published port.
This entrypoint does not run the managed router, workers or incident bridge.
The API and demo use separate stores, since each has its own Outbox consumer.

## 2. Use DSH instead of Mock

Install the terminal plugin with `dsh plugin --profile tui add dsh-plugin-azimuthd`; see the [plugin guide](dsh-plugin.md) for a release tarball alternative.

Install DSH in your own terminal. The default headless DSH backend requires
`DEEPSEEK_API_KEY`; web login alone is not sufficient. Set the variable in the
environment that runs Azimuthd. For a service, use a private `deepseek.env`
(mode 0600; set `deepseek_api_key_file` in `config.json` to specify its path).
Create a separate state directory and select the native DSH driver:

```sh
azimuthctl init --data-dir ./dsh-demo --dsh-executable "$(command -v dsh)"
azimuthctl doctor --config ./dsh-demo/config.json
azimuthctl chat --config ./dsh-demo/config.json --harness dsh --once "Say hello"
```

The last command actually calls DSH using its configured provider; it is not
an offline mock and may incur model usage. The local owner terminal is trusted.
Use a workspace you intend DSH to access. See also [the DSH plugin](dsh-plugin.md).

Managed IM deployments can use DSH, OpenAI Codex, AGY or Claude Code. See
[custom endpoints](custom-providers.md) and [voice setup](voice.md).

**WSL2:** Keep state (SQLite and Unix sockets) on the Linux filesystem (e.g.
`~/azimuthd-data`), not under `/mnt/*`. For a Windows-hosted OneBot bridge,
Windows 11 22H2+ supports `networkingMode=mirrored` under `[wsl2]` in
`%USERPROFILE%/.wslconfig` to reach it via `127.0.0.1`; with NAT use the Windows
host IP. See [Microsoft's networking guide](https://learn.microsoft.com/windows/wsl/networking).

## 3. Add a real IM adapter

`azimuthctl init --platform slack` or `--platform qq` generates only a route
skeleton. It does not register a bot, generate credentials, or activate workers.
Keep a Mock route too if you want a development configuration with a local
entrypoint; do not run the local chat and the IM Outbox against the same store.

- **Slack:** install `azimuthd[slack]`, set up an app using the
  [Socket Mode manifest and standalone setup](../deploy/standalone/README.md),
  and bind an explicitly selected channel/workspace. Use the examples in
  [deploy/cortex](../deploy/cortex) for the managed service/listener layout.
- **OneBot v11:** install `azimuthd[qq]` and configure the bridge, listener and
  per-group routes as described in the [QQ adapter guide](qq-adapter.md).

Use the adapter's own credential-file settings. The Compose configuration can
pass selected host environment variables to the container, but environment
variables alone neither configure an adapter nor start its processes.
