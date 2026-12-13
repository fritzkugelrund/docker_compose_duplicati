# External disk standby design

See the [plan](../plans/external-disk-standby.md) for feasibility and
validation.

- Use an opt-in udev rule for each explicitly allowlisted physical disk,
  identified by a reviewed persistent `/dev/disk/by-id/` hardware link.
  The template matches no disk until the placeholder is replaced.
- On the whole-disk `add` event, invoke `hdparm -S 60` on the event's
  physical device. This sets an approximately five-minute *idle* timeout,
  not immediate standby, and runs on boot and reconnection. It does not
  depend on the unfinished rotation service or change the LUKS mapper.
- Do not set global disk defaults or affect other drives. Identity matching
  and command success do not prove that the controller honors the timeout.
  Unsupported bridges, background I/O, power-management policies and
  subsequent resets may prevent standby. Frequent spin cycles have wear
  implications and must be monitored.
- Installing or reloading host rules and applying settings are separate host
  changes that require owner approval. For a disk already connected when the
  rule is installed, an independently verified one-time application is needed.
