# Duplicati host-local Compose

Duplicati proof of concept on `host-node1`. Duplicati pulls completed,
application-consistent backup artifacts from remote sources and stores its
repository on the host's internal backup disk. An experimental manual
off-site disk rotation runner is included.

The [host path consolidation plan](doc/plans/host-service-paths.md) moves
configuration to `/etc/duplicati-backup`, installed tools to
`/usr/local/lib/duplicati-backup` and mutable state to
`/var/lib/duplicati-backup`. Changes in this checkout are not deployed
automatically; existing hosts must be migrated and reviewed first.
On `host-node1` the manager layout and compatible helper snapshot were
migrated on 2026-12-15 without restarting the container. Later that day the
owner-installed unified controller was activated after an approved fault
reset and read-only recovery/storage checks. The existing container was
started without recreation. The service is running with boot startup enabled.
The rotation configuration targets the `backup` Compose project.
Subsequent approved maintenance recreated the container for HTTPS port 443,
preserving the image, settings key, data binds and existing certificate.

Installed unit files belong only in `/etc/systemd/system/`; the checkout
retains their source versions. The redundant host `unit-staging` copies were
removed on 2026-12-15 after verifying identical installed units. No services
were enabled, stopped or restarted.

The [unified-controller plan](doc/plans/unified-controller.md) and
[design](doc/design/unified-controller.md) describe the core controller now
implemented in this checkout: one service owns startup, storage monitoring,
shutdown and manually requested rotation. It is active on `host-node1`;
live failure-injection and independent restore acceptance remain outstanding.
Do not combine it with the old four-unit guard or bypass standalone exclusions.

