# Recovery material backup plan

## Goal and feasibility

Prepare dedicated whole disks with LUKS2 and provide an independent,
passphrase-encrypted export of the appliance's recovery material. Linux
`cryptsetup`, Btrfs, GnuPG and streaming tar archives can support these
operations without writing an unencrypted archive to the backup medium.
The [design](../design/recovery-material-backup.md) records the safeguards.

## Implementation and validation

1. Change the preparation prototype to accept explicitly selected whole
   disks only, while refusing mounted or dependent devices and requiring
   interactive confirmation. Never automatically format a disk.
2. Provide an export helper that verifies a mounted destination's identity,
   explicitly includes the known keys and configuration, and accepts extra
   recovery files. Encrypt before writing to the destination and preserve
   existing backups on failure.
3. Test identity and missing-input failures, encryption and decryption using
   synthetic material, interruption/error handling and independent recovery.
   Exercise whole-disk operations only on disposable loop-backed storage.
4. Document host prerequisites, separate passphrase custody, destination
   preparation, export contents, recovery, and known omissions. The external
   rotation service remains unimplemented; no home-lab deployment is implied.
