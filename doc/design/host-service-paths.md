# Host service and recovery paths

Status: **implementation in progress; deployment requires a reviewed cutover**. The
[implementation plan](../plans/host-service-paths.md) covers consolidation and
migration. Existing host paths remain in force until that work is deployed.

On `host-node1` the obsolete PoC installation was removed with
owner approval on 2026-12-14; retained keys remain in the current private
directory. The rotation configuration targets the new container. The manager
rename and compatible helper snapshot were deployed on 2026-12-15 without
starting or enabling units or restarting the container.
Later on 2026-12-15, the owner-installed
[unified controller](unified-controller.md) was activated after an approved
fault reset and read-only recovery checks. It started the existing stopped
container without recreation; boot startup was subsequently enabled with
separate owner approval. Managed
requests now coordinate rotation; standalone rotation still requires
inactive, disabled guards and a stopped controller.

Installed unit definitions live only in `/etc/systemd/system/`; repository
sources remain in `configs/`. On 2026-12-15 the redundant
`/etc/duplicati-backup/unit-staging/` copies were verified identical to the
loaded units and removed without changing unit behavior or activation.

## Decision and scope

### HTTPS endpoint

Use `https://backup.int.harzweg.lan/` on native HTTPS port 443 after initial
certificate setup. The dedicated container addresses avoid host port
conflicts. `DUPLICATI_WEBSERVICE_PORT` in `configs/compose.env` maps to the
container's `DUPLICATI__WEBSERVICE_PORT`, defaulting to 8200 for initial HTTP
setup. Activate HTTPS through the UI, verify it on 8200, then explicitly set
the variable to 443 and recreate the container; this is not Docker port forwarding.
Reuse the existing hostname certificate and CA; the port setting itself does
not enable TLS, so new installations must configure HTTPS separately.
A future reverse proxy can
preserve the same browser URL but is not needed just to hide a port number.

The rotation API's `api.url` must be updated separately in `rotation.json`:
use explicit `:8200` while HTTPS still listens there, or the portless HTTPS
origin on 443. Keep the existing host-bridge connection address.
Origin-bound API credentials must be
established by a fresh interactive login when migrating from port 8200;
do not bypass the binding by editing their origin field.

The owner selected `/etc/duplicati-backup` for host configuration and keys,
`/usr/local/lib/duplicati-backup` for installed service tools, and
`/var/lib/duplicati-backup` for changing operational state. These paths cover
the host-side guard, manual rotation and recovery-material tooling. The
proposed tree is:

```text
/etc/duplicati-backup/                       root:root 0700
  compose.yaml                               installed Compose snapshot
  configs/compose.env                        host-specific Compose settings
  configs/manager.json                       project and settings-key path
  rotation.json                              disk, source and API configuration
  ca/duplicati-ca.pem                        API trust anchor
  private/
    duplicati-settings.key                   Duplicati settings encryption key
    rotation/rotation-<id>.key               one LUKS host key per enrolled disk
    sources/                                 host-side source credentials, if used

/usr/local/lib/duplicati-backup/             root-owned installed tool snapshot
  duplicati_manager.py
  duplicati_controller.py                    controller runtime and IPC
  rotation_manual.py                         and its imported helper modules
  inspect_rotation_disk.py
  prepare_rotation_disk.py
  backup_recovery_material.py
  duplicati_rotation_api.py

/var/lib/duplicati-backup/                  root:root 0700
  guard.lock                                 retained cross-process lock name
  controller.json                            durable controller/fault evidence
  controller.json.lock
  rotation/rotation.json                     rotation journal, not configuration
  rotation/operation.lock
  rotation/source-operation.json             during an operation or if unresolved
  api/api-credentials.json                   rotating refresh token and nonce
  api/api-credentials.json.lock
  api/api-credentials.json.pending           during refresh or if it is uncertain

/run/duplicati-backup/                       root:root 0700, systemd runtime
  control.sock                               root-only manager requests, 0600
```

The paths under `sources/` are reserved for host-side credentials when
needed, not a claim that such credentials already exist. Inventory them
before migration; do not silently move or duplicate container-managed
credentials. Keep required systemd unit files in `/etc/systemd/system/`.
The new controller uses only `duplicati.service`; the old monitor service,
timer and emergency service are retired during approved cutover.
Tools are run via Python at their installed paths;
no new command aliases are required.

