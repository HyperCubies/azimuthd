# Changelog

## v0.6.0

- Reduced the Core to shared runtime and extension contracts. Preferences, calibration, and the compact Dreaming engine now load as official plugins, while host-specific operations live in the site extension.
- Added a shared IM package and moved QQ and Slack lifecycle behavior behind the Surface SPI. Route reloads compile a read-only view, and unsupported cross-Surface send options retain their HTTP 422 validation.
- Added the `HarnessAdapter` SPI for Codex, Claude Code, DSH, AGY, and Mock, with one public conformance matrix and a real `bubblewrap` sandbox gate.
- Recovered archived Codex context before continuation when native session history is unavailable, preventing a blank new conversation from consuming the pending input.

## v0.4.2

- Added the platform adapter SPI for managed media, bound actions, policy hot reload, typed notices, scheduled jobs, dynamic web authorization, and native DSH capabilities.
- Added `azimuthctl pref` for local preference transactions with source provenance.
- Added durable timer follow-up in a new conversation and the official `azimuth-revisit` example plugin.

## v0.4.1

- Hardened authorization for integration, delivery status and retries, wakeups, and event subscriptions.
- Preserved Outbox write custody across retries and readback failures. Restricted attachments retain their workspace boundary through delivery.
- Fixed router drain timing and kept already-started SSE responses valid during upstream recovery.
- Improved `azimuthctl doctor` setup guidance and documented `azimuthctl up` as a foreground development command.
- Added a bilingual architecture overview, a comparison guide, and a runnable local demo of durable input and confirmed delivery.
