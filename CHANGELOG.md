# Changelog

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
