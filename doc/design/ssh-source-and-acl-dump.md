# SSH source and ACL dump design

Decisions for the [plan](../plans/ssh-source-and-acl-dump.md):

- `ssh_backup` is a key-only user (optional `from=` restriction, off for
  clients without a stable address) with read-only group ACLs
  (`backup-read`) and no write access to source trees, so a stolen key cannot
  alter shares. Keys, `known_hosts` and the pre-backup script reach the
  container through a read-only bind mount at `/ssh-backup-credentials`.
- SFTP cannot store ACLs, owners or xattrs. A root wrapper writes
  `permissions.facl` (`getfacl -R -p -n`) and `permissions.xattr`
  (`getfattr` for `user.*`, which holds Samba DOS attributes) into each
  non-share top-level source. Paths are relative so restore works anywhere.
- The wrapper takes no arguments, reads a root-owned config, refuses symlinks,
  writes through a temporary file and renames, so a failure keeps the old dump.
- It is reachable only through a forced-command, `from=` restricted second key
  and a one-line `sudoers` rule. The SFTP key has no command restriction.
- The container triggers it with `--run-script-before-required`; any failure
  returns exit code 5 and aborts the backup rather than backing up stale
  permissions.
- No `security.NTACL` was found in the Samba setup; recheck after Windows-side
  changes. The setup script never reloads sshd or restarts services.
- The group ACL is added with `setfacl -n` to avoid recalculating the mask on
  live Samba trees; previous ACLs are saved first.
