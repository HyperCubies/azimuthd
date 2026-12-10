# Parallel development, central integration and deployment

`bin/azimuthd-surface-verify --output /path/to/evidence` runs the public and
affected IM/Surface regression tests, builds wheel/sdist, audits both and runs
the non-IM Surface end-to-end test against the installed wheel. `--stage`
selects `manifest`, `tests` or `package` for incremental verification. Supply
`--shared-tools` only when checking deployment-specific external integrations.

Development locations are trusted peers. Git is the source/version record; the
production runtime directory is not a development source of truth. Each change
uses a topic branch or separate worktree, preserving other threads' pending work.
Local deployment/integration and a formal GitHub Release are different outcomes:
a local rollout does not require creating an unrelated Release first.

## Developer handoff

Implement and test the intended behavior, commit it, then submit its Git reference
with existing task/test pointers through `python -m cortex.integration submit`. No receipt
template, evidence-only commit, copied logs, Station binding, or second proof
package is required. Missing pointers are not a mechanical veto: the integration
owner locates the relevant original records and performs necessary verification.

```sh
python -m cortex.integration submit --target DEPLOYMENT_TARGET --repo /path/to/repository --ref HEAD \
  --task-source 'original task URL or document' --evidence 'existing test record'
```

The integration destination and escalation channel are configured by the deployment.
The target registry is an address book, not an authorization list: unregistered
targets go to the entry for routing, or use an explicit destination.

## Integration owner

Read original requirements and current applicable authority. Reuse evidence that
still applies to the submitted source, base, dependencies, environment and actual
acceptance criteria. Locate recoverable records, repair ordinary conflicts and
other independently decidable defects, and fill real verification gaps in place.
Do not routinely return submissions merely because evidence is absent/stale or
the defect originally belonged to a developer. Ask another thread or the owner
only for a concrete essential information gap, conflicting intent or new decision.

Integrate with the actual current runtime and other ready changes in the target
worktree, preserve unrelated live fixes, and verify the combined affected behavior.
Before the authorized rollout, pass the runtime base used for that verification
to `cortex.cli deploy --expected-base <commit>`. A changed base is integration work:
merge the increment and check affected behavior, rather than asking all developers
to prepare new complete deployment branches. Only switching operations need
serialization. Independent deployment targets do not share one global queue.

Keep blocked changes and their unresolved questions discoverable; continue ready,
separable work. Follow deployment through actual loaded-version and end-user
behavior checks. Display a result in the source thread without needlessly steering
a developer who has moved on. Delivery/consumption status is not runtime acceptance.

The deployment CLI can return while a peripheral unit is finishing its in-flight work. Queue post-checks preserve only the drains reported by that deployment;
unrelated unhealthy units still fail verification. Receipts list pending drains
explicitly instead of claiming that every unit has finished activating. Final
runtime acceptance checks all affected units without drain exemptions.

## GitHub PR and Release compatibility

A release is prepared from an approved mainline revision. Publishing a release
does not grant authority to deploy that revision or restart a service.

Local configuration, credentials, databases, environments and generated artifacts
do not belong in Git. Reuse the shared Python environment and single Git object
database; do not create code snapshots or copy complete source/test histories for
handoff. First-import evidence branches remain Git history, not deployment branches.

## Tool-only runtime updates

After checking the actual dependency impact, a change that only needs the formal
command files can use the deployment's checkout-only utility, if installed. It holds the same `deploy.lock`, then reuses
`Checkout.switch` and its locked base check, clean-tree check and recovery journal.
It does not restart services, reload routes, migrate selectors or retire workers.
Run the resulting formal command and verify the affected behavior after switching.
This is a caller-selected operation, not an authorization rule or an extension of
the meaning of `cortex.cli deploy --no-restart`, which also reloads routes and
checks idle workers. Use the normal deployment flow when service activation is needed.

## Export a public milestone

From a reviewed clean source checkout, run:

```sh
python scripts/release_audit.py
python scripts/export_public_snapshot.py --output ../public-first \
  --init-orphan-git --author-name 'Release maintainer' --author-email 'maintainer@your-domain.org'
python scripts/export_public_snapshot.py --output ../public-next \
  --parent-repo ../already-published-cortex --commit-message 'Release next version' \
  --author-name 'Release maintainer' --author-email 'maintainer@your-domain.org'
```

The first export creates a root commit. The second creates one commit on the
explicitly supplied **already published** `main`, without copying the
development repository's object store, refs, or remotes. Use
`CORTEX_RELEASE_AUTHOR_NAME` and `CORTEX_RELEASE_AUTHOR_EMAIL` to supply the
identity through the environment. Omit the Git mode to export files only.
An existing incremental snapshot can be checked with `--verify --parent-repo`
against a copy whose `main` is still at the expected parent commit.

## Host-provided diagnostics

Optional native context reconstruction uses a deployment-supplied JSONL history
projector (`context_rebuild.history_projector` or `CORTEX_HISTORY_PROJECTOR`).
Native evidence reconciliation uses the environment/deployment setting.
Without a projector, these operations report the missing dependency rather
than launching an unshipped executable. Continuation prompts refer to source
session, turn or entry identifiers instead of site-specific commands.
Scheduled document reporting accepts `document_entry` in its supplied deployment
configuration for recognizing the deployment's rollback command in summaries.

Execution unit names default to `cortex-session-`. Set
`CORTEX_SESSION_UNIT_PREFIX` to override the writer and
`CORTEX_LEGACY_SESSION_UNIT_PREFIXES` (comma-separated) to recognize existing
units during a migration.