The owner selected `duplicati_manager.py` and the flattened Compose/config
layout on 2026-12-15. The old `guard/` directory and `duplicati_guard.py`
entry point are no longer installed. The `guard.lock` name is retained so
the rename does not introduce competing locks. See the
[README migration procedure](../../README.md#upgrading-the-manager-layout).
Recovery export uses `--config-dir`, defaulting to `/etc/duplicati-backup`;
it requires `configs/manager.json`, with no silent legacy fallback.

Use root-owned directories, private directories mode `0700`, and secret or
host-specific configuration files mode `0600`. The CA is public but must be
root-owned and protected against modification; the private parent still
restricts access. Installed code and its parents must be root-owned and not
group/world writable. File paths and all parents used by privileged services
must reject unexpected symlinks and unsafe ownership. Do not write secrets
into the repository, service unit environment files, command arguments or
logs. The settings key is still supplied to the Duplicati container as an
environment variable and is visible to privileged Docker users.

For the new empty Duplicati instance on `host-node1`, the owner chose a new
settings key at `private/duplicati-settings.key`. Preserve the existing PoC
key separately at `private/duplicati-poc-settings.key` and include it in
recovery material while the PoC state may be needed. Do not substitute the
new key for the old one when restoring the PoC database.

The installed tools form a reviewed snapshot, including all imported Python
modules, independent of the development checkout. A guarded update installs
the code, Compose snapshot and unit paths consistently; it must not replace
running code in place without coordinating the service. Configuration is
the authoritative location for the guard project and settings-key path and
for per-disk keys and API paths; validate these references against the
intended deployment. The preparation, inspection, rotation, guard and
recovery tools must share these defaults, with any explicit overrides
documented. No silent fallback to an old location.

The Duplicati application's persistent `/data` bind and internal backup
repository remain under their configured `/data` filesystems; they are not
relocated by this path consolidation. The existing external rotation mount
is configured separately (currently `/data/backup-storage/external`).

Use `/mnt/duplicati-recovery` as the conventional **mount point**, not an
archive destination on the host's root filesystem. The recovery exporter
must still require an explicit exact mount point and filesystem UUID and
independently verify that it is the intended separate physical device, not
the appliance or a rotation disk. It must not create, mount, format or
automount the recovery device. The mount point is only a convention and may
be overridden explicitly.

LUKS recovery passphrases, Duplicati backup passphrases and the independent
archive passphrase must remain separately recoverable; they are not
interchangeable with the settings key.

## Recovery material

The recovery export must explicitly include the active configuration,
installed Compose snapshot, guard configuration, TLS trust anchor,
**existing Duplicati settings key**, and all enrolled disk host keys.
Inventory other host-side source credentials and trust data and include
them where required. Missing required material must fail explicitly; do
not assume that exporting a directory automatically includes every secret
or that an archive contains the Duplicati database and jobs.

Back up Duplicati state and job configurations consistently, along with job
encryption passphrases and any source credentials, by reviewed procedures.
A settings key alone does not recreate jobs. Keep encrypted recovery
material and its passphrase independently accessible and test a restore on
a separate system.
Include a retained PoC settings key explicitly with `--include` when it is
needed; the automatic settings-key input is the one selected by the guard.

The journal is recovery evidence and should be backed up while rotation is
idle, using the operation lock to obtain a coherent copy. An old journal can
be stale relative to any disk; never automatically trust or replay it after
a disaster. Inspect every disk, any unfinished transaction and any
source-operation marker before resuming rotation. Do not initialize a new
journal as an automatic missing-file fallback.

The API credential file rotates on use. A backup can become stale as soon as
the next refresh occurs; restoring it may cause a failed refresh or token
family revocation. Treat it and its pending marker as mutable state, not as a
reliable disaster-recovery credential. Do not automatically restore an old
token or delete a pending marker; use the existing interactive re-login
procedure after a disaster or ambiguous refresh. The recovery plan must
document this behavior explicitly.

## Existing installations and migration

The earlier installation used `/etc/duplicati-guard`,
`/etc/duplicati-backup-rotation`, `/etc/duplicati-poc-settings.key` and
`/var/lib/duplicati-backup-rotation`. The installed guard snapshot and its
systemd units also contain absolute paths, so the complete installation must
be migrated together.

Before any host change, inspect the actual installation, service state,
configuration references, mounted disks, journal, source-operation marker
and refresh pending state without displaying secrets. Record a protected,
independently recoverable backup and obtain explicit owner approval.

Quiesce and stop the guard, monitor and all rotation/API users before
switching paths or lock locations. Stopping the current guard service also
stops its Duplicati container; obtain explicit approval before doing so or
otherwise stopping or recreating Duplicati. Preserve existing key bytes and
enrolled UUIDs; never regenerate a key or initialize a journal during
migration. Copy protected material with correct permissions, verify
contents without displaying secrets, and update all references and service
units as one reviewed cutover. Retain the old protected installation for
rollback until the new configuration and recovery archive have been
validated; retire old copies only with approval. Do not run old and new
guards concurrently or change the configured project while either is active.

After an approved cutover, validate mount identities, matching project,
settings-key access, journal continuity, disk enrollment, API re-login if
needed, unit paths and guard failure handling before enabling services.
An independent restore test remains necessary. Standalone rotation still requires inactive, disabled guards and a stopped
controller. New managed requests coordinate rotation through the running
controller; changing installation paths alone does not add that behavior.
