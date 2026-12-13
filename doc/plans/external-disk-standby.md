# External disk standby plan

## Goal and feasibility

Set a five-minute idle standby timeout on explicitly selected physical backup
disks at boot and on reconnection. Linux udev can match a persistent hardware
`/dev/disk/by-id/` link and invoke `hdparm -S 60` when the disk is added.
This depends on the drive and its controller supporting the ATA standby
command; the setting is not an immediate sleep command or an I/O lock.

The [design](../design/external-disk-standby.md) describes the scope and
limitations. The rotation service remains unimplemented.

## Work and validation

1. Provide an opt-in udev rule template with an inert placeholder for each
   explicitly reviewed disk; never match all disks.
2. Document identification, installation, adding disks, existing connected
   disks, verification, limitations, and removal. Do not modify the host
   or invoke `hdparm` on real disks without separate approval.
3. Validate rule syntax locally and, before relying on it, test correct and
   incorrect disk matching and standby behavior on suitable hardware after
   owner approval.
