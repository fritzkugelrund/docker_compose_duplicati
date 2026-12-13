# Recovery material backup design

See the [plan](../plans/recovery-material-backup.md) for feasibility and
validation.

- New dedicated removable backup disks use LUKS2 directly on an explicitly
  selected whole disk. The preparation helper refuses partitions, mounted
  devices and disks with dependent devices. It requires typed confirmation;
  formatting destroys everything previously on that disk.
- Back up known rotation keys, rotation and deployment configuration, and
  the Duplicati settings key, plus explicitly supplied extra files, to an
  independent mounted device. Never assume these files include job
  passphrases, SSH credentials or configuration exports.
- The export is a passphrase-encrypted GnuPG archive, using a passphrase
  independently recoverable from the appliance and removable backup disks.
  Do not write plaintext archives to the destination or expose secrets in
  arguments, environment variables, logs or version control.
- Require a verified exact destination mount and expected filesystem UUID;
  fail closed on missing inputs, wrong identity, I/O errors or failed
  verification. Publish a new uniquely named backup only after the encrypted
  archive is complete. Never overwrite or automatically delete older copies.
- Recovery requires an independent passphrase, a compatible GnuPG installation
  and separately preserved procedures. Test extraction on a replacement
  system and periodically verify that all required credentials are present.
