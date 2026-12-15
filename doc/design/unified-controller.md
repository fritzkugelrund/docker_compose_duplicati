# Unified Duplicati controller

Status: core and manual rotation implemented; controller activated on
`host-node1` on 2026-12-15, with boot startup subsequently enabled. Local tests and
successful startup do not replace the live acceptance gates in the plan.
See the [plan](../plans/unified-controller.md),
[predecessor guard](systemd-storage-guard.md) and
[rotation design](external-disk-rotation.md).

## Accepted direction

- One controller owns normal Duplicati startup, shutdown and rotation
  lifecycle transitions. A single codebase can retain small internal modules;
  "unified" does not require one large Python file.
- Installed unit definitions live only in `/etc/systemd/system/`.
  Repository `configs/` files remain deployment sources. Do not keep
  permanent unit-staging or service-directory copies or link units into
  private application configuration directories. Normal systemd enablement
  symlinks are not duplicate unit definitions.
- Keep configuration and keys in `/etc/duplicati-backup`, installed tools
  in `/usr/local/lib/duplicati-backup`, and durable operational state in
  `/var/lib/duplicati-backup`. Checkout changes do not update installed code.
- The entry point is named `duplicati_manager.py`. Compose and `configs/`
  reside directly below `/etc/duplicati-backup`, with project/key selection
  in `configs/manager.json`.
- The owner-installed controller is active on `host-node1`; the predecessor
  guard must remain inactive. Standalone manual rotation still requires inactive,
  disabled guards; managed requests use the new controller. Never run both.

## Runtime layout

| Component | Role |
| --- | --- |
| `duplicati.service` | Long-running controller, guarded startup, monitoring and lifecycle coordination |
| Local CLI | Query status, request manual rotation and reset faults offline |
| Deferred rotation timer/exchange monitor | Future requests only; never manipulate Docker or mount disks themselves |
| Failure-cleanup helper | Bounded independent stop attempt if the controller fails; not another normal lifecycle owner |

The core replaces the monitor service/timer and separate emergency service
with one notify/watchdog service and independent failure cleanup. Keep Docker's
restart policy `no`. A controller restart must inspect durable evidence
before adopting or starting a container, never force-recreate it blindly.
Explicit image upgrades remain separate, reviewed operations.

Use a root-only Unix socket under `/run/duplicati-backup/` for local requests.
Requests should return accepted/rejected status and an operation identifier;
acceptance is not completion. Status must expose the current phase,
expected container state, fault reason, disk identity and copy progress
without secrets. Durable fault, source-marker and journal evidence must also
be inspected offline after failure. Do not accept arbitrary shell commands
or caller-supplied privileged paths. No network API is needed.

## Lifecycle and concurrency

The normal sequence is:

```text
validate/adopt or start -> running and monitored
  -> rotation preflight -> pause and verify idle -> graceful stop
  -> verify and snapshot -> verify and restart -> copy snapshot
  -> flush/commit/cleanup -> running and monitored
```

Track container state separately from rotation phase: during copying,
Duplicati is normally already running again. A missing container is expected
only in an explicitly owned stop/snapshot window. An unexpected exit is a
visible fault, not a successful monitor check.

Preserve the rotation operation lock across the full rotation/recovery run.
Use one controller-owned lifecycle arbiter for normal start/stop/restart
decisions. The controller owns `guard.lock` for its lifetime; its worker
holds the operation lock across rotation and requests lifecycle actions
over an inherited channel. Never hold
a lock while waiting for a worker that needs it to finish. The controller
must remain responsive to monitoring and status during a long scan,
copy or Docker operation, using supervised workers and bounded commands.

Persist source-operation intent before side effects. Keep host and disk
journals and their existing transaction identities; do not replace them
with in-memory controller status. Existing unresolved markers, unknown
container identity or mount changes require recovery investigation.
Do not automatically resume a pause that this operation cannot prove it owns.

## Monitoring and failure priority

Storage checks continue during estimation and copying. Preserve the source
and data mount, backing-device and subvolume checks, and validate external
identity before destructive operations. Periodic monitoring is not proof
that a mount cannot change between checks.

A storage fault latches a no-restart condition before attempting to stop
writers and cancel affected workers. Recheck that condition immediately
before every restart. External-disk failure alone must not unnecessarily
stop healthy internal backups. Report failed rollback/unmount explicitly;
never report safe removal while I/O or mappings remain unresolved.

