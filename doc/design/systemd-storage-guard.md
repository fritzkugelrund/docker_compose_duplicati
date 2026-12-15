# Systemd storage guard

The [plan](../plans/systemd-storage-guard.md) covers a host-local PoC guard,
not a general disk health or backup monitoring system.

This is the historical predecessor. The
[unified controller](unified-controller.md) is implemented in this checkout
and replaces the independent units with one notify/watchdog service and
failure cleanup. It was activated on `host-node1` on 2026-12-15; boot startup
was subsequently enabled. The description below records the old four-unit behavior,
not current installation instructions. Unit definitions are installed
directly in `/etc/systemd/system/`, with source versions in repository
`configs/` and no additional installed staging copies.
The current entry point is `duplicati_manager.py`; its Compose snapshot and
`configs/manager.json` live directly below `/etc/duplicati-backup`. The
manager-layout rename alone did not implement the long-running controller.

The [configuration plan](../plans/configurable-guard-and-root-source.md)
adds a separate installed guard configuration for the Compose project and
settings-key path. The project is used for stop and emergency operations
even if Compose configuration cannot be parsed. It must match the resolved
Compose project. Do not edit the installed guard configuration while the
service or monitor is active: changing its project could leave the previous
container unmanaged. If that configuration is missing or damaged, stop
operations cannot safely identify a project and report an error.

- A root-run systemd startup service gets the two bind sources from the
  resolved Compose configuration. The matching expected filesystem UUIDs
  and filesystem roots come from the installed `configs/compose.env`
  snapshot. It validates those identities and Btrfs type and probes the
  backing device's UUID before starting Duplicati with its existing key.
  Missing or malformed identity settings fail closed. This PoC uses one
  device per filesystem; multi-device Btrfs needs a different, reviewed
  check. Docker automatic restarts remain disabled.
- An independent systemd timer checks every 60 seconds. If validation or a
  mount check fails, the monitor attempts to stop the PoC container and exits
  with an error so the failure is recorded in systemd and the journal. A
  separate `OnFailure` unit also attempts a stop if startup or monitoring
  exits unsuccessfully or times out. These attempts cannot guarantee a stop
  if Docker or systemd is unavailable. The guard does not send an off-host
  notification or automatically restart the container when storage returns.
- The installer makes a root-owned deployment snapshot and installs the
  guard and units. It does not enable or start services. Changes to the
  checkout do not affect the installed snapshot until it is deliberately
  updated; root must review the Compose files before installing them.
- The guard verifies that the installed Compose configuration has one bind
  for each protected container target and checks the actual running
  container's bind sources against it. A changed path with an older running
  container fails the check. A shared lock serializes guard startup and
  monitor runs.

The timer is periodic, not instantaneous. Mount identity and a superblock
read do not guarantee I/O health, and a disk can fail between the check and
container startup.
Direct Docker or Compose starts bypass the guard; a privileged Docker user
can also disable or bypass it. Do not claim protection against those cases.
Use monitoring and tested recovery procedures in addition to this guard.
