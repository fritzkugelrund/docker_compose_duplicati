# Duplicati host-local Compose initial deployment

Status: PoC container started on 2026-12-06 with owner approval. Backup
collection, restore testing, secure UI access and automatic mount safeguards
remain open. An optional [systemd storage guard](systemd-storage-guard.md)
has been drafted but must be installed and tested before reliance. Further
host changes require explicit owner approval.

## Goal and feasibility

Run Duplicati on `host-node1`, collect a permitted completed remote artifact
over SFTP, and restore it from an isolated local repository. The
[official image](https://hub.docker.com/r/duplicati/duplicati) supports
Docker, persistent configuration and a web UI. Duplicati 2.4 supports
[SFTP remote sources](https://docs.duplicati.com/configuration-and-management/remote-sources).
These capabilities make the PoC feasible, but do not establish that the
network, permissions, repository, monitoring or recovery work at this site.

## Stages

1. Prepare and review the Compose draft, image, paths and
   [deployment design](../design/host-local-compose.md). Validate the
   configuration without deploying.
2. Decide and implement a fail-closed storage mount and startup arrangement,
   secure UI access, authentication and secret provisioning. Inspect actual
   filesystem identities and network connectivity. Obtain approval before
   changing the host or starting services.
3. Prepare isolated PoC storage and a restricted SFTP identity. Configure
   independently verified host keys and a small permitted completed artifact.
4. Back up, change and restore test data. Compare cryptographic checksums.
   Test unavailable sources, permission errors, stale artifacts, storage
   failure, persistence and recovery on replacement equipment.
5. Document results and unresolved risks. Design removable-disk rotation
   separately before claiming off-site protection.

No disk partitioning, remote credential provisioning, production backup
coverage or service deployment is authorized by this draft.