The daemon must not be its own only failure safeguard. The systemd
integration uses readiness/watchdog notification and `ExecStopPost=` running
an independent bounded cleanup helper. That helper must not depend on the
controller socket, request a stop of its own unit, or block on a lock held by
the failed controller. Use `$SERVICE_RESULT` to distinguish failure cleanup
from ordinary shutdown. Test failed startup, watchdog timeout, SIGKILL and
normal stop separately. `OnFailure=` accepts unit names, not executable paths.

Supervise worker process groups so killing the controller cannot leave rsync
or lifecycle commands running unnoticed. Cleanup must not blindly unmount a
disk or replay a journal when worker state is unknown. A systemd timeout or
failed Docker connection cannot guarantee the container stopped.

## Deferred scheduling and exchange requirements

Scheduled requests use the same path as manual requests and recheck
eligibility at execution time. Skip missed schedules and do not trigger
rotation just because a disk was inserted. Busy or paused Duplicati and an
already active operation produce an explicit skipped/rejected result, not
an unbounded queue or forced interruption.

Never choose arbitrarily among multiple eligible disks. Preserve enrollment,
per-disk exchange holds, no-format/no-enrollment rules and root-mirror
deletion acknowledgement. Scheduling needs an explicitly reviewed persistent
policy; it must not simply inject the manual `--disposable` confirmation.
Exchange ready requires a completed operation, unmount and mapper close.
Clear a hold only on positively observed removal, not an enumeration error.

Inspection, restore and recovery-material export must continue to respect
the shared operation lock. Preparation remains a separate destructive,
interactively confirmed tool. Controller ownership must prevent competing
operations from being launched through legacy commands.

## Core implementation decisions (2026-12-15)

The owner selected the core controller first, with manual rotation and local
status. Scheduling, exchange monitoring and off-host notifications remain
separate work. Storage checks run every 60 seconds with a 60-second probe
deadline; the systemd watchdog budget is 180 seconds. Graceful Docker stop
commands have a 120-second deadline and use `--time -1`: terminating a hung
Docker client does not force-kill Duplicati or establish that it stopped.
Unexpected exits and uncertain source transitions latch a durable fault.
Recovery requires stopping the service, inspecting/recovering storage and
journals, then explicitly resetting the fault offline.
While a bounded probe or stop is pending, an independent event-loop heartbeat
continues every 15 seconds. It stops if the monitoring task exits. A blocked
event loop or dead monitor therefore cannot keep the watchdog satisfied.
No automatic controller or container restart is configured.

The controller holds the existing `guard.lock` for its lifetime. Rotation
runs in a supervised process group, holds the existing operation lock, and
requests source stop/restart through a private inherited socket. Only the
controller performs those lifecycle commands. A latched fault or shutdown
rejects further lifecycle requests. The main event loop stays responsive
while separate bounded processes probe storage or run Docker commands.
Systemd kills the entire service control group on failure before independent
`ExecStopPost` cleanup; the cleanup helper never waits for the controller
socket or its lifecycle lock. Aborted workers leave recovery evidence.
Preparation takes the ownership lock too and is offline-only. Inspection,
restore and recovery export continue using the shared operation lock.

The root-only CLI offers `status`, `rotate`, and offline `reset-fault`;
`systemctl stop` is the normal shutdown interface. Rotation requests require
an explicit enrolled disk UUID, disposable-media acknowledgement and root
mirror acknowledgement where applicable. Acceptance returns an operation
ID, not success; `--wait` follows it to completion. Busy/paused Duplicati is
reported as a skipped operation without queuing a retry.

## Cutover and later decisions

Before later scheduling/notification work, agree on:

- Notification destination for faults; journald and local status alone do
  not provide off-host alerting.
- Schedule, disk-selection policy and external command names/schema.

Deploy one compatible installed tool snapshot. The manager-layout migration
updates the previously outdated rotation helpers as a compatible set; future
deployments must likewise verify installed versions against configuration.
During approved cutover, quiesce jobs, verify no unresolved transaction,
stop the old monitor/guard deliberately, and account for their container-stop
side effects. Remove obsolete units only after replacement failure handling
is validated, reload systemd, then activate only with explicit approval.
Retain an independently protected recovery copy; rollback must not replay
stale journals or old rotating API credentials.
