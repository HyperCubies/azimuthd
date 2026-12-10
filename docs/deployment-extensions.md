# Explicit deployment extensions

The public installation has no deployment extensions. Operators can bind an
installed Python module to an individual hook in trusted configuration:

```json
{
  "extensions": {
    "qq.context": {"module": "example_qq.context", "version": "0.4.1"}
  }
}
```

The module declares `CORE_VERSION = "0.4.1"` and implements the selected hook.
It can declare `CORE_VERSIONS = ("0.4", "0.6")` during a rolling upgrade.
Before 1.0, binding and module versions must share Core's major/minor series.
From 1.0, they must share its major version. Explicit hooks load their configured
module directly. These are trusted host modules.

For overlapping Core generations, keep the old default binding and provide
the new binding version under `extension_versions_by_core`.

```json
{
  "extensions": {
    "qq.context": {"module": "example_qq.context", "version": "0.4.1"}
  },
  "extension_versions_by_core": {
    "0.6": {"qq.context": "0.6.0"}
  }
}
```

Core 0.6 selects the `0.6` overrides in each process and validates the resulting
bindings normally. Existing Core 0.4 processes keep using the default versions,
including after rollback. Overrides refer to existing binding names. Use the
major number as the selector for Core 1.0 and later.

| Hook | Configuration | Interface |
| --- | --- | --- |
| `core.incidents` | Core deployment | `create_bridge(store, config)` |
| `qq.binding` | Core deployment | `normalize_binding(binding)` |
| `qq.context` | Core deployment | `sections(session, **kwargs)` returns per-turn context sections |
| `qq.source` | Core deployment | `source_work(domain)` returns an optional source workflow with start, stop, drain and task-bound operate |
| `qq.capabilities` | Core deployment | `register(runtime)` returns a route mounting callback, operation-to-path map and explicit additional paths |
| `qq.runtime` | Core deployment | `start_tasks(host, runtime)` |
| `task.published-service` | Core deployment | `request_service` and `finish_mcp_response` |
| `slack.incidents` | Slack adapter configuration | `bind`, `bind_verified`, `current_context`, `audio_enabled`, `report`, `in_execution_scope` |

A declared extension that is absent, incompatible, or missing its hook raises
a component-specific error when used. Do not copy the Core into the extension
installation. Install the extension alongside the matching Core build.

An operator can separately bind a route to an audience context section with
`audience_context: {"path": "/path/to/domain", "scope": "group", "key": "guide"}`.
The bound value is read by the host as text from the transaction's hot state.
Text edits generate versioned input; identical content in a continuing episode
uses the continuation marker. The text does not select a model, executable or
filesystem layout. A new layout is not effective for an already running
execution domain until that domain loads it.
