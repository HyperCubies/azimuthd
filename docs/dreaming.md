# Declarative Dreaming

[简体中文](dreaming.zh.md)

Dreaming processes incremental evidence in jobs, using five steps:

1. **Probe:** collect the delta after the prior cursor.
2. **Gate:** stop before a model call for no delta, an active target, cooldown,
   or exhausted daily quota.
3. **Dispatch:** invoke an isolated worker via Task API or a configured callback.
4. **Report and commit:** save JSON/Markdown, advance the cursor only after
   success, and keep the prior cursor for rollback.
5. **Digest:** emit a short summary and structured lifecycle event.

Templates: `project` reads a Git checkout, `preference` reads pending rows from
SQLite, and `group_memory` reads a group-specific append-only source. Start
with `azimuthctl init --enable-dreaming`, then edit the generated `dreaming.json`:

```json
{
  "jobs": [
    {"id": "docs", "template": "project", "path": "workspace", "cooldown_seconds": 3600}
  ]
}
```

Paths are relative to the config file. The example expects a Git checkout at
`workspace`. Inspect with `azimuthctl dream list --config dreaming.json` and
`azimuthctl dream plan docs --config dreaming.json`; `run docs --dry-run` is also
read-only. See [the subsystem reference](cortex/unified-subsystems.md#dreaming)
for runner setup, status, settlement and rollback. A planned job is not scheduled
by initialization. Rolling back a cursor cannot undo external side effects.
