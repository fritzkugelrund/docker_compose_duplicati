# Host service path consolidation plan

Status: implementation in progress. The owner requested path consolidation
and migration on `host-node1`; starting, stopping or enabling services still
requires explicit approval. The owner confirmed that a separate recovery
copy is needed before cutover, and selected a new settings key for the new
empty instance while retaining the PoC key.

On 2026-12-14 the new configuration, tools, journal and API state were staged
on `host-node1`, with the old protected files retained. After separate owner
approval, the four guard units were replaced and systemd reloaded; the units
remain inactive and disabled. A recovery archive was created both before
and after staging the new settings key. An independent restore test remains
outstanding. The rotation configuration still identifies the PoC source and
must be reviewed before any rotation run.

## Goal and feasibility

Consolidate host configuration and key locations for Duplicati's guard,
rotation and recovery tooling, and make the settings key part of a
consistent recovery inventory. The owner selected `/etc/duplicati-backup`
for host configuration and keys, `/usr/local/lib/duplicati-backup` for
installed tools, and `/var/lib/duplicati-backup` for mutable state.

The [path design](../design/host-service-paths.md) specifies the proposed
tree and safety boundaries. This is technically feasible: systemd unit
commands, Python defaults, Compose snapshots and credential paths are
configurable in this repository. It requires a coordinated cutover because
the existing guard and units hard-code the old installed location; changing
only one path would break startup or emergency stopping.

## Implementation and acceptance

1. Inventory all executable tools, their imported modules, unit files,
   installer snapshots, defaults, example configurations and documentation.
   Confirm the actual host's paths, key references and state separately
   using read-only inspection; do not print secret contents.
2. Implement the proposed layout with a complete root-owned installed tool
   snapshot and consistent configuration defaults. Preserve explicit
   overrides where useful. Update guard startup, stop, monitor, emergency
   paths, preparation, inspection, rotation and recovery tooling together.
   Create private directories securely and fail on ambiguous old/new
   installations, unsafe paths or missing required inputs.
3. Design and test a non-destructive upgrade from an existing installation.
   Stop and disable dependent services only after approval; stopping the
   current guard also stops Duplicati and needs explicit approval. Preserve key
   bytes, enrollment, the current authorized subvolume UUID, journal,
   source-operation and refresh-pending evidence. Never reinitialize state,
   format disks, regenerate keys, or automatically clear ambiguous markers.
   An active or uncertain operation blocks migration pending investigation.
4. Update recovery export to include the active guard configuration, Compose
   files, rotation enrollment and every referenced host key, settings key and
   necessary trust anchors. Address optional host-side source credentials,
   consistent Duplicati state and separately held job passphrases explicitly.
   Back up the journal coherently but treat restored copies as possibly stale.
   Do not rely on an archived refresh token; document re-login instead.
5. Test new and existing layouts, configured path references, required and
   optional inputs, permissions and symlink rejection, missing or conflicting
   files, settings-key preservation, rollback after partial failure, and
   unchanged guard failure and disk identity checks. Test journal and
   credential interruption boundaries; no real disks or services in unit
   tests. Validate encrypted archive contents and recovery on disposable
   material, including an independent restore.
6. Update README setup, upgrade, recovery, cleanup and command examples.
   Verify all default paths and installed dependencies agree; do not imply
   that a scheduled rotation service or guard/rotation coordination exists.
   Keep old protected files available for rollback until separately reviewed.
7. Present the reviewed host-specific migration and request explicit
   approval before changing the host, stopping or starting a service,
   migrating credentials or enabling units. Recheck live state immediately
   before any approved operation.
