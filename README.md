# Azimuthd

[![CI](https://github.com/iceglint/azimuthd/actions/workflows/ci.yml/badge.svg)](https://github.com/iceglint/azimuthd/actions/workflows/ci.yml) · [![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)](pyproject.toml) · [![Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-green)](LICENSE)

[简体中文](README.zh.md) · [Quickstart](docs/quickstart.md) · [Architecture](docs/architecture.md) · [Documentation](docs/README.md) · [Agent guide](llms.txt)

[What’s new in v0.2.0](docs/release-notes-v0.2.0.md)

[Official plugin examples](examples/plugins/) · [Writing plugins](docs/writing-plugins.md)

Azimuthd is a self-hosted control plane for coding agents across **Slack**,
**QQ (OneBot v11 / NapCat)**, and a **local CLI**. It routes work to
**DeepSeek Harness (DSH)**, **OpenAI Codex**, **AGY**, or **Claude Code**, with a durable SQLite
Inbox/Outbox and delivery receipts. Policy Packs shape execution; Dreaming
handles scheduled jobs. The thin DSH plugin inspects and configures the
standalone daemon without owning execution or state.

```mermaid
flowchart LR
    IM["Local CLI / Slack / OneBot"] --> I["Durable Inbox"]
    I --> C["Azimuthd routing and prompt assembly"]
    C --> H["Mock / DSH / Codex / AGY / Claude Code"]
    H --> O["SQLite Outbox and receipts"]
    O --> IM
    D["DSH terminal plugin"] -->|"azimuthctl and Task API"| C
```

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


## Azimuthd or a simple IM bridge?

| If you need… | Choose… |
| --- | --- |
| One chat connected to one terminal, with little setup and no durable state | A lightweight bridge |
| Multiple IM surfaces or harnesses, queued work across restarts, and delivery receipts | Azimuthd |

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
