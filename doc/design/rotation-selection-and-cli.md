# Rotation selectors and command help

See the [plan](../plans/rotation-selection-and-cli.md). The owner chose
literal single-directory names, `*` for the whole source-subvolume root, and
`regex:` plus a Python regular expression matching complete top-level
directory names. Regex-selected runs preserve all unselected top-level
destination entries; selected directories are individually mirrored, including
deletion of files absent from their corresponding source directory.

Both `*` and `regex:` require `--confirm-root-mirror`, and the Duplicati
container must bind the configured source root. A regex with no selected
directories must fail without changing the external copy. Never follow a
matched symlink or silently replace a non-directory destination. Snapshot and
external-copy journal/rollback checks apply to the entire selected batch.
Root-level files are included by `*` but not by regex selection. An existing
`/` configuration must be explicitly changed to `*`.

The browser UI session and the rotation client's credential store are
independent. An uncertain or rejected refresh requires interactive client
login with explicit replacement; the client, not the operator, clears its
pending marker after successful authentication.
