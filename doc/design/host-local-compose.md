# Host-local Duplicati Compose draft

Status: PoC started, not a production deployment. The
[PoC plan](../plans/initial-deployment.md) defines the acceptance gates.

## Image and persistence

Use the official Duplicati image rather than maintaining an image build.
The draft pins the multi-platform digest for version 2.4.1.2, which fixes
a UI failure when saving a new backup in 2.4.1.1. Verify the reference
again during review and test before promotion.

The proposed `/data/docker/duplicati/poc` bind holds image `/data`, including
settings and local databases. The proposed
`/data/backup-storage/internal/poc` bind holds backup destinations. The owner
reports creating both directories on `host-node1` and checking out this
repository under `docker-compose-services`.
These paths are separate from one another and from future production state.
On 2026-12-06, immediately before starting the PoC, the backup path resolved
to UUID `9604b754-b0da-40b7-99b2-8037bb0da367`, filesystem root
`/internal-backup`; the state path resolved to UUID
`eaa5504b-5c2a-42c1-92c8-3f5c55c54454`, filesystem root `/docker-data`.
A missing bind path fails container creation, but an existing directory on
the wrong filesystem does not. The optional
[systemd storage guard](systemd-storage-guard.md) must be installed and
tested before reliance; otherwise reverify mount identities before each start.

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

The owner created a shared host-local `ip-int-services-lan`
macvlan on `host-node1` for the UI. After two endpoints responded for the
original IPv4 address `192.168.2.9`, the owner selected `192.168.2.13` and
`fd8b:2ea0:efa2:6c02:200::d`. Coordinate allocations across the LAN.
The [network inventory template](../../configs/network.env.example) is
for the optional shared helper only. It does not configure Compose. Compose
declares the network external and requests the two static addresses from
its own environment file, without publishing host ports. After the approved
recreation, HTTP returned 200 from `host-node2` over IPv4 and IPv6 at the
new addresses. TLS, authentication, firewall policy,
allowed hostnames and remote access remain open. The macvlan exposes container
listeners directly on the LAN, so it is not itself an access control. The
image's first-start UI authentication must be established securely without
exposing its login link or credentials.

A separate externally managed Docker bridge, `ip-int-services-host-bridge`, is
selected for host-to-Duplicati access. The Compose draft attaches Duplicati
to it with a static IPv4 address and sets the macvlan gateway priority
higher. It was deployed on 2026-12-13; both container default routes used
the macvlan afterward. HTTPS returned 200 from the host over the bridge and
from a LAN peer over both IP families using the owner's public CA. Two
authenticated API status calls subsequently succeeded over the bridge. The
bridge does not itself enforce host-only access. Review certificate trust,
identity, UI allowed hosts and firewall policy before use.

Docker automatic restarts are disabled. The optional systemd guard checks
mounts and backing devices, but cannot detect every storage fault.
Source unavailability, incomplete
artifacts, stale backups and job warnings need explicit monitoring.
The image and Compose configuration do not implement removable-media
enrollment, coordinated repository copying, verification or safe unmount.
The PoC settings key is stored at `/etc/duplicati-poc-settings.key` on
`host-node1`, owned by root with mode `0600`; keep it separately off-site.

## Recovery

Back up service settings and job configuration consistently, and retain
settings-encryption and repository passphrases separately off-site. A Btrfs
snapshot is not an independent backup and a filesystem snapshot alone does
not prove that a changing Duplicati repository is recoverable. Coordinate
repository writers and maintenance with copying, verify the result and
perform representative restores. Database and AD consistency remains the
responsibility of the source-side backup process.
