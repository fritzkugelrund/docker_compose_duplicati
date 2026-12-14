# Journal on each rotation disk

See the [plan](../plans/rotation-disk-journal.md). Newly prepared disks have
a `journal` Btrfs subvolume beside `current`; its UUID is stored in the disk
enrollment. The subvolume contains a durable, versioned JSON record with disk
identity, UTC start and finish times, outcome, last successful completion and
the latest available snapshot of the host journal. It does not contain keys
or passphrases. It is not part of the rsync mirror or rollback subvolumes.

Before any copy mutation, publish and flush an `in-progress` record. After
each host journal transition, publish another snapshot. Mark success only
after the copy is committed and external cleanup completes; mark failure
only when no external transaction remains after verified recovery. A crash
or ambiguous cleanup normally leaves `in-progress`. An I/O error during
publication can leave the visible record's durability uncertain even if it
looks complete; investigate rather than trust it. A disk record cannot confirm
successful unmount, source-side cleanup, or a usable Duplicati restore.

The host and disk journals cannot be updated atomically together. Either
copy can be stale after a crash. The disk record is recovery evidence, not
authorization to overwrite the host journal, initialize state, or bypass
transaction and mount checks. Never infer success solely from matching UUIDs.
The host-side journal and separate recovery-material archive remain needed.
Existing enrolled disks are not reformatted or silently upgraded.
