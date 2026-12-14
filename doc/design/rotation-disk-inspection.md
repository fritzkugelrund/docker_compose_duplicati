# Rotation disk inspection

See the [plan](../plans/rotation-disk-inspection.md). Inspection uses a
read-only LUKS mapping and mounts the Btrfs top level read-only with log
replay disabled; the repository is under `current/`. A recovery passphrase
is requested directly by cryptsetup, never passed in arguments or logged.

By default the enrolled configuration supplies the filesystem UUID and host
key. An operator without that configuration may use the recovery passphrase
and independently supplied expected filesystem UUID. UUIDs are not hardware
authentication: independently identify the disk and preserve trusted
recovery records. A mount target must be an existing, empty, trusted
directory, not an existing mount.

Before unmounting, check the target, read-only mapping, backing LUKS UUID and
filesystem UUID. Refuse nested or unexpected mounts, and close only the
verified inspection mapping after a successful unmount. An ambiguous failure
leaves the mapping or mount for operator investigation; it is not a
safe-removal indication.

The inspection mount persists between commands. The operator must prevent
rotation, other mounts, disk removal and manual mapper changes throughout
inspection. Existing rotation checks refuse disks with active mappings, but
these tools do not provide a persistent cross-process inspection lock.
Recovery state and transaction artifacts are not changed by inspection.
