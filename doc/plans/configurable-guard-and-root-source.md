# Configurable guard and root source

## Goal and feasibility

Allow a guarded Compose project and settings-key file to be selected, and
allow rotation to copy the root of the configured source subvolume. Docker
labels identify the guarded project independently of Compose parsing.
Btrfs snapshots and rsync can copy a subvolume root, provided temporary
snapshot entries and nested subvolumes are handled explicitly.

## Work and validation

- Record the safety decisions in the guard and rotation designs.
- Install a separate guard configuration and use it in startup, monitoring,
  stop and emergency paths; keep the project independent of Compose errors.
- Initially accepted `/` for the source root; this is superseded by `*` in
  the [selection design](../design/rotation-selection-and-cli.md). Reject nested content and keep
  the temporary source snapshot out of the copy. Require explicit confirmation
  for every root-source run because rsync replaces the external mirror.
- Test configured identities, failure and stop paths, source selection,
  snapshot handling, confirmation and existing directory behavior. Document
  upgrade steps and the outstanding live test.
- Do not install, start, stop or alter services on a host without approval.
