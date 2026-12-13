# Duplicati storage guard plan

## Goal and feasibility

Guard the host-local PoC against starting with the wrong filesystems and
stop it when a periodic check detects a missing or unexpected mount. Linux
`findmnt`, Docker Compose and systemd are available on `host-node1`; a
root-run guard and timer are technically feasible. They cannot guarantee
that a still-mounted disk is healthy or prevent all races.

## Implementation and validation

1. Record the [guard design](../design/systemd-storage-guard.md), including
   the trusted deployment boundary and limitations.
2. Provide an installation helper, startup service, timer and monitoring
   service. The helper installs but does not enable or start them.
3. Test matching and mismatched mount identities, fail-closed startup,
   configured paths and UUIDs, stopping on check failure, configuration drift
   and command failures without touching real containers or mounts. Verify
   systemd units.
4. Document installation, activation, monitoring, recovery, upgrade and
   bypass limitations. Host installation or service changes require separate
   owner approval.
