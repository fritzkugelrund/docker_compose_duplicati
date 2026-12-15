# External disk rotation design

Status: manual runner prototype implemented; scheduled rotation service not
implemented. See the [plan](../plans/external-disk-rotation.md) for validation.

The [unified controller](unified-controller.md) now implements shared
lifecycle ownership for manual rotation and is active on `host-node1`.
Its worker delegates container transitions through private IPC. Standalone
rotation still requires inactive, disabled guards and a stopped controller.
Scheduling and exchange monitoring remain deferred.

## Selected behavior

- For the current PoC the repository bind source is an ordinary `poc`
  directory inside the `internal-backup` Btrfs subvolume. Snapshot that
  parent subvolume read-only and copy only the configured repository
  directory from the snapshot; do not migrate or copy unrelated siblings.
  Verify the parent identity and reject nested subvolumes or mounts within
  the repository, because Btrfs snapshots do not recursively snapshot them.
- Host-side Duplicati API access is planned over the deployed separate Docker
  bridge, alongside the existing macvlan. Its
  [network design](../../../../doc/design/host-node1-macvlan-access.md)
  records verified HTTPS using an explicitly supplied CA and curl address
  mapping. The rotation API client implements equivalent address mapping
  and refresh-token authentication; two authenticated status calls succeeded
  against the deployed server. Live pause/resume is untested. See the
  [authentication design](rotation-api-authentication.md).
- The rotation API client must authenticate with separately provisioned
  root-only refresh credentials, use verified HTTPS without proxies or redirects,
  reject unknown status shapes, and pause only when the server is running
  with no active or queued task. After pausing it must recheck the state.
  An uncertain pause result requires operator investigation rather than an
  automatic resume. This is not a complete writer lock.
- The rotation service must not format disks or initialize missing
  subvolumes. A separate, explicitly invoked preparation helper may format
  a specifically selected whole disk after displaying its identity and
  receiving typed confirmation. Each disk uses a separate host key; see
  the [recovery material design](recovery-material-backup.md).
- Configure enrolled LUKS, filesystem and subvolume identities, separately
  protected host unlock keys, and a schedule. Automatically unlock an
  eligible disk, mount its prepared filesystem and use a common external
  mount location. Skip missed schedules; inserting a disk does not trigger a
  catch-up run.
- Use separately provisioned root-only Duplicati refresh credentials.
  While the source is safely quiescent, stop Duplicati, create a read-only
  internal snapshot and restart it before the potentially long copy.
- Preserve the last successful external state as a read-only Btrfs snapshot,
  then rsync the stable internal snapshot into the external current
  subvolume. Use rsync transfer checks, not a full post-copy checksum pass;
  periodically test independent restores.
- On copy failure restore the previous external state, with a durable,
  crash-recoverable record. Btrfs rollback changes the current subvolume's
  UUID: track the new UUID in that record while retaining fixed identity
  checks for the enrolled disk, filesystem and trusted parent. An unexpected
  mismatch must not be accepted as a rollback.
- Delete the temporary internal snapshot after the copy is complete; remove
  the external previous snapshot only after success and necessary durable
  writes. On failure retain enough verified state for recovery.
- Provide an exchange hold keyed by disk identity. Setting it prevents a new
  copy immediately, including while a current copy finishes. Report ready
  only after operations finish and the disk is safely unmounted and locked.
  Clear the hold only after a monitoring cycle positively establishes that
  the disk has been removed; an enumeration error is not proof of removal.
  No Discord integration is included in this work.

## Safety constraints

The [root-source plan](../plans/configurable-guard-and-root-source.md), as
updated by the [selection design](rotation-selection-and-cli.md), supports
selecting `*` or `regex:` from the root of the configured source subvolume. The
temporary snapshot is created inside that subvolume, so only its exact
generated name is excluded from a root-source copy. Existing nested mounts,
subvolumes and snapshot stubs remain forbidden. Every root-source manual run
requires explicit confirmation: rsync can delete previously copied content.
Regex selection preserves unselected top-level destination entries.

Serialize the scheduler, exchange requests, rollback and status transitions.
Keep durable state and secrets on protected host storage, not on the
removable disk alone. Refuse unregistered, duplicate, unavailable or
ambiguous identities, unexpected mounts and pre-existing transaction
artifacts. A disk disconnect, an I/O error, a full disk or a crash can
prevent rollback or unmount: report this explicitly and do not claim the
disk is ready for removal.

### External-copy journal

The host-side journal must be durable before an operation that can change
the external copy. Its lock is held only for individual state transitions:
an exchange request must be able to set a hold while rsync is running. A
separate operation lock must serialize complete rotation and recovery runs.
Starting a transaction and checking the hold must be one atomic transition.

