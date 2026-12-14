# Copying a rotation disk back

See the [plan](../plans/rotation-restore.md). The operator first mounts the
selected encrypted disk using the existing read-only inspection flow, then
copies `current/` into a confirmed destination under the repository host
bind configured for the guard. The UI sees that bind at
`/backup-repositories`; the corresponding container path must be shown.

The owner selected a merge that **skips and reports existing top-level
entries**, rather than merging files into an existing backup directory.
Consequently, a conflict on a grouping directory skips everything beneath it,
including otherwise missing backups. Root-level files may belong to one
Duplicati repository; treat them as one group and skip that group if the
destination already contains root-level files. Never overwrite or delete
existing destination content.

The owner allows Duplicati to remain running. This tool cannot establish that
all independent writers are idle or prevent an operator from changing
mounts, disconnecting the disk or using a partial destination. The operator
must stop all writes to the chosen destination until the operation completes,
and must not inspect or import a partially copied backup. A copy does not
prove the source or copied repository is restorable.

Recheck the source mapping and read-only mount, destination mount identity,
and source/destination paths immediately before copying. Use unique private
staging on the destination filesystem, and publish each completed top-level
entry with a no-replace rename so an unexpected competing entry is not
overwritten. On interruption or failure, leave staging for inspection and
refuse a subsequent run while unresolved staging exists. Even successfully
published entries may precede an error; report partial completion explicitly.
Do not automatically discard, overwrite or silently resume them.

Do not infer filesystem identity from subvolume `st_dev`: the source
subvolume may differ from its top-level mount. Reject nested mounts and
subvolumes and verify its Btrfs UUID. The journal and any unresolved external
transaction must be checked before copying. The owner permits an explicit
interactive override for a missing journal or unrecognized/mismatched disk
record after independent investigation. The operator must compare the
displayed filesystem and current subvolume UUIDs with trusted evidence; the
UUIDs reported by the disk do not authenticate it. A known unfinished
transaction or source operation, or an invalid journal or configuration,
always blocks copying. Never initialize or change the journal as a fallback.
The rotation configuration and protected state directory remain required,
including for this override, so the existing operation lock can be held.
