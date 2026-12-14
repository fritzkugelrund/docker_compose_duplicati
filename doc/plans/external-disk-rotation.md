# External disk rotation plan

Status: preparation and manual-runner prototypes implemented; scheduled
rotation service is not implemented or ready for production.

## Goal and feasibility

Copy a consistent Duplicati repository from the fixed Btrfs filesystem to
one of an arbitrary number of prepared, encrypted removable Btrfs filesystems.
Linux LUKS, Btrfs snapshots, rsync and systemd can provide the necessary
building blocks, but the end-to-end coordination, crash recovery and disk
identity checks require implementation and testing. A successful rsync is not
proof that a Duplicati restore will succeed.

The [design](../design/external-disk-rotation.md) records the owner's
selections and the required safety properties.

The current PoC repository is an ordinary directory inside the
`internal-backup` subvolume. The owner selected snapshotting the parent and
copying only that repository directory rather than migrating it to a new
subvolume. The implementation must verify that layout before each copy.

The host cannot currently reach Duplicati's macvlan addresses directly.
The owner instead selected a separate Docker bridge alongside the existing
macvlan; it is deployed and verified with curl using a supplied CA and
address mapping. See the [network plan](../../../../doc/plans/host-node1-macvlan-access.md).
The HTTPS API client implements mapped connections and refresh-token rotation.
The owner provisioned credentials, and two authenticated status calls
succeeded against Duplicati. Live pause/resume, rotation orchestration and
end-to-end tests remain outstanding.
See the [authentication plan](rotation-api-authentication.md).

## Work and acceptance gates

A manual runner connects enrolled-disk selection and mounting, source-side
coordination, the journal, Btrfs snapshots, rsync and rollback. Tests simulate
interruption at journal and disk-operation boundaries and exercise rsync on
temporary files. The complete workflow, actual Btrfs/LUKS operations, live
pause/resume and restore remain untested. Interrupted source operations need
operator investigation. This is not a scheduled service; use disposable media
only until the acceptance gates below are met.

On the first manual test on `host-node1`, Duplicati was stopped, a source
snapshot was created, and Duplicati restarted. The run failed before copying
because it incorrectly required an external subvolume's device ID to match
its top-level mount. A read-only inspection confirmed distinct device IDs on
the prepared disk; the check was corrected and tested. A subsequent manual
copy completed and the journal was clean. An independent restore and the new
root-source mode remain unverified.

1. Establish a reliable, version-specific way to prevent Duplicati server
   queued work while detecting idle and shutting down. The status API reports
   the queued active task but not every immediately executed operation; the
   owner accepts the operational access restriction in the design for the
   PoC. Confirm shutdown cannot silently force-kill queued work.
2. Verify the actual source subvolume layout and establish a protected,
   writable snapshot location. Nested subvolumes are not snapshotted
   recursively.
3. Design and test the persistent disk identity and rollback state machine,
   including crashes before and after each Btrfs operation and restoration
   of a snapshot with a new UUID. Unknown or ambiguous state must fail closed.
4. Implement scheduled rotation, independently protected per-disk keys and
   token, prepared-disk validation, safe mount and unlock handling, rsync,
   recovery, explicit status, exchange guard, monitoring and installation
   support. Supply a separate explicitly confirmed whole-disk preparation and
   enrollment helper; automatic rotation must never format or enroll disks.
5. Test on disposable encrypted Btrfs disks, including two-disk rotation,
   wrong and absent disks, active jobs, competing requests, host restart,
   failed and interrupted copies, full disks, rollback, disconnects, unmount
   failure, and representative independent Duplicati restores.
6. Document preparation, deployment, permissions, credential recovery,
   operations, upgrades and limitations. Do not enable services or alter the
   home-lab hosts without separate approval.

The development host lacks the `btrfs` and `cryptsetup` utilities. With the
owner's approval, a temporary privileged Ubuntu container loaded the host's
Btrfs kernel module and used an encrypted loop-backed Btrfs filesystem. A
read-only snapshot retained the original content after a write to its source;
a writable snapshot of it restored that content with a different UUID. The
test mapper and loop device were released and the container was removed.
This only verifies the underlying operations, not the rotation workflow,
crash recovery, storage guard interaction or Duplicati restores.

The earlier partition-based preparation helper was exercised on an explicitly
partitioned disposable loop device. It created a LUKS2 container, a Btrfs
filesystem and a subvolume, enrolled their UUIDs, and its separate test
recovery passphrase was accepted. The changed whole-disk validation and
workflow have not yet been exercised on a disposable whole disk. This does
not establish that the helper or rotation service is ready for production.
