# Standalone Slack configuration
\n[简体中文](README.zh.md)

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
the service user's ~/.config/cortex/slack.env. Run cortex-setup-slack --help
for binding options. Only explicitly selected collaborators should administer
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
