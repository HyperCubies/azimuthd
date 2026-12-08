# Standalone Slack configuration

[简体中文](README.zh.md)

Install Azimuthd and its Slack dependencies. Use the example JSON files as templates;
replace workspace paths, executable locations and credential-file paths before use.
Install cortex-config.example.json as /srv/cortex/config.json,
slack-config.example.json as /srv/cortex/slack-adapter/config.json, and
profile-preferences.v1.json as /srv/cortex/profile-preferences.json. Create the
workspace and Codex home directories named in the Slack config. Copy the workspace
template to that workspace. Set CORTEX_CONFIG when selecting another config file.
The examples enable the selected channel, not all joined channels. Make runtime configuration
and credential files readable only by the service account.

Create a Slack app from slack-app-manifest.yaml, enable Socket Mode, install the
app and invite it to the intended channels. Configure the app and bot tokens in
the service user's ~/.config/cortex/slack.env. The setup helper is a repository script, not a wheel entry point. Download
[cortex-setup-slack](https://raw.githubusercontent.com/iceglint/azimuthd/v0.3.1/deploy/standalone/cortex-setup-slack)
and run `python ./cortex-setup-slack --help` in the virtualenv where
`azimuthd[slack]` is installed; set `CORTEX_CONFIG` to the prepared Core config
when running the helper. Only explicitly selected collaborators should administer
shared server credentials. Start the configured listeners and workers separately.

The workspace-template directory provides a status command and headless login
instructions. Test the selected channel with !help before
using an authenticated backend.

## Paths and optional integrations

- Core config: pass a path explicitly, or set `CORTEX_CONFIG`. For state, set
  `CORTEX_DATA_DIR`; otherwise an existing `/srv/cortex` is used, then the
  XDG state directory. A user-level config lives in the XDG config directory.
- Harness binaries are resolved from explicit configuration, the corresponding
  `CORTEX_CODEX_EXECUTABLE`, `CORTEX_AGY_EXECUTABLE` or `CORTEX_DSH_EXECUTABLE`,
  and then PATH. See [custom providers](../../docs/custom-providers.md) for OpenAI-compatible endpoints.
- Set `CORTEX_INFRASTRUCTURE_CONTEXT` to a Markdown file for private infrastructure
  guidance. For private session prompts, configure `infrastructure_guide` to
  point to the deployment's tools index. An optional
  external tool collection may be selected with `CORTEX_SHARED_TOOLS_DIR`.
- Optional routing targets are not prepopulated: use `CORTEX_FEED_CHANNEL`
  for preference notifications, `CORTEX_INCIDENT_REPAIR_CHANNELS` for
  incident priority and `CORTEX_NON_COORDINATOR_CHANNELS` for parent resolution
  (the last two accept comma-separated channel IDs).
- Local formula rendering accepts `CORTEX_RENDER_SERVICE_ROOT` (Markdown/KaTeX
  modules), `CORTEX_PLAYWRIGHT_RUNTIME` (node, Chromium and Playwright) and
  `CORTEX_RENDER_TIMEOUT` in seconds. The default timeout is 30 seconds.

## Platform routes

Slack and QQ retain their existing channels/groups schema. Local platforms
use the same declarative file, for example:

```json
{"platforms":{"cli":{"routes":{"local":{"workspace":"/srv/cortex/workspace"}}}},
 "defaults":{"policy_packs":"all"}}
```

Adapters can register a `PlatformAdapter` object directly or expose it through
the Python entry point group `cortex.platforms`. Core services activate hooks
only when needed. `RouteTable.session_policy(platform, channel)` checks the
route, the platform's defaults, then global defaults. An explicit empty list
is not treated as a missing setting.

### Optional Dreaming schedule

The `dreaming.cron.example` and `dreaming-preview.{service,timer}.example`
files show how to schedule a local **dry run**. Edit paths before installing
anything. Nothing in onboarding copies or enables these files. Real runs
also require a configured job and an authorized runner/Task API lease; do not
write a task token into a cron table or unit.

## Rich rendering

Markdown, KaTeX, Mermaid and Emoji images are optional. The wheel contains
the renderer code, not the Node dependencies, Chromium or the Emoji font.

```sh
pip install 'azimuthd[rendering]'
azimuthctl init --data-dir ./demo
export CORTEX_DATA_DIR="$PWD/demo"
azimuthctl render setup
azimuthctl render status --json
azimuthctl serve
# In another terminal with the same data directory:
md-render render report.md --layout landscape -o ./images
```

Setup needs Node.js 22.12+, npm and a supported Chromium host. Install the
OS packages required by [Playwright](https://playwright.dev/docs/browsers)
and a CJK font (e.g. Noto Sans CJK on a minimal Linux system) for Chinese
text. The renderer uses browser font discovery on Linux/macOS; override local
font family names with `RENDER_SERVICE_SANS_FONT`, `RENDER_SERVICE_CJK_FONT`
or `RENDER_SERVICE_MONO_FONT`. Setup downloads the [pinned Noto Emoji
COLRv1 font](https://github.com/googlefonts/noto-emoji/tree/v2.051/fonts) and
verifies the bytes. The font is under the SIL Open Font License 1.1;
the [license](../../src/cortex/rendering/service_assets/Noto-Emoji-OFL.txt)
ships alongside the renderer. The service uses local or embedded fonts and
scripts; Mermaid rendering does not fetch scripts from the network.

Reuse an existing browser and compatible font with
`azimuthctl render setup --chromium PATH --emoji-font PATH`
(or `RENDER_SERVICE_CHROMIUM` and `RENDER_SERVICE_EMOJI_FONT`).
For offline setup, supply these files and prepopulate the npm cache for the
shipped lockfile; use `npm_config_offline=true`. If only the Emoji download
fails, setup reports system-font fallback. The runtime lives in
`<data_dir>/render-runtime` by default; use `CORTEX_RENDER_RUNTIME_DIR` or
`--runtime-dir` (use the same location for serve/status).

`azimuthctl serve` uses a ready local runtime on a free loopback port and
stops it at shutdown. Set `renderer_port` to select a fixed port, e.g. for
another process. An explicit `renderer_url` wins; `renderer_enabled: false`
disables local autostart. If setup is absent, Core still accepts text.
`azimuthctl render serve --port 18186` runs the renderer separately; set
`renderer_url` in separately launched Slack/QQ adapter configurations when
using that deployment mode. Slack's local formula fallback discovers this
same source and runtime unless explicitly overridden.

The default Compose image stays lightweight; it does not provision Chromium.
Use a private external renderer with `renderer_url`, or prepare a custom
image with Node/Chromium dependencies and run setup under the container's
service user. Do not expose the unauthenticated render port to the Internet.
