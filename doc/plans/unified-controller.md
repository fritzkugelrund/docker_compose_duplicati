# Unified Duplicati controller

Status: core/manual controller implemented and locally tested; not deployed.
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
runtime modules checked. Python 3.11 syntax compatibility was checked; target
host runtime behavior and service/device acceptance remain unverified.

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
