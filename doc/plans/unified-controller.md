# Unified Duplicati controller

Status: core/manual controller implemented and locally tested; activated on
`host-node1` on 2026-12-15, with boot startup subsequently enabled.
Scheduling, exchange monitoring and remote notifications are deferred.

## Goal and feasibility

Replace independent container lifecycle owners with one controller responsible
for guarded startup, storage monitoring and rotation coordination. Python,
systemd, a local Unix socket and the existing Btrfs/LUKS/rsync helpers provide
the necessary building blocks. The existing journal and source marker provide
recovery evidence, not a complete controller state machine.

The owner approved this direction and a single installed unit location.
See the [design](../design/unified-controller.md) for accepted boundaries,
the architecture, approved timing/failure policy and remaining decisions.

## Repository implementation result

- One notify/watchdog `duplicati.service`; obsolete monitor, timer and
  emergency source units removed. Independent `ExecStopPost` cleanup remains.
- `duplicati_manager.py` delegates to `duplicati_controller.py`, retaining
  shared storage validators. Guarded adoption/start, continuous checks,
  durable faults, bounded graceful stop and offline fault reset are implemented.
- Root-only local IPC accepts one explicit enrolled-disk rotation at a time,
  with operation IDs, status and optional waiting/progress. Managed workers
  retain source/external journals and delegate container transitions to the
  controller. Standalone exclusion remains; preparation is offline-only.
- README documents initial installation, approved manual cutover and recovery.
  Local tests exercise requests, process/socket communication, deadlines,
  lifecycle races, faults and shutdown. Real Docker/Btrfs/LUKS and systemd
  failure-injection tests below remain acceptance gates, not claimed results.

Local validation: 180 helper tests passed, including real supervised Python
processes, private socket communication, timeout reaping and worker cancellation.
Installer shell syntax, offline `systemd-analyze verify`, CLI help and
`git diff --check` passed. Pylance reports no diagnostics in the changed
runtime modules checked. Python 3.11 syntax compatibility was checked;
full service/device failure and recovery acceptance remains outstanding.

## Initial controller activation (2026-12-15)

The owner installed the new helper/unit snapshot. A direct `serve` invocation
reported an existing generic failure-cleanup fault. Before changing the host,
read-only checks confirmed matching manager/rotation settings, source and
data mount/device identities, source subvolume identity, container
identity/binds/restart policy, no source marker, no pending external
transaction, no rotation mapper or source snapshot, and an empty unmounted
external path. No earlier systemd execution/journal entry established the
original fault trigger.

With explicit owner approval, `reset-fault` cleared the latch and
`systemctl start duplicati.service` activated the controller. Status reported
`running`, no fault, and the same existing container ID running without
recreation. Systemd reported an active service and watchdog notifications.
Boot startup was not enabled, no rotation was requested, and live failure
injection/restore acceptance remains outstanding.

## Approved HTTPS endpoint maintenance (2026-12-15)

The owner requested HTTPS on port 443 and approved updating the installed
manager configuration and recreating the container. This is feasible because
Duplicati has dedicated network addresses, its official image supports
`DUPLICATI__WEBSERVICE_PORT`, and the existing certificate already covers
`backup.int.harzweg.lan`. Port 443 was checked unused on the host-access
address. No proxy or host port publication is needed.

Preserve the current image ID, settings key, data/repository binds, enrolled
disks and journals. Check idle state, stop the controller gracefully, retain
private configuration/credential rollback evidence, change the Compose
listener and API origin, and remove only the verified stopped container
without deleting volumes. Let the manager create its replacement and pin
the new identity. Verify trusted HTTPS on 443, closure of 8200, controller
health and a fresh authenticated API status. Boot enablement stays unchanged.

The API origin changes, so preserve old credentials privately and require a
fresh interactive login for the portless URL. The owner accepted this
additional login. Do not rewrite token origin bindings or automatically
restore old rotating credentials.

