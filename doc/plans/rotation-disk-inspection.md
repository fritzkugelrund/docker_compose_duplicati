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
  key checks where applicable. Without a configuration, allow recovery using
  either an independently supplied filesystem UUID or an interactive
  confirmation of the probed UUID after opening the disk read-only.
- Verify disk, mapping and mount identity before releasing anything. Report
  ambiguous failures without claiming successful cleanup.
- Exercise both unlock modes, wrong identities, failure/cleanup paths and
  CLI help with automated tests. Document the commands and test limitations.
  Do not modify the home-lab hosts without separate approval.

An interactive recovery confirmation is technically feasible after
`cryptsetup open --readonly` and a read-only Btrfs signature probe. It does
not establish disk identity unless compared with independent records. Reject
invalid or unreadable configuration rather than silently treating it as
missing, and verify mapping identity before any cleanup.
