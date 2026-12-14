# Rotation-disk journal

## Goal and feasibility

Newly prepared disks should carry an independently inspectable, timestamped
record of their latest rotation and a snapshot of the host rotation journal.
A separate Btrfs subvolume on the already encrypted rotation filesystem is
feasible and is not touched by the repository mirror. The
[design](../design/rotation-disk-journal.md) describes the ordering and
limitations of a record that spans two independently failing filesystems.

## Work and validation

1. Prepare a dedicated journal subvolume for newly enrolled disks, recording
   and verifying its identity without changing already enrolled disks.
2. Record an in-progress state durably before any external copy mutation,
   snapshot host journal transitions, and publish success or failure only
   after the relevant cleanup or rollback. Leave uncertainty visible.
3. Keep the existing host journal authoritative; make on-disk records
   accessible during read-only inspection and prevent known incomplete
   on-disk state from being silently treated as a successful copy.
4. Test enrollment, normal and failed copies, interruption at state
   transitions, recovery, identity mismatch and write failure. Document the
   format, limits, and old-disk behavior. Do not modify real disks or hosts.
