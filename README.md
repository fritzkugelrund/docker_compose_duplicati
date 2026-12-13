# Duplicati host-local Compose

Duplicati proof of concept on `host-node1`. Duplicati
will pull completed, application-consistent backup artifacts from remote
sources and store its repository on the host's internal backup disk.
Off-site disk rotation is separate and not implemented here.

## External rotation work in progress

The [rotation plan](doc/plans/external-disk-rotation.md) and
[design](doc/design/external-disk-rotation.md) describe the intended service.
**The rotation service, scheduling, exchange guard and automatic rollback are
not implemented. Do not rely on the preparation helper for production yet.**

The prototype [preparation helper](tools/prepare_rotation_disk.py) is separate
from the service. It requires root, an interactive terminal, an explicitly
selected whole disk, and exact path confirmation before formatting.
It creates a separate random host key and prompts for an independent LUKS
recovery passphrase, then creates a Btrfs `current` subvolume and records the
LUKS, filesystem and subvolume UUIDs in a JSON configuration. It retains the
host key if preparation fails; inspect the disk before retrying.
Formatting destroys all data and the partition table on the entire disk.

### External disk layout

The helper encrypts an **entire dedicated disk**, without a partition table:

```text
External disk / LUKS2 container          (e.g. /dev/sdX; LUKS UUID)
└── Unlocked device-mapper device
    └── Btrfs filesystem                (filesystem UUID)
        └── Top-level subvolume         (ID 5, created with the filesystem)
            └── current                 (Btrfs subvolume with its own UUID)
```

The helper formats the selected whole disk as LUKS2, creates the Btrfs
filesystem **inside the unlocked container**, and creates `current` under
its top-level subvolume. `current` is a Btrfs subvolume, **not another
partition**; it is intended to hold the external Duplicati repository. The
helper mounts the filesystem temporarily to create the subvolume, then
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

The eventual host prerequisites include Python 3, systemd, Docker Compose,
`cryptsetup`, `btrfs-progs`, `rsync`, and `util-linux` (`lsblk`, `blkid`,
`mount` and `umount`). Host keys and recovery passphrases must be protected
and backed up separately off-site. The example
[rotation configuration](configs/rotation.json.example) is only a starting
point, not an installed or functional service configuration. Installation,
scheduling and activation instructions will follow once the service and its
failure recovery have been implemented and tested.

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

- `/etc/duplicati-guard/keys/`: all per-disk rotation host-key files.
- `/etc/duplicati-guard/configs/rotation.json`: disk UUIDs and configuration.
- `/etc/duplicati-guard/compose.yaml` and
  `/etc/duplicati-guard/configs/compose.env`: installed Compose snapshot.
- `/etc/duplicati-poc-settings.key`: the current PoC settings encryption key.

The rotation configuration and key directory are not installed automatically
yet, so create them only as part of a reviewed setup. If their locations or
the settings key name change, provide `--key-dir`, `--rotation-config`,
`--guard-dir` and/or `--settings-key` as appropriate; see `--help`.
All paths must be absolute, contain no symbolic links, and inputs cannot
cross filesystem boundaries. Stop changes to these files during the export.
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
  repository bind mount and external macvlan attachment.
- [configs/compose.env.example](configs/compose.env.example): non-secret PoC
  configuration template. The local `configs/compose.env` is ignored by Git.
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
of storage or the external network, connectivity, credentials or application
behavior. No host port or UI proxy is configured. The macvlan attachment
exposes the container's listening services directly on the LAN addresses;
access restrictions, authentication and TLS must be verified before use.

## Current PoC

On 2026-12-06 the owner approved starting the PoC and temporary HTTP UI
exposure. Container `duplicati-poc-duplicati-1` was started from deployment
revision `4791774`. After an IPv4 address conflict was discovered, the owner
approved recreating it with the addresses below. HTTP returned 200 from
`host-node2` at `http://192.168.2.13:8200/` and
`http://[fd8b:2ea0:efa2:6c02:200::d]:8200/` at that time. After the
2026-12-12 recreation, HTTPS returned 200 at those addresses; the test did
not validate the certificate, login or network isolation.