The entry point is `tools/duplicati_manager.py`. Installed Compose and
configuration files reside directly at `/etc/duplicati-backup/compose.yaml`,
`/etc/duplicati-backup/configs/compose.env` and
`/etc/duplicati-backup/configs/manager.json`. See
[upgrading the manager layout](#upgrading-the-manager-layout) for older hosts.

## External rotation work in progress

The [rotation plan](doc/plans/external-disk-rotation.md) and
[design](doc/design/external-disk-rotation.md) describe the intended service.
**The manual runner remains experimental. Use disposable media only.
Scheduling and the exchange-monitor service are not implemented.**

A prototype connects disk unlocking and mounting, Duplicati coordination,
read-only source snapshots, rsync and journaled external rollback. Its
failure-path tests use simulated devices; they do not prove that a copied
Duplicati repository is restorable.

The unfinished rotation API client has successfully retrieved authenticated
status twice over the host bridge, rotating its refresh credentials each time.
The manual runner uses this client. One manual PoC copy completed on a
real disk; independent restore, interruption recovery and the new root-source
mode remain unverified. No rotation schedule or exchange monitor is installed.

### Controller-managed disposable rotation

After the [controller installation and cutover](#unified-systemd-controller),
use the installed manager while `duplicati.service` is running:

```sh
python3 tools/rotation_manual.py list
sudo -A python3 /usr/local/lib/duplicati-backup/duplicati_manager.py status
sudo -A python3 /usr/local/lib/duplicati-backup/duplicati_manager.py rotate \
  --disk ENROLLED-LUKS-UUID --disposable --confirm-root-mirror --wait
```

Acceptance returns an operation ID, not success. Without `--wait` the CLI
returns immediately; use status and journald to follow the operation.
With `--wait`, copy progress appears on stderr and the final status is
printed as JSON; failed, skipped or interrupted operations exit nonzero.
Only the latest operation is retained in status. Duplicate requests are
rejected, not queued; busy or paused Duplicati skips the operation.
Scheduling, automatic disk selection/exchange and off-host alerts are deferred.

The controller continues checking internal storage during copies. Its worker
uses the existing snapshots, journal, progress reporting and disk cleanup,
but delegates container stop/restart to the controller. Do not use Duplicati
or independent repository writers during the snapshot window.

### Standalone disposable rotation and offline recovery

Review the [design](doc/design/external-disk-rotation.md) and verify both
disk and source identities before a test. The runner temporarily stops
Duplicati and writes to the selected external disk. It neither formats nor
enrolls disks. Do not use Duplicati, run independent repository writers,
change mounts or start the storage guard during a run. The API's idle check
is not a global writer lock. The storage guard and monitor must be inactive
and disabled. The unified controller must also be stopped; these standalone
commands are not the controller request interface. Stop services only with
approval and account for their container-stop behavior.

1. Merge `state_directory`, `source` and `api` from the
   [example](configs/rotation.json.example) into the existing root-owned
   `rotation.json`; **preserve its existing `disks` array** and per-disk
   keys. Verify all example paths, UUIDs, container and API settings for
   the host. The config must be mode `0600`; keys and refresh credentials
   remain separately protected. Do not replace the live config with the
   example's empty disk list.
2. Create the configured state directory as root, mode `0700`. Initialize
   the journal **only once**, after checking that no earlier rotation state
   or incomplete copy needs recovery:

   ```sh
   sudo -A install -d -o root -g root -m 0700 \
     /var/lib/duplicati-backup /var/lib/duplicati-backup/rotation
   sudo -A python3 tools/rotation_manual.py init \
     --config /etc/duplicati-backup/rotation.json
   ```

3. Check the journal, confirm the selected enrolled LUKS UUID and that
   Duplicati is idle, then explicitly run against disposable media:

   ```sh
   python3 tools/rotation_manual.py list
   sudo -A python3 tools/rotation_manual.py status \
     --config /etc/duplicati-backup/rotation.json
   sudo -A python3 tools/rotation_manual.py run \
     --config /etc/duplicati-backup/rotation.json \
     --disk ENROLLED-LUKS-UUID --disposable --confirm-root-mirror
   ```

For a container binding the source subvolume itself, set
`source.repository` to `*` (the root of `source.source_parent`, not the Btrfs
top-level filesystem). **Upgrade:** `/` is no longer accepted; change existing
root-source configurations to `*` when updating the runner. `*` includes
root-level files and mirrors the entire root with rsync `--delete`, which can
remove the previous external layout.

To select top-level directories instead, use a Python full-match expression
prefixed with `regex:`, for example `regex:.*vps` or `regex:.*host.*vps`.
Root-level files and unmatched destination entries are preserved. Each
selected directory is mirrored separately with `--delete` inside it; if no
source directory matches, the run fails without changing the external copy.
Hard links spanning separate selected top-level directories are not preserved
across the separate rsync invocations. An ordinary single directory name
remains literal. Both `*` and `regex:`
require `--confirm-root-mirror` on every run. Keep an independent copy and
verify source and destination first. Set the source container, project and
`data_path` to the actual deployment. The temporary snapshot's own entry is
excluded; other nested mounts, subvolumes and snapshot stubs are rejected.
The source root must be bound at `/backup-repositories` in Duplicati for
`*` and `regex:`. See the [selection design](doc/design/rotation-selection-and-cli.md).

The runner first scans the selected copies to estimate how much data needs
transfer, then shows one estimated copy progress bar and final average MB/s
on stderr. The initial scan may take significant time. Unchanged files are
excluded; sizes and speed represent logical file data, not physical disk
throughput. The percentage is an estimate, and 100% refers to copying only,
not the subsequent sync and cleanup.
The runner exits successfully only after the snapshot is cleaned up and the
external disk is unmounted and locked.
Verify a separate Duplicati restore before relying on the copy. The example
schedule is not active and inserting a disk does not initiate a run.

If interrupted or an error occurs, inspect the output, journal, Duplicati
state, source-operation marker, mounts and mapper before retrying or
removing a disk. An uncertain pause or stop deliberately leaves
`source-operation.json` in the state directory and blocks further runs;
do not remove it or reinitialize the journal without investigating.
An unfinished external transaction can be recovered with the same disk
after any pre-existing mapper and mount have been safely resolved:

```sh
sudo -A python3 tools/rotation_manual.py recover-external \
  --config /etc/duplicati-backup/rotation.json \
  --disk ENROLLED-LUKS-UUID
```

The runner does not automatically recover an interrupted source operation,
clear exchange holds, monitor removal, or prove that a disk is safe to
remove after an error. Preserve the journal as recovery material, but
inspect disk identities and transactions before using an older journal copy.

The prototype [preparation helper](tools/prepare_rotation_disk.py) is separate
from the service. It requires root, an interactive terminal, an explicitly
selected whole disk, and exact path confirmation before formatting.
It creates a separate random host key and prompts for an independent LUKS
recovery passphrase, then creates a Btrfs `current` subvolume and records the
LUKS, filesystem and subvolume UUIDs in a JSON configuration. Newly prepared
disks also have a separate `journal` subvolume, whose UUID is enrolled.
It retains the
host key if preparation fails; inspect the disk before retrying.
Formatting destroys all data and the partition table on the entire disk.

### External disk layout

The helper encrypts an **entire dedicated disk**, without a partition table:

```text
External disk / LUKS2 container          (e.g. /dev/sdX; LUKS UUID)
└── Unlocked device-mapper device
    └── Btrfs filesystem                (filesystem UUID)
        └── Top-level subvolume         (ID 5, created with the filesystem)
            ├── current                 (repository subvolume with its own UUID)
            └── journal                 (journal subvolume with its own UUID)
                └── status.json         (rotation status and host-journal snapshot)
```

The helper formats the selected whole disk as LUKS2, creates the Btrfs
filesystem **inside the unlocked container**, and creates `current` and
`journal` under its top-level subvolume. Both are Btrfs subvolumes, **not
additional partitions**: `current` holds the external Duplicati repository,
while `journal` holds rotation status and a host-journal snapshot outside
the repository mirror. The helper mounts the filesystem temporarily to create
the subvolumes, then
unmounts and closes it. It does not set up a permanent mount or perform a
backup.

It refuses partitions, disks with partitions or dependent devices, and disks
reported as mounted or active swap. It also requires a reported serial number
or WWN and consistent kernel device numbers. It does not remove existing partitions;
if a disk has any, first make a separately approved plan to remove its
partition table after independently checking that all its data can be erased.
The checks cannot prove a device is unused in every mount namespace or prevent
hotplug races. Independently check the disk's serial, all mounts, swap, and
holders before confirmation; do not hotplug it during preparation. It does
not change existing disks unless explicitly invoked for them. Use only a
disposable test disk until the prototype is validated and rotation is ready.

The host prerequisites include Python 3, systemd, Docker,
`cryptsetup`, `btrfs-progs`, `rsync`, and `util-linux` (`lsblk`, `blkid`,
`mount` and `umount`). Host keys and recovery passphrases must be protected
and backed up separately off-site. The example
[rotation configuration](configs/rotation.json.example) is only a starting
point, not an installed service configuration. Scheduling and service
activation instructions will follow once they are implemented and tested.

For disposable testing only, copy the example to a root-owned configuration
file and create a root-owned key directory with mode `0700`. Then run the
helper as root with that file, directory and a dedicated, unpartitioned test disk:

```sh
sudo -A python3 tools/prepare_rotation_disk.py \
  --config /path/to/rotation.json --key-dir /path/to/private-keys \
  /dev/disk/by-id/TEST-DISK
```

The helper generates the per-disk binary key in the supplied directory; it
does not print the key. It also asks for a separate recovery passphrase.
Keep protected copies of both separately from the appliance, and test
unlocking with the recovery passphrase. If preparation fails, do not assume
the disk is unchanged or rerun blindly: the helper reports the retained
key location for investigation. The example schedule is not active.

New rotation runs require an enrolled `journal_subvolume_uuid`. Older
enrolled disks without it remain available for inspection and recovery of an
already-started transaction, but cannot start a new rotation. They are not
silently modified or reformatted. Prepare new disposable disks with the
updated helper; **never rerun the destructive preparation helper on a disk
whose data must be retained**. A non-destructive upgrade for older disks is
not implemented.

The `journal/status.json` file contains UTC start/finish times, the latest
outcome, the last successful completion time, disk/subvolume identities, and
a host-journal snapshot. An `in-progress` record is flushed before modifying
`current/` and updated as the runner advances its host journal. A successful
record means the external copy was committed and its rollback artifacts
cleaned up—not that unmount, source cleanup, or a Duplicati restore succeeded.
On a copy failure, `failed` is recorded after verified rollback or cleanup;
the previous successful timestamp is retained. If the error is known but
recovery is unresolved, an `in-progress` record also has `failed_at` and
`recovery: unresolved`, provided the disk remains writable. An interrupted
or unresolved run stays `in-progress` until recovery or investigation. If the disk or a
journal write fails, even a visible final record may not be durable. Failures
before the external copy begins, such as a source snapshot failure, do not
necessarily produce a new disk-journal entry.

The disk record is not an authoritative replacement for the host journal:
they are written on different filesystems and can disagree after interruption.
Never blindly copy the embedded host snapshot into live state. If the host
journal has no transaction but the disk still reports `in-progress`,
`recover-external` cannot resolve it automatically; investigate before any
further copy or restore. Continue backing up the separate recovery material.
See the [disk-journal design](doc/design/rotation-disk-journal.md).

### Read-only disk inspection

The [inspection helper](tools/inspect_rotation_disk.py) lists disks and mounts
the selected LUKS disk read-only, with Btrfs log replay disabled. It mounts
the filesystem top level; the repository is under `current/`. See the
[design](doc/design/rotation-disk-inspection.md). Confirm the disk identity
and serial independently. Do not run rotation, remove the disk, or change
its mapping or mounts while inspecting it; there is no persistent inspection
lock. Check the rotation journal for an unfinished transaction first.

On the host, create a new empty mount directory and use the enrolled host key:

```sh
python3 tools/inspect_rotation_disk.py --help
python3 tools/inspect_rotation_disk.py list
sudo -A mkdir -m 700 /mnt/duplicati-inspect
sudo -A python3 tools/inspect_rotation_disk.py mount LUKS-UUID /mnt/duplicati-inspect
sudo -A ls -la /mnt/duplicati-inspect/current
sudo -A cat /mnt/duplicati-inspect/journal/status.json  # newly prepared disks
sudo -A python3 tools/inspect_rotation_disk.py unmount LUKS-UUID /mnt/duplicati-inspect
sudo -A rmdir /mnt/duplicati-inspect
```

By default the helper uses `/etc/duplicati-backup/rotation.json`;
use `--config` if it is elsewhere. To use the recovery passphrase instead,
add `--rescue-passphrase` to `mount`. Without the configuration, also supply
the option when mounting: after unlocking, the helper displays the detected
Btrfs UUID and asks for confirmation. Without configuration it asks again
before unmounting. Only `y` or `yes` accepts; other answers abort. A declined
mount confirmation closes the verified, unmounted mapping; a declined unmount
leaves the mount in place.

The displayed UUID comes from the disk itself: accepting it does **not** prove
the disk is the intended one. Check its serial and, where possible, compare
the UUID with separately protected recovery records. You can instead provide
`--filesystem-uuid EXPECTED-BTRFS-UUID` to both `mount` and `unmount`. The
passphrase is entered directly into cryptsetup, not passed on the command line.
A missing configuration permits interactive recovery; an invalid, unsafe or
unreadable configuration remains an error.

For example, without the configuration:

```sh
sudo -A python3 tools/inspect_rotation_disk.py mount LUKS-UUID /mnt/duplicati-inspect --rescue-passphrase
sudo -A python3 tools/inspect_rotation_disk.py unmount LUKS-UUID /mnt/duplicati-inspect
```

Stop on errors and inspect the mount and mapping before retrying or removing
the disk. The helper deliberately leaves ambiguous mappings for
investigation. Viewing repository files does not establish that Duplicati can
restore their contents; test a separate restore.

### Copy a rotation disk back and import a backup

The experimental `restore` action copies the inspected disk's `current/`
contents into the repository host bind configured by the Duplicati guard.
It requires the complete, valid rotation configuration (including the disk
enrollment), the protected rotation state directory, and the guard
configuration. Mounting without configuration as described above is possible,
but **copy-back is not**; recover and review the configurations first.
It takes the rotation operation lock, refuses known unfinished transactions
and source-operation markers, and does not change the journal.
See the [copy-back design](doc/design/rotation-restore.md).

Beforehand independently verify the disk, inspect `current/`, and check the
journal and its recovery history. Do not run rotation, change mounts, or
disconnect the disk. Duplicati may remain running, but pause scheduling and
ensure no job or other writer accesses the selected destination until copying
is finished; this tool cannot enforce that. The destination must already exist
under the guard's configured host bind, with trusted root-owned parents.
For disks enrolled with a journal subvolume, copy-back also checks its identity
and refuses an incomplete or never-successful on-disk record, even when the
host-journal override is selected. Legacy disks have no such check.

With the inspection disk already mounted as above, from the reviewed checkout:

```sh
sudo -A python3 tools/inspect_rotation_disk.py restore LUKS-UUID /mnt/duplicati-inspect
```

By default this copies into the configured bind root. To use an **existing**
subdirectory, add `--destination /absolute/host/path/inside/the/bind`.
Add `--config /path/to/rotation.json` if needed. The helper displays the
configured host bind, the chosen destination, its corresponding container
path below `/backup-repositories`, and every `COPY` and `SKIP`; approve only
after checking them. Existing top-level entries are skipped in their entirety,
not merged or overwritten. If the destination already has root-level files,
all incoming root-level files are skipped as a group. Review skipped entries:
they have not been restored by this operation.
The copy uses the same initial transfer estimate, overall progress bar and
average logical MB/s described above; 100% does not mean the final filesystem
sync has completed.

If the journal is missing or its disk record does not match, investigate
independently first. Only after comparing the disk identity and displayed
filesystem and `current` subvolume UUIDs against trusted recovery records,
you may repeat with `--allow-unverified-state` and explicitly type
`UNVERIFIED` at the extra prompt. A UUID read from the disk cannot prove
its identity or that the copy is complete, and a stale journal may appear
valid. The override does not accept a corrupt journal, an unfinished
transaction or a source-operation marker and does not recreate the journal.
Restore-copy approval remains a separate prompt.

On failure or interruption, **do not import or use partial results**. Some
top-level entries, including individual root-level files, may already have
been published. Inspect the destination and the retained
`.duplicati-restore-*` directory before deciding how to recover; a subsequent
run refuses unresolved staging. Do not delete it blindly. After a successful
copy and inspection, unmount the disk with the inspection helper.

To recover a Duplicati backup job:

1. Keep scheduling paused until recovery is complete. In the Duplicati UI,
   select **Add backup → Import from target**, choose **Local filesystem**,
   and select the copied repository's **container path**, which may differ
   from its old location. Enter the backup encryption passphrase, select the
   stored backup configuration and choose **Import metadata**. Review and
   adjust the configuration before saving. Import from target depends on a
   stored task configuration; it may be absent, for example when task
   configuration storage was disabled or for an unencrypted backup using the
   default setting. In that case recover or recreate the configuration by
   another supported method. Imported metadata is not the local job database.
2. Saving may trigger a scheduled backup automatically, potentially before
   recovery is complete. Check the destination, sources and credentials.
   The observed automatic run failed in this recovery scenario; failure is
   not inevitable. For a missing or inconsistent local database, open the
   backup's three-dot menu → **Database** → **Create new (delete and
   repair)**. Rebuilding can take a long time and discards local logs; do not
   use it blindly for unrelated errors.
3. Re-enter secrets that were not included in the exported configuration,
   such as SSH source credentials, by editing the backup. Confirm that old
   versions are available, review scheduling, and run a backup when ready.
   Independently restore sample files and verify their contents; seeing
   versions or completing a backup does not prove a restore works. Never let
   two Duplicati installations write to the same repository concurrently.

Duplicati references: [import and export configurations](https://docs.duplicati.com/configuration-and-management/import-and-export-backup-configurations),
[migrating to a new machine](https://docs.duplicati.com/configuration-and-management/migrating-duplicati-to-a-new-machine),
[local database](https://docs.duplicati.com/database-and-storage/the-local-database),
and [restoring files](https://docs.duplicati.com/getting-started/restoring-files).

### Optional external-disk standby

The opt-in [udev rule template](configs/99-duplicati-disk-standby.rules)
sets `hdparm -S 60`, approximately **five minutes idle**, on explicitly
selected physical disks at boot or reconnection. This is a drive-managed
idle timer, not an immediate sleep command: normal backup I/O should keep
the disk active. The rotation service is not required for this setting.
See the [plan](doc/plans/external-disk-standby.md) and
[design](doc/design/external-disk-standby.md).

Requirements: Linux udev, `/usr/sbin/hdparm`, a stable physical
`/dev/disk/by-id/` link, and a drive/controller combination that supports
the ATA standby command. USB bridges may reject or ignore it. No disk is
selected by the checked-in placeholder.

1. Identify each dedicated prepared disk independently, including its
   serial number, and choose its exact **whole-disk** hardware link under
   `/dev/disk/by-id/` (not a partition, LUKS mapper, or filesystem UUID).
   Confirm that the link resolves to the intended disk. A link can change
   when a disk is moved to a different enclosure.
2. Copy the template to a private working file, then replace
   `REPLACE-WITH-EXACT-DISK-ID` with the link name after `/dev/disk/by-id/`.
   Repeat the entire rule for each disk. Use exact identities, not glob
   patterns or a rule that matches every disk. Review for collisions with
   existing udev or power-management rules. For example:

   ```sh
   cp -n configs/99-duplicati-disk-standby.rules ~/duplicati-disk-standby.rules
   # Edit and review ~/duplicati-disk-standby.rules.
   ```

3. After explicit host-change approval, install the reviewed file as
   `/etc/udev/rules.d/99-duplicati-disk-standby.rules` and reload udev rules
   as shown below. First inspect any existing file at that destination:
   `install` would overwrite it.

   ```sh
   sudo -A install -o root -g root -m 0644 ~/duplicati-disk-standby.rules \
     /etc/udev/rules.d/99-duplicati-disk-standby.rules
   sudo -A udevadm control --reload
   ```

   Reloading does not apply the rule to a disk already connected. For that
   disk only, after independently confirming its identity and obtaining
   approval, apply the same setting:

   ```sh
   sudo -A hdparm -S 60 /dev/disk/by-id/EXACT-REVIEWED-DISK-ID
   ```

4. Verify the rule is selected for each disk and absent for unrelated disks
   with `sudo -A udevadm test --action=add /sys/class/block/DEVICE`; its test output
   shows the intended `RUN` command but does not execute it. Check the udev
   journal for errors on an actual connection. After a controlled idle
   period, use `sudo -A hdparm -C /dev/disk/by-id/EXACT-REVIEWED-DISK-ID`
   to check power state. Obtain approval before host-side testing; querying
   or other monitoring may itself affect power state on some hardware.

The kernel and drive may accept the command without actually honoring the
timeout. Background reads, SMART monitoring, enclosure behavior, controller
resets, or other power policies can keep a disk awake or change the setting.
Frequent start/stop cycles may increase wear; monitor drive health and adjust
the timeout if needed. The rule has not been validated on the target disk.
To disable it, remove the reviewed host rule after approval and reload udev;
an already configured drive may retain its current timeout until separately
changed or power-cycled. No repository operation installs or applies the rule.

### Separate recovery-material backup

The [recovery backup helper](tools/backup_recovery_material.py) exports
recovery material as a GnuPG AES-256 passphrase-encrypted tar archive. It
streams encryption directly to a temporary file on a separately mounted
device, reads the ciphertext back, verifies decryption and file hashes,
and then publishes a uniquely named archive without overwriting old ones.
It does **not** copy Duplicati repositories or guarantee a successful restore.
See the [plan](doc/plans/recovery-material-backup.md) and
[design](doc/design/recovery-material-backup.md).

Requirements: Python 3, GnuPG 2 with loopback pinentry, `findmnt` from
util-linux, and a separate writable, mounted filesystem supporting hard
links and directory fsync (for example ext4 or Btrfs). Its mount point must
be owned by root and not group/world writable. Prepare and mount this separate
device by an independently reviewed procedure; this helper does not format
or mount it. Verify the device and filesystem UUID independently, e.g.:

```sh
findmnt --mountpoint /media/recovery --output TARGET,SOURCE,FSTYPE,UUID,FSROOT
```

Confirm that the device and UUID belong to the intended **separate physical
device**, not the appliance, repository, or rotating disks. UUIDs can be
cloned; this check is not hardware authentication. The helper requires an
exact mount point and matching UUID, checks mount identity again before
publishing, and rejects input files on the destination's `st_dev`; that
check alone does not establish physical independence, particularly for Btrfs
subvolumes. Keep the device connected throughout and do not remount it
during the operation.

By default all of these are required. Missing inputs, empty required files
and empty input directories fail:

- `/etc/duplicati-backup/private/rotation/`: all rotation host keys,
  including every key referenced by the enrolled disks.
- `/etc/duplicati-backup/rotation.json`: disk UUIDs and configuration.
- `/etc/duplicati-backup/compose.yaml`,
  `/etc/duplicati-backup/configs/compose.env` and `configs/manager.json`:
  the installed Compose snapshot and manager configuration.
- `/etc/duplicati-backup/private/duplicati-settings.key`: the key selected
  by the guard, which must match the export's settings-key argument.
- The CA and rotation journal at the paths specified in rotation.json.
  An existing source-operation marker is also included.

The rotation configuration and key directory are not installed automatically
yet, so create them only as part of a reviewed setup. If their locations or
the settings key name change, provide `--key-dir`, `--rotation-config`,
`--config-dir` and/or `--settings-key` as appropriate; see `--help`.
All paths must be absolute, contain no symbolic links, and inputs cannot
cross filesystem boundaries. Stop changes to these files during the export.
The exporter takes the rotation operation lock and validates the journal;
it fails if the journal is missing or rotation is active. An older journal
may be stale and is evidence, not permission to resume blindly. Rotating API
credentials and pending-token markers are deliberately excluded: re-login
after recovery rather than restoring an old token.
Add any other required files explicitly, for example securely exported job
configurations or separately stored credentials:

```sh
sudo -A python3 tools/backup_recovery_material.py \
  --mount /media/recovery --filesystem-uuid EXPECTED-FILESYSTEM-UUID \
  --include /absolute/path/to/extra-recovery-files
```

Enter and confirm a strong **independent archive passphrase** when prompted;
it is not passed in the command line or stored in the archive. Keep it
separately available off-site, not only on the appliance or these disks.
Back up again after key, disk, configuration or credential changes; retain
older versions according to a reviewed policy. An interruption can leave an
encrypted `.tmp` file: after checking no export is running, inspect and remove
only that specific incomplete file. Safely unmount the device before removal.

The defaults do **not** automatically collect Duplicati job encryption
passphrases, SSH private keys and host-key verification data, UI credentials,
job configuration exports, or the Duplicati settings/database files.
Inventory these explicitly and include protected exports with `--include`
where appropriate, or back them up separately. A settings key alone does not
contain the jobs or schedules; back up the Duplicati state consistently and
test restoring it. Do not copy a live SQLite database as if it were consistent.
The Duplicati job passphrases are distinct from the settings key and archive
passphrase. Keep all recovery copies protected and independently accessible.
If the former PoC settings database must remain recoverable, also include its
separately retained key, for example
`--include /etc/duplicati-backup/private/duplicati-poc-settings.key`.
Consider separately backing up each LUKS header using a reviewed procedure,
then include the protected header backups in the archive. Old header backups
can still permit old credentials to unlock the disk, even after key-slot
changes; protect and retire them accordingly. Only include trusted,
access-controlled source paths, and do not modify them during export.

#### Independent recovery test

On a trusted separate machine with GnuPG and tar, obtain the archive and
its separately stored passphrase. Decrypt only into a private, trusted
directory on protected storage; extraction produces plaintext secrets.
For example, after creating `/secure/recovery-test` with mode `0700`:

```sh
umask 077
set -o pipefail
gpg --decrypt /path/to/recovery-material-EXAMPLE.tar.gpg |
  tar -x -C /secure/recovery-test
```

`set -o pipefail` requires Bash or another supporting shell. Check both
commands succeed. Files are stored under `root/` followed by their original
absolute paths; inspect and restore them selectively with correct ownership
and permissions, never blindly over an existing system. Remove the plaintext
test copy securely according to the storage medium's properties. On a
disposable test disk, verify LUKS unlock using a recovered host key and the
separately stored recovery passphrase; separately restore Duplicati state,
jobs, schedules and actual backup data. A successful archive verification or
LUKS unlock alone does not prove complete disaster recovery.

**PoC only:** the UI access restrictions, disk identity enforcement,
automatic startup and secret provisioning require further design.
Production backup coverage and off-site protection are not established.
See the [plan](doc/plans/initial-deployment.md) and
[design](doc/design/host-local-compose.md).

## Files and configuration

- [compose.yaml](compose.yaml): official image, persistent state,
  repository bind mount, external macvlan and host-access bridge attachments.
- [configs/compose.env.example](configs/compose.env.example): non-secret PoC
  configuration template. The local `configs/compose.env` is ignored by Git.
- [configs/manager.json.example](configs/manager.json.example): manager
  project and settings-key path; local `configs/manager.json` is ignored by Git.
- [configs/network.env.example](configs/network.env.example): shared
  host-local macvlan inventory template for the optional network helper.
- [tools/](tools/): optional host-side systemd installation and storage
  guard helpers; the units are in [configs/](configs/).
- [doc/plans/](doc/plans/) and [doc/design/](doc/design/): PoC gates and
  deployment design.

Use a standalone checkout on the service host; the parent project checkout
under `external/` is for development. Keep the PoC state and repositories
separate from any future production deployment. Each Duplicati backup job
must use its own destination folder beneath `/backup-repositories`.

For a new checkout, create the local configuration without overwriting an
existing one:

```sh
cp -n configs/compose.env.example configs/compose.env
```

Review and adapt its image, network, storage paths and filesystem identities
before use. Keep secrets in their separately provisioned locations.
Keep `DUPLICATI_WEBSERVICE_PORT=8200` for initial setup. After uploading and
activating an HTTPS certificate in the Duplicati UI, change it to `443` for
portless access. See [initial HTTP setup and HTTPS activation](#initial-http-setup-and-https-activation)
for the required container recreation and matching rotation API settings.
When updating an existing checkout where `configs/compose.env` is tracked,
back it up outside the checkout first: the Git update removing the tracked
file may delete the local copy. Restore your host-specific file afterward.

The settings database is configured for encryption. Supply
`DUPLICATI_SETTINGS_ENCRYPTION_KEY` separately and keep the real key, UI
credentials, SSH keys and backup passphrases out of Git and separately
recoverable. The Compose environment is visible to privileged Docker users;
the actual provisioning method still needs review. The settings key is
different from the backup encryption passphrase.

Validate the draft without running Docker containers or using a real key:

```sh
DUPLICATI_SETTINGS_ENCRYPTION_KEY=validation-only \
  docker compose --env-file configs/compose.env config --quiet
```

This checks Compose syntax and interpolation, not the existence or identity
of storage or the external networks, connectivity, credentials or application
behavior. No host port or UI proxy is configured. The macvlan attachment
exposes the container's listening services directly on the LAN addresses;
access restrictions, authentication and TLS must be verified before use.

## Previous PoC

On 2026-12-06 the owner approved starting the PoC and temporary HTTP UI
exposure. Container `duplicati-poc-duplicati-1` was started from deployment
revision `4791774`. After an IPv4 address conflict was discovered, the owner
approved recreating it with the addresses below. HTTP returned 200 from
`host-node2` at `http://192.168.2.13:8200/` and
`http://[fd8b:2ea0:efa2:6c02:200::d]:8200/` at that time. After the
2026-12-12 recreation, HTTPS returned 200 at those addresses; the test did
not validate the certificate, login or network isolation.

A settings-encryption key was created on `host-node1` at
`/etc/duplicati-poc-settings.key`, owned by root with mode `0600`. The key
is also supplied to the container environment and is visible to privileged
Docker users. Preserve it securely and separately off-site; losing it can
make the settings database inaccessible. It is not the backup passphrase.
The owner's first sign-in link may be found in the container logs; view it
only in a trusted session and do not share or paste it. Set an appropriate
UI password through the UI.

The restart policy is `no`. The startup checked the expected filesystem
UUID and subvolume immediately before starting, but this was a one-time
check. The optional guard below is not installed or active unless explicitly
installed and enabled. Any host service start, stop or recreation requires
owner approval.

## Settings key and manual startup

The existing PoC must always use its existing settings key. Restore that key
from its secure backup if it is lost; do not generate a replacement for an
existing settings database.

For a **new, independent installation only**, create a new key once on its
host. This requires `openssl`, creates a root-owned file with mode `0600`,
and refuses to overwrite an existing file:

```sh
sudo sh -c '
  set -eu
  umask 077
  key=$(openssl rand -hex 32)
  set -C
  printf "%s\n" "$key" > /etc/duplicati-backup/private/duplicati-settings.key
'
```

Keep a separately recoverable, protected off-site copy of the key. Do not
print it, commit it, put it in `configs/compose.env`, or confuse it with
a backup encryption passphrase.

Before each PoC start or recreation, check both configured bind paths on
`host-node1`:

```sh
sudo findmnt --target /data/backup-storage/internal/poc \
  --output TARGET,FSTYPE,UUID,FSROOT
sudo findmnt --target /data/docker/duplicati/poc \
  --output TARGET,FSTYPE,UUID,FSROOT
```

Proceed only if the first resolves to Btrfs UUID
`9604b754-b0da-40b7-99b2-8037bb0da367` with filesystem root
`/internal-backup`, and the second to Btrfs UUID
`eaa5504b-5c2a-42c1-92c8-3f5c55c54454` with filesystem root
`/docker-data`. Stop if either check fails or the configured paths change
without a reviewed update to these expectations. These are manual checks,
not an automatic safeguard.

After confirming no backup, restore or maintenance job will be interrupted,
run from the host's deployment checkout with the existing key. This manual
command bypasses the systemd guard; if the guard is installed, use its
service instead:

```sh
sudo sh -c '
  set -eu
  test -s /etc/duplicati-backup/private/duplicati-settings.key || {
    echo "Settings key missing or empty; do not start Duplicati" >&2
    exit 1
  }
  DUPLICATI_SETTINGS_ENCRYPTION_KEY=$(cat /etc/duplicati-backup/private/duplicati-settings.key)
  export DUPLICATI_SETTINGS_ENCRYPTION_KEY
  docker compose --env-file configs/compose.env up -d duplicati
'
```

Compose may recreate the container if its configuration or image changed.
The key is supplied as a container environment variable and remains visible
to privileged Docker users.

## Unified systemd controller

### Initial HTTP setup and HTTPS activation

`DUPLICATI_WEBSERVICE_PORT` in `configs/compose.env` sets the container's
`DUPLICATI__WEBSERVICE_PORT`. Compose defaults to **8200** if this variable
is unset or empty; the example explicitly sets it to `8200`. This is the
native listener, not a Docker host-port mapping.

1. For a new instance, keep `DUPLICATI_WEBSERVICE_PORT=8200` and open
   `http://backup.int.harzweg.lan:8200/` (use the configured container IP
   instead if hostname access is not yet allowed). Restrict this initial HTTP access to
   a trusted setup network: credentials are not protected by TLS yet.
2. Upload the HTTPS certificate and any required certificate password in the
   Duplicati UI, save the settings and activate HTTPS. If a restart is
   required, coordinate it through the manager service rather than starting
   another container. Verify certificate-valid access at
   `https://backup.int.harzweg.lan:8200/` before changing the port.
   See [configuring HTTPS](https://docs.duplicati.com/configuration-and-management/configuring-https).
3. Set `DUPLICATI_WEBSERVICE_PORT=443` in the deployment configuration.
   The installed manager reads `/etc/duplicati-backup/configs/compose.env`,
   not subsequent checkout edits: keep the reviewed checkout configuration
   and installed snapshot consistent. Existing HTTPS deployments must
   explicitly retain `443` when adopting this configurable Compose template.
4. Update `rotation.json` as described below, then recreate the container
   using the controlled maintenance procedure. Verify
   **`https://backup.int.harzweg.lan/`** without a port suffix.

Changing the port does not enable HTTPS. The certificate/TLS configuration
is retained in the server database; its hostname must match the browser/API
URL. No proxy or host port publication is needed.

### Matching the rotation API configuration

`rotation.json` is plain JSON: its `api.url` is **not automatically derived**
from `DUPLICATI_WEBSERVICE_PORT`. Keep the scheme and port aligned:

| Web setup | `DUPLICATI_WEBSERVICE_PORT` | `rotation.json` `api.url` |
| --- | --- | --- |
| Initial HTTP | `8200` | Not usable: the rotation client requires HTTPS |
| HTTPS before port change | `8200` | `https://backup.int.harzweg.lan:8200` |
| HTTPS on the standard port | `443` | `https://backup.int.harzweg.lan` |

The [rotation example](configs/rotation.json.example) represents the final
HTTPS-on-443 setup. If retaining HTTPS on 8200, change its `api.url`
accordingly. `api.connect_ip` remains the host-bridge destination IP, without
a port; the connection port comes from `api.url`. Keep the CA certificate
and hostname verification configured.

When migrating from 8200, quiesce jobs and stop the controller before updating
its installed Compose snapshot, `configs/compose.env` and `rotation.json`
API URL. Preserve private
rollback material, the existing settings key, database and image version.
Remove only the verified stopped container without deleting volumes, then
start the manager so it creates and validates the replacement. Merely
restarting the manager adopts/starts an existing container and does not apply
new container environment settings, including a changed port variable.

API credentials are bound to their exact origin. Preserve the old credential
file privately and perform a fresh interactive API login for the new origin;
do not edit its origin field or reuse `--replace` across different origins.
Never automatically restore old rotating credentials during rollback.

On 2026-12-15, this migration completed on `host-node1`. Certificate-verified
HTTPS returned 200 from the host bridge and from `host-node2` over LAN IPv4
and IPv6; the old port 8200 refused connections. Fresh API login and refresh
worked, including after a controlled manager restart. No rotation was started.
Boot startup was enabled separately afterward with explicit owner approval.

### Controller operation

The [controller design](doc/design/unified-controller.md) and
[plan](doc/plans/unified-controller.md) replace the separate guard,
monitor/timer and emergency units with one long-running `duplicati.service`.
This checkout implements the core and manual rotation, not scheduled
rotation, exchange monitoring or remote notifications. Live failure-injection
and independent restore acceptance tests remain outstanding.

The manager validates the two single-device Btrfs bind sources, backing
device UUIDs, filesystem roots, source subvolume identity and container binds.
It adopts an already matching running container without recreating it,
starts a matching stopped container, or creates a missing container using
the existing key and locally available image (`--pull never`).
Unexpected exit, container replacement or storage failure latches a durable
fault; healthy later checks and service restarts do not clear it.

Checks run every 60 seconds with a 60-second probe deadline. Separate
supervised helpers keep the CLI and watchdog responsive during Docker
commands, scans and copying. The systemd watchdog is 180 seconds;
`ExecStopPost` independently attempts a graceful stop after controller
failure. Docker stop uses `--time -1` with a 120-second command deadline:
there is no forced-container-kill fallback. A timeout does not establish
that Docker stopped the container. Faulted controllers retry stopping,
and report unconfirmed stops in journald. A failed Docker daemon or blocked
kernel can still prevent stopping writers.

### Initial installation

Use Python 3.11 or later and the existing Docker Compose, Btrfs, LUKS and
rsync prerequisites. The manager takes bind sources from resolved Compose.
Set the expected UUID and Btrfs filesystem root for each source in
`configs/compose.env` using `DUPLICATI_DATA_FILESYSTEM_UUID` and
`DUPLICATI_DATA_FILESYSTEM_ROOT` for `/data`, and
`BACKUP_REPOSITORY_FILESYSTEM_UUID` and `BACKUP_REPOSITORY_FILESYSTEM_ROOT`
for `/backup-repositories`. These settings are required by the manager;
missing or invalid values prevent startup. Review the identity settings
independently when changing a path so that a wrong filesystem cannot be
accepted.

Before installation, copy `configs/manager.json.example` to
`configs/manager.json` and set `project` to the exact Compose project name and
`settings_key` to the absolute path of the intended key. The key must be
a nonempty root-owned private regular file, with trusted parent directories
and no symlinks. The manager reads this separate configuration for lifecycle
actions, including stopping on a Compose error. It must not be changed while
the service is active; a changed project can leave the old container
unmanaged. Missing or invalid manager configuration also prevents identifying
the container to stop. Keep the existing key for an existing database; use a
separately secured new key only for a new independent database.

Also prepare the root-owned private `/etc/duplicati-backup/rotation.json`
from the [example](configs/rotation.json.example), preserving existing
enrollment, and initialize its journal/state directory **only for a new
installation**, as described under standalone rotation. Manager and rotation
project, source and data binds must agree. Configure API authentication
before requesting rotation. Existing source markers, unfinished journal
transactions or external mounts/mappers block startup for investigation.

The install helper snapshots `compose.yaml`, `configs/compose.env` and
`configs/manager.json` under
root-owned `/etc/duplicati-backup`; it does not use subsequent checkout
edits automatically. Review those files before installation: the privileged
service trusts the installed Compose configuration. The helper also installs
the Python tools under `/usr/local/lib/duplicati-backup`, one unit directly under
`/etc/systemd/system/` (no additional installed staging copies or application
directory symlinks),
reloads systemd, and refuses to overwrite an
existing installation. If installation fails partway through, inspect and
remove only the files it created before retrying. It never creates or changes
the key, enables units or starts containers.

After review and explicit host-change approval, from the deployment checkout:

```sh
sudo -A sh tools/install-systemd.sh
```

To enable the controller at boot and activate it now, obtain
approval and confirm no backup, restore or maintenance is running first:

```sh
sudo -A systemctl enable duplicati.service
sudo -A systemctl start duplicati.service
```

Do not install or activate the removed monitor/timer/emergency units.
Startup may stop an existing container if validation fails. Before enabling
boot startup, verify the external Docker networks, key, required configuration
and both mounts are available after reboot. Existing hosts must use the
reviewed cutover below rather than the initial installer.

Check status and failures with:

```sh
systemctl status duplicati.service
journalctl -u duplicati.service
sudo -A python3 /usr/local/lib/duplicati-backup/duplicati_manager.py status
```

Status includes the latest operation's disk, phase, estimated percentage,
progress text and error, the pinned container ID and expected container
state (`unknown` when faulted), and the fault reason. It is not a live Docker
query or proof of safe removal. Read-only status still requires root. The
socket is private at `/run/duplicati-backup/control.sock`; durable fault and
operation evidence is in `/var/lib/duplicati-backup/controller.json`.

### Shutdown and fault recovery

Use an approved `sudo -A systemctl stop duplicati.service` for normal shutdown.
This stops Duplicati gracefully. Interrupting rotation records a fault and
leaves recovery evidence; it does not blindly replay a journal or unmount an
uncertain disk. Never remove a disk merely because the service stopped.

After failure, inspect journald, mount identities, container state, host/disk
journals, source-operation marker and external mappings. Stop the controller
with approval before standalone recovery. Resolve source state explicitly;
use `recover-external` only for a verified external transaction. Do not delete
markers, reinitialize journals or restore old API credentials to bypass errors.
If the socket is unavailable, inspect the durable state and journald offline.

After recovery, the offline reset requires valid source/container identities,
no source marker or pending transaction, and no configured external mount or
rotation mapper. It never starts the container:

```sh
sudo -A python3 /usr/local/lib/duplicati-backup/duplicati_manager.py reset-fault
# Only after reviewing recovery and approving startup:
sudo -A systemctl start duplicati.service
```

A crash or interrupted shutdown latches on the next start even if the
previous state only said `running`. Preparation also takes the manager
ownership lock, so stop the controller before enrolling disks. Its private
`/var/lib/duplicati-backup` parent must already exist (the installer creates
it). Inspection/restore/export retain the rotation operation lock; do not
start new rotation requests while using external disks for recovery.

### Upgrading from the four-unit guard

This is a reviewed manual cutover, not an automatically executed migration.
Obtain separate host-change approval. The owner-installed controller on
`host-node1` was activated on 2026-12-15; this procedure remains applicable
to older installations.

1. Quiesce Duplicati jobs and other tools. Preserve a protected recovery copy
   of installed tools, configuration and units; record container identity,
   enrolled disks and journal continuity without displaying secrets.
2. Verify no unresolved source marker, external transaction, mount or mapper.
   Stop and disable the old guard/monitor/timer deliberately; account for the
   old service's container-stop side effect. Ensure the emergency unit is
   inactive too. Do not run both lifecycle owners.
3. If necessary, apply the historical layout migration below. Preserve keys,
   enrollment, API state and all journals. Install a compatible snapshot of
   **all** Python helpers, including `duplicati_controller.py`, and replace
   `/etc/systemd/system/duplicati.service` with the reviewed new unit. Remove
   only the three obsolete monitor/timer/emergency unit definitions and their
   obsolete enablement links. Keep the existing `guard.lock` name.
   The initial installer refuses to overwrite an existing setup.
4. Run `systemctl daemon-reload`, verify the unit and read-only identity/config
   checks, then activate only with approval. Test adoption, planned stop,
   fault handling and watchdog cleanup on disposable workloads before boot
   enablement or trusting rotation. Verify an independent Duplicati restore.
5. Keep rollback code/configuration protected. Never roll back durable
   journals or rotating API credentials blindly; newer fault/source evidence
   must be investigated before any rollback startup.

For later updates, stop the controller and coordinate all offline tools
before replacing the compatible snapshot. Never remove settings keys as
part of an update.

### Upgrading the manager layout

This historical migration preceded the unified controller. It only renamed
the old four-unit implementation; perform the controller cutover above too.
Use `duplicati_manager.py` instead of `duplicati_guard.py`. No compatibility
wrapper or old-path fallback is installed. The existing `guard.lock` is
deliberately retained to preserve cross-process exclusion during the rename.

For an older installation, obtain host-change approval and ensure all guard
units/timers are inactive and disabled and no rotation, inspection, recovery
export or manager command is running. Do not stop a running guard service
without approval: its stop action stops Duplicati.

1. Preserve a protected recovery copy of the old configuration, installed
   tools and unit definitions. Verify the destination files do not exist.
2. Move `/etc/duplicati-backup/guard/compose.yaml` to
   `/etc/duplicati-backup/compose.yaml`, and move its `configs/` directory to
   `/etc/duplicati-backup/configs/`. Rename `configs/guard.json` to
   `configs/manager.json`, preserving its contents and private permissions.
   Remove the old directory only when empty. Preserve all keys, API state,
   rotation configuration, locks and journals in place.
3. Install a reviewed compatible snapshot of all Python helpers and update
   unit commands together, using the controller cutover above for current code.
   Remove the obsolete installed `duplicati_guard.py` only after its users
   have been updated. Keep unit files only in `/etc/systemd/system/`.
   The initial installer deliberately refuses to overwrite an existing
   installation; it is not an upgrade script.
4. Run `systemctl daemon-reload` without starting/enabling units. Validate
   configuration, mount identities and container binds through read-only
   checks; do not invoke `start` or `monitor` merely as validation because
   these actions can change container state. Confirm the container identity
   and running state did not change.
5. Update recovery commands from `--guard-dir` to `--config-dir`, update any
   local path references, and create a fresh recovery-material archive in a
   separately approved export. Existing archives retain the old paths and
   must be deliberately adapted when restoring; do not restore old rotating
   API credentials automatically.

The controller is not a general disk health check: the device can fail between
checks or stay visible while reads and writes fail. A blocked kernel I/O
operation can delay monitoring. Stop attempts can fail if Docker is
unavailable; investigate failures promptly. Direct Docker/Compose starts
bypass the startup check, and Docker restart policies must remain disabled.
It does not supervise backup success or report to another machine.

## Network inventory

The owner created the shared host-local `ip-int-services-lan`
network on `host-node1`; Duplicati now uses `192.168.2.13` and
`fd8b:2ea0:efa2:6c02:200::d`. Confirm address availability,
DNS, parent interface, gateways, pools, and any existing Swarm network
conflicts before making changes. Its macvlan driver, parent and configured
subnets were inspected on `host-node1` before the PoC start.
Two MAC addresses answered for the former IPv4 address `192.168.2.9`;
the other endpoint remains unidentified. Coordinate the new addresses across
the LAN; a lack of probe responses does not prove an address is reserved.

The optional shared helper lives in a separate `docker_compose_tools`
checkout alongside this one. Copy `configs/network.env.example` to the
ignored `configs/network.env`; replace every placeholder with reviewed
host-specific values, including all local endpoint targets and occupied
addresses. The equivalent network on `host-node2` is named
`ip-int-services-lan` and uses parent `hnwvlan.2`; verify the correct name
and parent on `host-node1` rather than assuming they match.

For example, after that review, validate only:

```sh
python3 ../docker_compose_tools/tools/setup_networks.py --host-macvlan-pool \
  --config configs/network.env --network-name ip-int-services-lan \
  --parent hnwvlan.2 --validate-only
```

Validation does not inspect Docker or establish address availability.
`--dry-run` also inspects the existing network; creating or changing any host
network requires explicit approval. The two hosts' Docker IPAM instances are
independent: coordinate both pools, static endpoints and DHCP; target lists
are not reservations. In particular, account for UniFi's `.59` / `::3b`
on `host-node2` and Duplicati's `.13` / `::d` on `host-node1` in each
host's allocation policy. Never remove a shared or Swarm network to resolve
a conflict without an approved plan.

The inventory file is only for the helper; Compose does not read it. Compose
uses `DUPLICATI_NETWORK`, `DUPLICATI_IPV4` and `DUPLICATI_IPV6` from
`configs/compose.env` to attach to the existing external network. Add those
three keys to an existing host checkout's environment file; do not overwrite
local storage settings or secrets when updating it. Inspect the network and
verify that its subnets and allocations support both addresses before start.
Macvlan does not isolate a service to a VLAN by itself; firewall policy,
UI authentication and TLS still need design and testing. The host normally
cannot directly reach its own macvlan container without a separate path.

### Host-access bridge

The Compose draft also requires an externally managed Docker bridge named
`ip-int-services-host-bridge`. It keeps the existing macvlan addresses and assigns
Duplicati a separate static bridge IPv4 address. The macvlan has higher
gateway priority so it remains the intended IPv4 and IPv6 egress path.
Compose 2.33.1 or later is required. This is not a host port publication;
an internal Docker bridge is not a substitute for authentication or firewall
rules, and other containers attached to it may reach Duplicati.

On `host-node1`, the bridge was replaced on 2026-12-13 with subnet
`172.30.255.0/24`, bridge gateway `172.30.255.1` and Duplicati
`172.30.255.13`. Before another deployment, inspect all
Docker network subnets, host and VPN routes, LAN and remote site allocations,
and any existing network of this name. Do not create or adopt a conflicting
network or assume these addresses are reserved. If choosing another subnet,
adjust both the creation command and the bridge address below consistently.
The bridge is external to Compose so `docker compose down` does not remove a
potentially shared network.

For an existing deployment using `macvlan-host-bridge` on the same subnet,
Docker cannot rename the network or create the replacement with an overlapping
subnet. Review its users and a rollback plan, pause Duplicati, and obtain
approval before stopping and recreating the container and replacing the empty
old network. Preserve the existing image, mounts and settings key. A restart
may clear the pause state.

After review and explicit approval for host changes, and only if the network
does not exist, create the reviewed bridge:

```sh
docker network create --driver bridge --internal \
  --subnet 172.30.255.0/24 --gateway 172.30.255.1 ip-int-services-host-bridge
```

Inspect the resulting network's driver, internal flag, subnet, gateway and
attached containers. Set `DUPLICATI_HOST_BRIDGE_IPV4=172.30.255.13` in the
existing private `configs/compose.env`, replacing any previous value rather
than adding a duplicate; preserve all other values. Check
that the address is free and the gateway and network properties match before
starting. Recreating Duplicati interrupts it: first verify it is idle, check
the mounts and key, retain a rollback copy of the previous Compose configuration
and image, and obtain explicit approval. The optional guard uses its own
installed Compose snapshot: coordinate that snapshot and any active guard
before recreation, or it can revert the network attachment.

The container resolves `host-node1.bridge` to the bridge gateway through a
static `extra_hosts` entry. Use that name as the SSH server in backup jobs. Set
`HOST_NODE1_BRIDGE_IPV4` in `configs/compose.env` only if the gateway differs
from the default `172.30.255.1`. The entry takes effect after the container is
recreated.

After an approved recreation, verify both network attachments and the container's
IPv4/IPv6 default routes, host access to the bridge IP, LAN access over both
macvlan addresses, DNS and backup-source connectivity. A trusted HTTPS
certificate must match the name or IP used by the client. The observed
Duplicati certificate covers `backup.int.harzweg.lan` and the existing LAN
IPs, but not the bridge IP. For a connectivity test, with a separately
verified trust anchor:

```sh
curl --noproxy '*' --cacert /path/to/trusted-ca.pem \
  --connect-to backup.int.harzweg.lan:443:172.30.255.13:443 \
  https://backup.int.harzweg.lan/
```

This preserves certificate verification against `backup.int.harzweg.lan` while
connecting to the bridge. Do not use `--insecure`. The unfinished rotation
API client supports the same mapping but has not been tested against the
deployed server.
Recheck Duplicati's allowed-host settings if necessary. If verification fails,
restore the reviewed previous Compose and environment, recreate the container
using the same image and mounts, and verify LAN access. Remove the bridge only
with explicit approval after checking that no other containers use it.

Following the 2026-12-13 recreation, HTTPS returned 200 from the host over
the bridge and from a LAN peer over both IP families using the owner's public
CA; both container default routes used the macvlan. The CA was supplied
explicitly for those tests. Authenticated API status was verified later as
described below; reboot persistence and backup-source connectivity remain
untested.

### Rotation API credentials (prototype)

The [authentication plan](doc/plans/rotation-api-authentication.md) and
[design](doc/design/rotation-api-authentication.md) describe the prototype.
Its `login` command prompts for the Duplicati UI password without saving it,
and stores a refresh token and nonce instead. Duplicati rotates both whenever
the client obtains an access token. The credentials provide broad server
access: do not paste them into chat or put them in Git. On 2026-12-13 the
owner provisioned the CA and logged in on `host-node1`; two authenticated
status calls succeeded over verified HTTPS with refresh-token rotation.
Live pause/resume and the rotation workflow remain untested.

After separate approval for host writes and Duplicati authentication, use a
root-owned, mode-0700 directory whose parent path is protected. Verify the
public CA certificate's identity independently, then install a root-owned
copy there without overwriting an existing file. For example, with the
already prepared `/etc/duplicati-backup/ca` directory:

```sh
sudo -A sh -c 'set -eu; umask 077; set -C; cat "$1" > "$2"' _ \
  '/home/nodeadmin/Downloads/Firpo UG Harzweg LAN CA_crt.pem' \
  /etc/duplicati-backup/ca/duplicati-ca.pem
```

Inspect the directory and target first; do not use this command if the target
already exists. An authorized operator can then log in interactively:

```sh
sudo -A python3 tools/duplicati_rotation_api.py login \
  --url https://backup.int.harzweg.lan --connect-ip 172.30.255.13 \
  --ca-file /etc/duplicati-backup/ca/duplicati-ca.pem \
  --credentials /var/lib/duplicati-backup/api/api-credentials.json
```

The command requires a terminal and a root-owned private directory. The
credential file and its lock must remain root-owned and mode 0600 or stricter.
The CA must be a nonempty, root-owned regular PEM file, not a symlink or
group/world writable. Keep every parent directory protected from unauthorized changes.
The password is not stored, but the refresh token and nonce are sensitive.
With approval, check the API and rotate the refresh token once with:

```sh
sudo -A python3 tools/duplicati_rotation_api.py status \
  --url https://backup.int.harzweg.lan --connect-ip 172.30.255.13 \
  --ca-file /etc/duplicati-backup/ca/duplicati-ca.pem \
  --credentials /var/lib/duplicati-backup/api/api-credentials.json
```

The output reports `program_state` and whether queued/active work is absent;
it is not a comprehensive writer lock. Refresh state is serialized and
durably marked pending before each refresh. If a refresh or persistence
fails or is interrupted, the client refuses to replay the old token. Inspect
the error and re-run the login command with `--replace` for that same origin;
do not manually delete the `.pending` or `.lock` files. Refresh credentials
can also expire after inactivity or be revoked; they require re-login.
Login does not restart Duplicati, but creates a server-side token family.
Logging into the browser UI does not refresh these separate client credentials.
For example, to replace the configured credentials on `host-node1`:

```sh
sudo -A python3 tools/duplicati_rotation_api.py login --replace \
  --url https://backup.int.harzweg.lan --connect-ip 172.30.255.13 \
  --ca-file /etc/duplicati-backup/ca/duplicati-ca.pem \
  --credentials /var/lib/duplicati-backup/api/api-credentials.json
```

Supply the Duplicati UI password directly at the prompt; do not share it.
Only a successful client login replaces the token and clears the pending marker.

## SSH sources and ACL dumps

Jobs can read host paths over SFTP as the unprivileged `ssh_backup` user at
`host-node1.bridge`. SFTP does not carry POSIX ACLs, owners or xattrs, so a
root wrapper dumps them next to the data before each backup. See the
[plan](doc/plans/ssh-source-and-acl-dump.md) and
[design](doc/design/ssh-source-and-acl-dump.md).

1. Copy [configs/ssh-backup.conf.example](configs/ssh-backup.conf.example) to
   the ignored `configs/ssh-backup.conf` and review it.
2. Run [tools/setup-ssh-backup.sh](tools/setup-ssh-backup.sh). Every run is a
   dry run until `--apply`; host changes need the owner's approval. The
   credentials directory is `--credentials-dir` or
   `DUPLICATI_SSH_CREDENTIALS_ROOT` from `configs/compose.env`, and the options
   can be combined or run on different machines:
   - `--create-keys` generates separate `sftp_key` and `dump_key` pairs there
     (never overwriting existing ones).
   - `--install-on-duplicati [--ssh-host NAME] [--scan-address ADDRESS]` copies
     [tools/duplicati-pre-backup.sh](tools/duplicati-pre-backup.sh) there and
     records the SSH host key in `known_hosts` under `NAME` (default
     `host-node1.bridge`). Verify the printed fingerprint against the host.
   - `--install-on-host` runs on the SSH source host as root. It creates
     `ssh_backup` and applies the ACLs, sshd, sudoers and wrapper changes, reading
     the `.pub` files from the credentials directory (copy them there on another
     host). Then validate with `sshd -t` and reload sshd yourself. It needs `acl`
     and `attr`.
3. The credentials directory must be root-owned with mode `0700` on the
   Duplicati host; Compose mounts it read-only at `/ssh-backup-credentials`. Set
   `/ssh-backup-credentials/duplicati-pre-backup.sh` as
   `--run-script-before-required` (and a suitable `--run-script-timeout`) in
   jobs whose sources hold the dump, and `/ssh-backup-credentials/sftp_key` as
   the SFTP key file. The stock Duplicati image has no `ssh` client; use the
   derived `images_duplicati` image (set `DUPLICATI_IMAGE`), otherwise the
   script aborts the backup.
   Sources that already contain their ACLs (tar archives) or hosts without a
   dump need no script.
4. Jobs use the SSH source with the SFTP key, and the source paths as the
   directories listed in `READ_PATHS`.

Restore the files first, then as root from inside the restored directory run
`setfacl --restore=permissions.facl` and
`setfattr -h --restore=permissions.xattr`. Test on a disposable directory first.
The read ACL adds a `backup-read` entry on the source trees, including shares.
`ALLOWED_FROM` is optional: leave it empty for hosts such as `host-node2`, whose
client address is not stable, and restrict access with a firewall. The setup
script warns about entries `ssh_backup` still cannot read, which happens when
an ACL mask (for example on mode `0700` directories) hides the group entry.

## Before starting or updating

- Approve the host changes and complete the plan's storage, security and
  networking gates. The owner reports a fresh Btrfs filesystem with UUID
  `9604b754-b0da-40b7-99b2-8037bb0da367`; verify its actual device, mount
  and selected subvolume before using it. Never format it based on this
  report alone.
- Enforce the expected filesystem UUID and subvolume before every start,
  including after host or Docker restarts. `create_host_path: false` only
  checks that a directory exists; it does not verify its filesystem.
  Compose disables automatic container restarts; the optional guard must be
  installed, enabled and tested before relying on it.
- Verify the separate `/data` state filesystem and prepare both bind paths
  with reviewed permissions only on the correct filesystems. Design and test
  authentication, TLS and access restrictions for the macvlan endpoint.
  Do not publish a host port or assume the current Swarm proxy reaches it.
- Independently verify the SFTP host key, allow only approved source paths,
  and monitor missing or stale source artifacts and warning results.

For upgrades, review Duplicati and image release notes, update the version
and digest together, validate in the PoC, and preserve a recoverable copy of
configuration and keys before an approved recreation. Database compatibility
may constrain downgrades; do not rely on an unattended `latest` update.

Upstream references: [official image](https://hub.docker.com/r/duplicati/duplicati),
[remote sources](https://docs.duplicati.com/configuration-and-management/remote-sources),
and [backup configuration](https://docs.duplicati.com/getting-started/set-up-a-backup-in-the-ui).
