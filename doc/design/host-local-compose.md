# Host-local Duplicati Compose draft

Status: proposed draft, not a production decision or deployment. The
[PoC plan](../plans/initial-poc.md) defines the acceptance gates.

## Image and persistence

Use the official Duplicati image rather than maintaining an image build.
The draft pins the multi-platform digest for version 2.4.1.2, which fixes
a UI failure when saving a new backup in 2.4.1.1. Verify the reference
again during review and test before promotion.

The proposed `/data/docker/duplicati/poc` bind holds image `/data`, including
settings and local databases. The proposed
`/data/backup-storage/internal/poc` bind holds backup destinations. The owner
reports creating both directories on `host-node1` and checking out this
repository under `docker-compose-services`; this has not been independently
verified.
These paths are separate from one another and from future production state.
The filesystem UUID, subvolume, state storage and permissions are not yet
verified on the host. A missing bind path fails container creation, but an
existing directory on the wrong filesystem does not; a separate fail-closed
mount-identity guard is required before deployment.

One parent repository bind allows adding new destination directories
without changing Compose. Each job requires a distinct destination.
Different jobs do not share Duplicati's block deduplication. Use ordinary
directories within the chosen repository subvolume unless separate
subvolumes are needed: Btrfs snapshots do not recursively include nested
subvolumes.

## Security and operations

The image's settings-database encryption is enabled with a separately
supplied key. Do not put keys in `configs/compose.env`; protect access to
the Docker daemon and recoverable configuration. Decide how to provision
the key without exposing it in logs. The draft's environment-based mechanism
is visible through Docker inspection and is not yet a production secret
management decision.

The owner reports creating a shared host-local `ip-int-services-lan`
macvlan on `host-node1` for the UI, intending `192.168.2.9` and
`fd8b:2ea0:efa2:6c02:200::9`; verify the network and address availability.
The [network inventory template](../../configs/network.env.example) is
for the optional shared helper only. It does not configure Compose. Compose
declares the network external and requests the two static addresses from
its own environment file, without publishing host ports. The attachment is
not deployed or validated; TLS, authentication, firewall policy, allowed
hostnames and remote access remain open. The macvlan exposes container
listeners directly on the LAN, so it is not itself an access control. The
image's first-start UI authentication must be established securely without
exposing its login link or credentials.

Automatic restarts are disabled pending a host startup design that verifies
the correct mounts. Disk disappearance, source unavailability, incomplete
artifacts, stale backups and job warnings need explicit monitoring.
The image and Compose configuration do not implement removable-media
enrollment, coordinated repository copying, verification or safe unmount.

## Recovery

Back up service settings and job configuration consistently, and retain
settings-encryption and repository passphrases separately off-site. A Btrfs
snapshot is not an independent backup and a filesystem snapshot alone does
not prove that a changing Duplicati repository is recoverable. Coordinate
repository writers and maintenance with copying, verify the result and
perform representative restores. Database and AD consistency remains the
responsibility of the source-side backup process.
