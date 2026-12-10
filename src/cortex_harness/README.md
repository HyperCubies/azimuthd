# Cortex Harness adapters

`create_harness(session)` returns one turn-control owner per session. Call
`await harness.run(session, box, emit)`, `steer(turn_id, items)`,
`interrupt(turn_id)`, then `close()` when retiring the worker. The runtime must
keep the interrupt decision authoritative if native completion races it.

### Register an external harness

Install a trusted Python distribution that declares a `cortex.harnesses`
entry point. The name is the
harness ID used in a model role, e.g. `example_agent/default`.

```toml
[project.entry-points."cortex.harnesses"]
example_agent = "example_agent.adapter:ADAPTER"
```

The object implements `cortex.harness_registry.HarnessAdapter`; for example,
`ADAPTER = HarnessRegistration(ExampleOwner)`. The factory accepts
`transcriber=None` and constructs one `HarnessRun` owner. A run receives
the selected session (including sandbox settings and any native resume
ID), input box, and async event sink. The owner reports actual native
identity and consumption and returns a `TurnResult`. On interruption it
returns the confirmed consumed IDs, or unknown when it cannot reconcile
consumption. Report failures as `CortexError` with
an accurate `retryable` / `uncertain` distinction. Mark an operation
uncertain when a submitted request may have taken effect and no terminal
evidence is available.

Provide `fork(session, point, *, request_key, lease_values)` if the native
backend supports a history fork. It must return a distinct native ID and
must not carry over parent lease credentials. Without a fork hook, this
operation returns `fork_native_backend_unavailable`. Provide
`prepare_local(session)` to opt into terminal `azimuthctl chat`.

Claude Code is an opt-in Linux harness (`claude`). See the
[setup and permission modes](../../docs/claude-code-harness.md).

Native input-consumption evidence is separate from submission:

- Claude Code starts one headless stream per Core turn, retaining native history
  with `--resume`. Provider output or a successful result acknowledges the
  submitted input; initialization alone does not.

- Codex v2 `clientUserMessageId` maps to native user-message `clientId` items,
  including terminal items; start/steer RPC success is not consumption.
- AGY uses its shared ACP/stream-json core, native user-input echoes, and
  fully settled ACP prompt processing. Stream-json steers still in the local
  hook queue can be returned after native process stop. An injected message
  without echo remains unknown.
- DSH uses the installed official `@deepseek-ai/dsh-hooks-codex` plugin for
  PostToolUse/Stop injection. A small `llm/stream` observer confirms IDs in the
  actual request; a `tools/pre-execute` observer records side-effect risk
  before delegation. Hook success alone is not consumption.

Images use native Codex localImage parts; text-only paths receive a local
image path and viewing prompt. Audio is prepared before model submission:
AGY messages use `AgyVoiceTranscriber`, other paths use their selected native
recognizer. Input identity survives preparation. Cancelling preparation
cancels its owned ASR subprocess without submitting a prompt.

## Interactive routing and shared availability

AGY-first turns use one same-account, same-model retry loop owned by
`FallbackHarness`. The default is up to three retries with roughly 2/5/10s
backoff, short provider hints bounded by the single-delay and remaining
turn budgets (60s default single-wait cap), and interruptible waits. `transient_retry` configures
`max_retries`, `initial_delay_seconds`, `max_delay_seconds` and `enabled`;
older `model_capacity_recovery` overrides are supported for AGY. The
interactive loop owns MCP preload retries as well. A standalone ACP
client can still retry its own pre-prompt preload failure once.

Only confirmed **hard quota** or **authentication** errors can change
AGY-first routes or start shared cooldown. Plain 429/502/503, an RPC
disconnect, missing adapter and startup timeouts do not establish an
outage. Model/parameter errors do not retry. After any output/tool
activity, continuation uses the known native conversation or scoped
history plus references to the original inputs; it never replays the
request. An unconfirmed submitted outcome cannot be retried or switched.

The default AGY order is primary model on the primary account, the
same model on each signed-in secondary account, the alternate family
on primary then each secondary, then DSH and Codex. Same-model account
changes are silent. Set an alternate in the deployment configuration if needed;
`agy_family_fallback_model` can override it or disable it with an empty
value. Carbon and explicit `fallback_harnesses=[]` never auto-switch.
Secondary `HOME` and native conversation keys (`agy@acct:<id>`) are
separate; the current account binding is not a preferred account setting.
Return to primary resumes its own conversation with access to evidence
from the secondary account (scoped projection for isolated callers).

Shared state v1 uses `agy:<family>[@acct:<id>]` for quota and
`agy:auth[@acct:<id>]` for auth. The primary has no suffix. Gemini API
credentials use the independent `@acct:gemini-api` scope. An entry
includes kind, source, account, family, and a short credential-free
projection of recognized error evidence. Quota resets use the provider's
stated horizon, otherwise 900s; auth uses 900s. Legacy bare AGY entries and
ambiguous historical transient entries do not block any account. An
interactive route can lease expired entries, and clears its own lease on
the first upstream activity without touching concurrent newer failures.
If all routes are currently cooled, no still-exhausted route is forced.

Structured helpers and voice consult the same state **read-only**. They
do not claim probes, clear entries, or record failures. They use local
attempt budgets and independently selected native sessions. Run
`bin/cortex-agy-provider-smoke` for the opt-in real AGY CLI verification
using a temporary HOME and cooldown path. For state-only diagnosis use
`bin/cortex-provider-check --source <checkout> --state <path> --json`.

## Source-generation closure

All Cortex/legacy Python imports are served by the worker's generation image.
DSH helper bytes are obtained through `importlib.resources`, so the memory
resource loader pins them even for imports after checkout switch. Only a tiny
standalone stdlib `hook.py` and `observer.mjs` are materialized in the native
DSH task's temporary directory. They do not import mutable checkout modules.
That directory stays alive throughout the native process and is deleted by
`close()`; it is not a copied framework release. Hook settings and patch files
are generated task configuration. Native CLI installations, credentials,
user workspace contents, and selected native session stores remain their
existing external resources; the code-generation image does not snapshot
those business/operational resources.
