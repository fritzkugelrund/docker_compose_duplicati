# Restore a rotation copy

## Goal and feasibility

Extend the read-only rotation inspection tool to copy an inspected disk's
`current` contents back under the configured Duplicati repository bind.
The operator can then import stored backup configurations and rebuild local
databases, as described in the README. A verified read-only Btrfs mount,
`rsync` and Linux no-replace renames make a non-destructive copy feasible.

The [design](../design/rotation-restore.md) records the selected merge policy
and its limitations. The user expressly chose to allow Duplicati to remain
running and to skip and report existing top-level entries.

## Work and validation

1. Reuse inspection mapping and mount checks and the guard's configured
   repository bind and filesystem identity. Verify the source is `current`,
   reject nested mounts, subvolumes and unsafe file types, and refuse an
   unresolved rotation transaction. Allow an explicitly confirmed override
   for missing or unrecognized journal state without initializing it.
2. Display the configured bind, actual destination and planned skips; require
   interactive approval. Preserve existing entries, never delete destination
   data, copy into private staging, publish without replacement, and leave
   failed staging visible for investigation rather than reporting success.
3. Keep Duplicati running if requested, but require the operator to prevent
   all writers and jobs from accessing the selected destination until copy
   completion. Do not start, stop or reconfigure services.
4. Cover approval, conflict handling, source/destination validation, failed
   and interrupted copies, and no-replace publication with focused tests.
   Never perform a real host or disk restore without separate approval.
5. Document the observed UI import, conditional database repair, credentials,
   automatic scheduling risk, and an independent restore test with links to
   official Duplicati documentation.