Record the enrolled disk's original subvolume UUID and the currently
authorized UUID separately. Before taking a rollback snapshot, persist an
intent identifying the current UUID. Accept the snapshot only after checking
that it is read-only and its Btrfs parent UUID is the authorized current
UUID. Persist a copy-started state before rsync may modify `current`. A crash
after that point requires rollback unless a completed copy was explicitly
committed after flushing the filesystem.

Persist a rollback intent before creating a writable replacement. Verify
that replacement's Btrfs parent UUID is the recorded rollback snapshot UUID,
record its new UUID and only authorize that UUID as `current` after verifying
the replacement is actually installed there. Retain the transaction until
cleanup has been verified; an unexpected identity or incomplete evidence
requires operator investigation, not automatic acceptance. This journal does
not by itself coordinate Duplicati, perform disk operations, or prove that a
disk has been safely unmounted.
Journal creation must be an explicit initialization step, not a fallback when
the state file is missing. If the journal is lost, inspect and recover the disks
before initializing a replacement; the original enrollment UUID alone cannot
prove that a partially overwritten `current` subvolume is safe.

The external-copy component uses the reserved sibling subvolumes
`.rotation-previous`, `.rotation-replacement` and `.rotation-dirty` under the
verified Btrfs top-level mount. It verifies UUID, parent UUID and read-only
property before reusing or deleting an artifact. Rollback first creates a
writable replacement of the previous snapshot, then renames the dirty
`current` aside and installs the replacement. Recovery recognizes each
intermediate layout, including an interrupted rename, and refuses any other
layout. Btrfs metadata is flushed before recording a transition that depends
on it and before clearing the transaction.

Btrfs subvolumes can report a different `st_dev` from their top-level
filesystem mount. The runner must not reject them for that reason. It instead
verifies the top-level mount and backing mapper, rejects nested mounts and
symlinks, and checks the subvolume's Btrfs UUID before mutation.

The external-copy component is not a public command. Its caller must hold a
separate exclusive operation lock, validate the LUKS device and its mapping,
mount the enrolled filesystem privately, and provide a verified, read-only
source snapshot with no nested mounts or subvolumes. The caller must also
ensure no other process changes the protected mount or its artifacts. These
requirements are not fulfilled by the journal alone.

### Manual test runner

The manual runner selects exactly one enrolled LUKS UUID, takes an exclusive
operation lock, and checks for pre-existing mounts, mappings and unfinished
transactions before opening the disk. It mounts the Btrfs top level and
verifies the mapped device and filesystem before passing it to the copy
component. It never formats or enrolls a disk. An unmount or close failure
is an error, not a safe-removal indication.

Before pausing Duplicati, the runner persists a source-operation marker
containing the selected container and snapshot path. It checks the source
and data mounts and the container's actual binds and restart policy, refuses
an active storage guard in standalone mode, pauses and rechecks the server, and requests a
graceful Docker stop without a forced-kill timeout. It validates the source
layout while the container is stopped, snapshots the parent read-only, and
restarts the same container before copying. The operator must prevent manual
Duplicati activity, independent repository writes, other service managers
and manual mount changes during the run.

On an ambiguous pause, stop, restart or abrupt interruption, the marker
remains and blocks another run. The operator must inspect the container,
API, snapshot, disk mapping and journal before explicitly recovering the
state; the runner must not guess whether it owns a pre-existing pause or
stopped container. A separate recovery command may recover an external
copy only after the correct disk is mounted and verified. Scheduling and
the exchange-monitor service remain separate work.

The Duplicati server's active-task status is not a comprehensive global
writer lock. In the previously deployed 2.4.1.2 source, status uses the
queue's current task, while the queue also supports immediate operations.
The deployment must establish and test coordination for these operations,
manual access, independent Duplicati processes and service restarts before
claiming a consistent snapshot. The new controller serializes owned
transitions, continues storage checks while copying and latches no-restart
faults before canceling workers. This does not exclude privileged Docker
users or independent writers. The older installed guard remains separate
on installations that have not completed controller cutover.
For the PoC, the owner accepts an operational restriction: operators and
other tools must not use Duplicati during the short snapshot window.
Independent processes must never write the managed repository. Queued work
still requires pausing and a subsequent idle check; this restriction is not
an enforced access barrier.

The internal snapshot is on the same filesystem as its source and is not
an independent backup. Both internal and external Btrfs snapshots consume
space as data changes; monitor free space and interrupted transactions.
Keep disk-unlock keys, Duplicati backup passphrases, configuration exports
and recovery instructions separately available for disaster recovery.
