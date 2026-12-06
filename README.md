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

- [compose.yaml](compose.yaml): official image, persistent state,
  repository bind mount and external macvlan attachment.
- [configs/compose.env](configs/compose.env): non-secret PoC settings and a
  reviewed image reference. These paths are intended, not verified.
- [configs/compose.env.example](configs/compose.env.example): example of the
  same non-secret PoC configuration for comparison or a new checkout.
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
of storage or the external network, connectivity, credentials or application
behavior. No host port or UI proxy is configured. The macvlan attachment
exposes the container's listening services directly on the LAN addresses;
access restrictions, authentication and TLS must be verified before use.

## Network inventory

The owner reports creating the shared host-local `ip-int-services-lan`
network on `host-node1` and intends Duplicati at `192.168.2.9` and
`fd8b:2ea0:efa2:6c02:200::9`. Confirm the IPv6 prefix, address availability,
DNS, parent interface, gateways, pools, and any existing Swarm network
conflicts before making changes. The network creation has not been
independently verified.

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

The inventory file is only for the helper; Compose does not read it. Compose
uses `DUPLICATI_NETWORK`, `DUPLICATI_IPV4` and `DUPLICATI_IPV6` from
`configs/compose.env` to attach to the existing external network. Add those
three keys to an existing host checkout's environment file; do not overwrite
local storage settings or secrets when updating it. Inspect the network and
verify that its subnets and allocations support both addresses before start.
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
  with reviewed permissions only on the correct filesystems. Design and test
  authentication, TLS and access restrictions for the macvlan endpoint.
  Do not publish a host port or assume the current Swarm proxy reaches it.
- Independently verify the SFTP host key, allow only approved source paths,
  and monitor missing or stale source artifacts and warning results.

For upgrades, review Duplicati and image release notes, update the version
and digest together, validate in the PoC, and preserve a recoverable copy of
configuration and keys before an approved recreation. Database compatibility
may constrain downgrades; do not rely on an unattended `latest` update.

Upstream references: [official image](https://hub.docker.com/r/duplicati/duplicati),
[remote sources](https://docs.duplicati.com/configuration-and-management/remote-sources),
and [backup configuration](https://docs.duplicati.com/getting-started/set-up-a-backup-in-the-ui).
