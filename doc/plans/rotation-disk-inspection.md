# Rotation disk inspection

## Goal and feasibility

Provide a manual read-only view of a selected encrypted rotation disk. Linux
cryptsetup can open a LUKS device read-only using a host key or an interactive
recovery passphrase; Btrfs can mount its top-level subvolume read-only with
log replay disabled. The operator can inspect `current/` without changing
the repository. This does not test a Duplicati restore.

## Work and validation

- Document the design and operator responsibilities.
- Provide list, mount and unmount commands, reusing enrolled-disk and private
  key checks where applicable. Permit recovery without the configuration only
  with an explicitly provided expected filesystem UUID.
- Verify disk, mapping and mount identity before releasing anything. Report
  ambiguous failures without claiming successful cleanup.
- Exercise both unlock modes, wrong identities, failure/cleanup paths and
  CLI help with automated tests. Document the commands and test limitations.
  Do not modify the home-lab hosts without separate approval.
