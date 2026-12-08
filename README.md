# Azimuthd

[![CI](https://github.com/iceglint/azimuthd/actions/workflows/ci.yml/badge.svg)](https://github.com/iceglint/azimuthd/actions/workflows/ci.yml) · [![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)](pyproject.toml) · [![Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-green)](LICENSE)

[简体中文](README.zh.md) · [Quickstart](docs/quickstart.md) · [Architecture](docs/architecture.md) · [Documentation](docs/README.md) · [Agent guide](llms.txt)

[What’s new in v0.3.1](https://github.com/iceglint/azimuthd/releases/tag/v0.3.1)

Send work from QQ groups or Slack to the Codex, Claude Code, or DeepSeek Harness
already on your computer. Work goes into a durable queue, and replies return to
the original conversation with delivery receipts.

- Working in one terminal? Run your harness CLI directly.
- Connecting one chat to one agent? Use a lightweight bridge.
- Need an always-on service, multiple entry points, group isolation, or a queue that survives restarts? Use Azimuthd.

| Entry point | You need | Start here |
| --- | --- | --- |
| Offline Mock | Python 3.11+; no account or API key | `azimuthctl init --data-dir ./demo` |
| QQ groups | `azimuthd[qq]`, your own OneBot v11 bridge, and a configured harness | [Set up managed QQ](docs/qq-adapter.md#built-in-setup) |
| Slack | `azimuthd[slack]`, a Slack Socket Mode app, and a configured harness | [Set up Slack](deploy/standalone/README.md) |
| DSH plugin | DSH and Node 24.9+; the plugin does not run the service | `dsh plugin --profile tui add dsh-plugin-azimuthd` |

**Available now:** private QQ groups get a coordinator that can dispatch background
work; public `az_like` groups isolate sessions by request. QQ and Slack support
`!help`, `!calibrate`, and built-in Markdown and equation rendering.
[Official example plugins](examples/plugins/) are opt-in. Automatic updates are off by default.

**Boundaries:** a private QQ workbench is a private group, not a friend DM.
Once committed to SQLite, queued work and per-part receipts survive process
restarts. This does not recover QQ messages that arrived while OneBot was
disconnected or resume a crashed shell command from its last instruction.

For developers: [architecture and source map](docs/architecture.md) ·
[input custody and service boundaries](docs/cortex/architecture-contract.md) · [agent guide](llms.txt)

## 30-second quickstart

On Linux with Python 3.11+, from a writable directory:

```sh
python -m pip install azimuthd
azimuthctl init --data-dir ./demo
azimuthctl chat --config ./demo/config.json --once ping
# Mock (policy packs active): ping
```

No IM account, API key, or running daemon is needed. Use `--json` to see the
turn ID, delivery ID and receipt, or omit `--once` to read lines from stdin.
Container alternative: `docker compose run --build --rm chat`.
Alternative installs: download the wheel from [GitHub Releases](https://github.com/iceglint/azimuthd/releases), or clone the repository and run `python -m pip install .` from the checkout.


## Ask your coding agent to install and verify

```text
Read https://raw.githubusercontent.com/iceglint/azimuthd/main/llms.txt.
Install Azimuthd from PyPI in a fresh virtualenv.
Use a new ./demo directory and run the offline init, doctor, and chat smoke
test from llms.txt. Show the reply and confirmed receipt, or report the command
that failed. Do not change existing configs, install the DSH profile plugin,
or connect any real Slack/QQ account unless I choose that target explicitly.
```

## From a DSH terminal

Install into the DSH profile you actually use (Node >=24.9 and DSH
>=0.2.2-rc.5, <0.3.0):

```sh
dsh plugin --profile tui add dsh-plugin-azimuthd
```

Then ask DSH to preview Azimuthd setup. Explicit apply creates the portable config;
see the [DSH plugin guide](docs/dsh-plugin.md) for the release tarball alternative and
credential boundaries.

| Capability | Standalone Azimuthd | Thin DSH plugin |
| --- | --- | --- |
| Durable Inbox, routing, harness runs and delivery receipts | Owns execution and state | Inspects the API |
| Local mock; optional Slack and OneBot v11 | Hosts adapters | Previews configuration |
| Policy Packs, Dreaming, events and plugin catalog | Owns config and state | Exposes supported CLI/API controls |
| Optional DSH turn critic | Not required | In-process, off by default |

[Policy Packs](docs/policy-packs.md) · [Dreaming](docs/dreaming.md) ·
[Events](docs/events.md) · [Plugin SDK](docs/plugins.md) ·
[OneBot v11](docs/qq-adapter.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

Apache-2.0. See [LICENSE](LICENSE).

Managed IM supports DSH, OpenAI Codex, AGY and Claude Code. See [custom endpoints](docs/custom-providers.md) and [voice transcription](docs/voice.md).

### Package updates

Automatic installation is off by default. `azimuthctl doctor` can report a
new stable release from a 24-hour read-only cache. Opt in with
`"auto_update": true` in `config.json`, or run
`azimuthctl update --enable`. Preview with `azimuthctl update --dry-run`;
from Slack or QQ, use `!update status` and (owner only) `!update every 6h`.
Git/editable installs, containers, system-managed Python and read-only
environments are not modified. Set `AZIMUTHD_NO_AUTO_UPDATE=1` to stop installs
or `AZIMUTHD_NO_UPDATE_CHECK=1` to stop registry checks. See the
[quickstart](docs/quickstart.md#package-updates) and
[DSH plugin settings](docs/dsh-plugin.md#plugin-updates).
