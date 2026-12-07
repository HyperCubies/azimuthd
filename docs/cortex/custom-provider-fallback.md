# Isolated fallback for custom providers

An interactive route may opt into pool-only fallback in the deployment's
`custom-providers.json`. Under that provider's existing entry, add:

```json
{
  "isolate_fallback": true,
  "fallback_routes": {
    "codex": [
      {"backend": "codex", "model": "gpt-6.2-sol"},
      {"backend": "codex", "model": "gpt-6.1-sol"},
      {"backend": "codex", "model": "gpt-6-sol"},
      {"backend": "dsh", "model": "deepseek-v4-pro"},
      {"backend": "dsh", "model": "glm-5.3"}
    ],
    "dsh": [
      {"backend": "dsh", "model": "deepseek-v4-pro"},
      {"backend": "dsh", "model": "glm-5.3"},
      {"backend": "dsh", "model": "deepseek-v4.1-flash"}
    ]
  }
}
```

This is an example fragment; retain the existing endpoints, wire APIs, model
metadata and credential references. Model names in the chain are upstream IDs.
The selected model remains primary. If it appears in the list for its backend,
only entries after it are fallback candidates. An unlisted model uses the
entire chain for its backend. Both protocols must be declared before any
cross-protocol route is used. An absent chain is primary-only for that backend.
An explicit session `fallback_harnesses: []` continues to show the primary's
error without switching models. Backends not opting into provider isolation keep
their existing policies.

Same-provider Codex model changes keep the native thread and effort. DSH
targets take the chosen model's capacity and a route-specific native identity;
on a protocol change Cortex uses the existing continuation context. Receipt,
cancellation and side-effect checks continue to govern whether it is safe to
resume a failed turn.

HTTP 403 without specific invalid-key evidence cools only the affected model on
that protocol. HTTP 401 or explicit credential failure uses a single credential
cooldown shared by both protocols. Old backend/provider and model-family keys
do not gate the new scopes. No production state reset is required.

Inspect the state without model calls, shared state writes, or probe leases:

```sh
bin/cortex-provider-check --order codex dsh \
  --codex-provider example-hub --codex-model example-hub/gpt-6.2-sol \
  --dsh-provider example-hub --dsh-model example-hub/deepseek-v4-pro --json
```

The CLI checks availability for each supplied route; its order is not the
interactive fallback chain. See `tests/cortex/test_isolated_provider_fallback.py`
for the model order, exhaustion and native protocol regression.
