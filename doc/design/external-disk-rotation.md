# External disk rotation design

Status: preparation prototype implemented; rotation service not implemented. See the
[plan](../plans/external-disk-rotation.md) for feasibility and validation.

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
  and refresh-token authentication; separately provisioned trust and
  credentials and real-server testing remain outstanding. See the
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

Serialize the scheduler, exchange requests, rollback and status transitions.
Keep durable state and secrets on protected host storage, not on the
removable disk alone. Refuse unregistered, duplicate, unavailable or
ambiguous identities, unexpected mounts and pre-existing transaction
artifacts. A disk disconnect, an I/O error, a full disk or a crash can
prevent rollback or unmount: report this explicitly and do not claim the
disk is ready for removal.

The Duplicati server's active-task status is not a comprehensive global
writer lock. In the previously deployed 2.4.1.2 source, status uses the
queue's current task, while the queue also supports immediate operations.
The deployment must establish and test coordination for these operations,
manual access, independent Duplicati processes and service restarts before
claiming a consistent snapshot. The existing storage guard is separate and
its restart, monitor and emergency paths must be coordinated with rotation.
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
