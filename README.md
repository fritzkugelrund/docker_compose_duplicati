# Duplicati host-local Compose

Draft deployment for a Duplicati proof of concept on `host-node1`. Duplicati
will pull completed, application-consistent backup artifacts from remote
sources and store its repository on the host's internal backup disk.
Off-site disk rotation is separate and not implemented here.

**Not ready to deploy:** the UI access path, disk identity enforcement,
automatic startup and secret provisioning require design and approval.
No service, disk or network change is authorized by this draft.
See the [plan](doc/plans/initial-poc.md) and
[design](doc/design/host-local-compose.md).

## Files and configuration

- [compose.yaml](compose.yaml): official image, persistent state and one
  repository bind mount.
- [configs/compose.env](configs/compose.env): non-secret PoC settings and a
  reviewed image reference. These paths are intended, not verified.
- [configs/network.env.example](configs/network.env.example): shared
  host-local macvlan inventory template for the optional network helper.
- [doc/plans/](doc/plans/) and [doc/design/](doc/design/): PoC gates and
  deployment design.

Use a standalone checkout on the service host; the parent project checkout
under `external/` is for development. Keep the PoC state and repositories
separate from any future production deployment. Each Duplicati backup job
must use its own destination folder beneath `/backup-repositories`.

The settings database is configured for encryption. Supply
`DUPLICATI_SETTINGS_ENCRYPTION_KEY` separately and keep the real key, UI
credentials, SSH keys and backup passphrases out of Git and separately
recoverable. The Compose environment is visible to privileged Docker users;
the actual provisioning method still needs review. The settings key is
different from the backup encryption passphrase.

Validate the draft without running Docker containers or using a real key:

```sh
DUPLICATI_SETTINGS_ENCRYPTION_KEY=validation-only \
  docker compose --env-file configs/compose.env config --quiet
```

This checks Compose syntax and interpolation, not the existence or identity
of storage, connectivity, credentials or application behavior. No host port
is published and no UI proxy is configured, so the draft does not yet provide
a usable administrative access path.

## Network inventory

The owner intends to use a shared host-local Internal Infrastructure LAN
macvlan on `host-node1`, with Duplicati at `192.168.2.9` and
`fd8b:2ea0:efa2:6c02:200::9`. Confirm the IPv6 prefix, address availability,
DNS, parent interface, gateways, pools, and any existing Swarm network
conflicts before making changes.

The optional shared helper lives in a separate `docker_compose_tools`
checkout alongside this one. Copy `configs/network.env.example` to the
ignored `configs/network.env`; replace every placeholder with reviewed
host-specific values, including all local endpoint targets and occupied
addresses. The equivalent network on `host-node2` is named
`ip-int-services-lan` and uses parent `hnwvlan.2`; verify the correct name
and parent on `host-node1` rather than assuming they match.

For example, after that review, validate only:

```sh
python3 ../docker_compose_tools/tools/setup_networks.py --host-macvlan-pool \
  --config configs/network.env --network-name ip-int-services-lan \
  --parent hnwvlan.2 --validate-only
```

Validation does not inspect Docker or establish address availability.
`--dry-run` also inspects the existing network; creating or changing any host
network requires explicit approval. The two hosts' Docker IPAM instances are
independent: coordinate both pools, static endpoints and DHCP; target lists
are not reservations. In particular, account for UniFi's `.59` / `::3b`
on `host-node2` and Duplicati's `.9` / `::9` on `host-node1` in each
host's allocation policy. Never remove a shared or Swarm network to resolve
a conflict without an approved plan.

This file is only an inventory for the helper: the current Compose draft
does not read it, attach to the network or assign the Duplicati addresses.
Macvlan does not isolate a service to a VLAN by itself; firewall policy,
UI authentication and TLS still need design and testing. The host normally
cannot directly reach its own macvlan container without a separate path.

## Before starting or updating

- Approve the host changes and complete the plan's storage, security and
  networking gates. The owner reports a fresh Btrfs filesystem with UUID
  `9604b754-b0da-40b7-99b2-8037bb0da367`; verify its actual device, mount
  and selected subvolume before using it. Never format it based on this
  report alone.
- Enforce the expected filesystem UUID and subvolume before every start,
  including after host or Docker restarts. `create_host_path: false` only
  checks that a directory exists; it does not verify its filesystem.
  The draft deliberately disables automatic container restarts and does not
  implement the required mount guard.
- Verify the separate `/data` state filesystem and prepare both bind paths
  with reviewed permissions only on the correct filesystems. Select a secure
  UI route and test authentication, TLS and access restrictions. Do not
  publish the UI directly or assume the current Swarm proxy reaches it.
- Independently verify the SFTP host key, allow only approved source paths,
  and monitor missing or stale source artifacts and warning results.

For upgrades, review Duplicati and image release notes, update the version
and digest together, validate in the PoC, and preserve a recoverable copy of
configuration and keys before an approved recreation. Database compatibility
may constrain downgrades; do not rely on an unattended `latest` update.

Upstream references: [official image](https://hub.docker.com/r/duplicati/duplicati),
[remote sources](https://docs.duplicati.com/configuration-and-management/remote-sources),
and [backup configuration](https://docs.duplicati.com/getting-started/set-up-a-backup-in-the-ui).