A newly generated settings-encryption key is stored on `host-node1` at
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
  printf "%s\n" "$key" > /etc/duplicati-poc-settings.key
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
  test -s /etc/duplicati-poc-settings.key || {
    echo "Settings key missing or empty; do not start Duplicati" >&2
    exit 1
  }
  DUPLICATI_SETTINGS_ENCRYPTION_KEY=$(cat /etc/duplicati-poc-settings.key)
  export DUPLICATI_SETTINGS_ENCRYPTION_KEY
  docker compose --env-file configs/compose.env up -d duplicati
'
```

Compose may recreate the container if its configuration or image changed.
The key is supplied as a container environment variable and remains visible
to privileged Docker users.

## Optional systemd storage guard

The [guard design](doc/design/systemd-storage-guard.md) and
[plan](doc/plans/systemd-storage-guard.md) describe the PoC's startup guard
and 60-second monitor. They check the two paths and single-device Btrfs
filesystems documented above, probe the backing device UUIDs read-only,
and verify the running container's bind mounts and restart policy. A failed
check attempts to stop Duplicati, including any running backup or restore.
Failures are recorded in systemd and the journal; no remote alert is sent.

The guard takes the bind sources from the resolved Compose configuration.
Set the expected UUID and Btrfs filesystem root for each source in
`configs/compose.env` using `DUPLICATI_DATA_FILESYSTEM_UUID` and
`DUPLICATI_DATA_FILESYSTEM_ROOT` for `/data`, and
`BACKUP_REPOSITORY_FILESYSTEM_UUID` and `BACKUP_REPOSITORY_FILESYSTEM_ROOT`
for `/backup-repositories`. These settings are required by the guard;
missing or invalid values prevent startup. Review the identity settings
independently when changing a path so that a wrong filesystem cannot be
accepted. The Compose project name and key location remain specific to the
PoC and require a reviewed code update to change.

The install helper snapshots `compose.yaml` and `configs/compose.env` under
root-owned `/etc/duplicati-guard`; it does not use subsequent checkout
edits automatically. Review those files before installation: the privileged
service trusts the installed Compose configuration. The helper also installs
the guard and units under `/etc`, reloads systemd, and refuses to overwrite an
existing installation. If installation fails partway through, inspect and
remove only the files it created before retrying. It never creates or changes
the key, enables units or starts containers.

After review and explicit host-change approval, from the deployment checkout:

```sh
sudo sh tools/install-systemd.sh
```

To enable startup and monitoring at boot, then activate them now, obtain
approval and confirm no backup, restore or maintenance is running first:

```sh
sudo systemctl enable duplicati.service duplicati-monitor.timer
sudo systemctl start duplicati-monitor.timer
sudo systemctl start duplicati.service
```

Activating the timer can immediately stop a running PoC if a check fails.
Starting the guarded service recreates the container and requires the image
already to be available locally (`--pull never`). It uses the existing key.
Before enabling boot startup, verify that the external Docker network exists
and the key and both mounts are available after a reboot.

Check status and failures with:

```sh
systemctl status duplicati.service duplicati-monitor.timer \
  duplicati-monitor.service duplicati-emergency.service
journalctl -u duplicati.service -u duplicati-monitor.service \
  -u duplicati-emergency.service
```

After a failure, inspect the journal and storage, correct the cause and
verify both mount identities before an approved
`sudo systemctl restart duplicati.service`. A healthy later check does
not automatically restart Duplicati. For an update, stop and disable the
units with approval, review and remove the installed snapshot and four units,
run `systemctl daemon-reload`, then reinstall and re-enable deliberately.
Never remove the settings key as part of this procedure.

The guard is not a general disk health check: the device can fail between
checks or stay visible while reads and writes fail. A blocked kernel I/O
operation can delay monitoring. Stop attempts can fail if Docker is
unavailable; investigate failures promptly. Direct Docker/Compose starts
bypass the startup check, and Docker restart policies must remain disabled.
The monitor does not supervise backup success or report to another machine.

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