The first controlled stop exposed a real shutdown bug on Python 3.14:
closing the asyncio Unix server already removes its socket, so a second
unconditional unlink raised `FileNotFoundError` and caused failure cleanup
to latch a fault. The container stopped cleanly, and maintenance aborted
before changing configuration. A regression using a real Unix socket
reproduced the error; cleanup now uses `unlink(missing_ok=True)`. The fix was
tested and installed before resetting this diagnosed maintenance fault.

Result: the manager recreated the container with the same image, key and
data/repository binds, listening on 443. Certificate-verified HTTPS returned
200 through the host bridge, normal LAN IPv4 DNS and the dedicated LAN IPv6
address. Port 8200 refused connections. Fresh interactive API login and
repeated token refresh succeeded. A final controlled stop/start verified
clean shutdown without a fault, unchanged replacement container identity,
and working HTTPS/API credentials after restart. The 59 targeted controller,
manager and API tests passed. Boot startup was left disabled during this
maintenance; no rotation ran.

Protected configuration/old-origin credential evidence is retained under
`/var/lib/duplicati-backup/https443-before-20261215T140708Z`; the pre-fix
controller was retained in the earlier `https443-before-20261215T140155Z`
snapshot. These are investigation/rollback evidence, not instructions to
replay stale credentials or restore the socket cleanup bug.

## Boot startup enablement (2026-12-15)

With explicit owner approval, `systemctl enable duplicati.service` enabled
startup through `multi-user.target`. Verification reported `enabled` and
`active/running`, with the same manager PID, container ID and container start
time before and after. No service restart, container recreation or reboot was
performed; an actual reboot remains a separate acceptance test.

## Work and acceptance gates

1. Standardize installed unit files in `/etc/systemd/system/`. Compare staged
   copies before removing them; preserve repository sources and do not change
   enabled state, running containers or unit behavior.
2. Review the controller state machine, local command interface, failure
   handling and shutdown policy before implementation. Define the durable
   evidence required for each lifecycle transition.
   As preparatory work, rename the current entry point to
   `duplicati_manager.py` and flatten installed Compose/configuration paths
   into `/etc/duplicati-backup`, including `configs/manager.json`. Update
   unit commands, imports, recovery inventory, installer and tests together.
   Preserve existing locking and lifecycle behavior; migrate the host only
   with approval and without restarting or enabling services.
3. Extract reusable validation and copy operations without duplicating
   container ownership. Keep standalone preparation and inspection tools;
   coordinate their conflicting operations with the controller and existing
   operation lock.
4. Implement and test guarded startup, periodic monitoring, manual requests
   and source snapshot coordination before adding scheduling and exchange
   monitoring. Do not silently relax the current guard/rotation exclusion.
5. Test busy jobs, duplicate requests, unexpected container exit/recreation,
   storage failure in every phase, emergency-stop priority, command timeout,
   controller crash/hang, worker survival, host reboot, token uncertainty,
   disk ambiguity, rollback failure and incomplete unmount. Confirm a
   representative independent Duplicati restore on disposable media.
6. Supply a reviewed upgrade/cutover procedure with compatible tool snapshots,
   preserved keys and journals, explicit rollback limits, and operator status.
   Host installation, service activation and real rotation require separate
   approval. Do not use the initial-install helper to overwrite a live setup.

## Unit-location result

On 2026-12-15, the four files in
`/etc/duplicati-backup/unit-staging/` on `host-node1` were verified as
root-owned regular files identical to the loaded units in
`/etc/systemd/system/`. Only those redundant copies and their empty directory
were removed. The existing installer already targets the chosen location.
No unit definitions, enablement or container lifecycle were changed.

The subsequent owner-approved manager-layout migration moved Compose/configs
to `/etc/duplicati-backup`, renamed the project/key configuration to
`configs/manager.json`, installed `duplicati_manager.py` and compatible
helpers, and updated unit command paths. Read-only manager, source/container
and recovery-inventory checks passed. Configuration contents, keys, journals,
container identity and start time were unchanged; units stayed inactive.
A root-only rollback archive was retained on the host. This is preparatory
work, not deployment of the unified controller.
