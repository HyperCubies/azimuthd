# Plugin registry and SDK

[简体中文](plugins.zh.md)

A host-owned directory contains one `plugin.json` per plugin, for example
`plugins/notes/plugin.json`:

```json
{
  "name": "notes",
  "command": "notes",
  "access": "public",
  "operations": {
    "lookup": {"subcommand": "find", "access": "public"},
    "edit": {"subcommand": "edit", "access": "private"}
  }
}
```

`public` means eligible in public contexts subject to host authorization.
`private` restricts eligibility to private controllers. `scoped` requires a
grant for the named controller. A host policy file can grant named access or
deny a plugin/operation; a deny wins over a grant. Host tools must call
`cortex.plugins.registry.Registry.authorize()` against trusted caller identity
and command arguments before invocation. A prompt catalog is not authorization.

```sh
azimuthctl plugins list --plugins-dir plugins --controller-id local --access-tier private --json
azimuthctl plugins sync --plugins-dir plugins --controller-id local --access-tier private --workspace workspace
azimuthctl plugins verify --plugins-dir plugins --controller-id local --access-tier private --workspace workspace
```

The projection creates `.cortex/plugins/INDEX.md` and tool cards for eligible
operations. Reserve that directory for generated output. For shared workspaces,
pass all relevant identities to compute the common catalog. See
[manifest and ACL examples](cortex/unified-subsystems.md#plugin-registry).
