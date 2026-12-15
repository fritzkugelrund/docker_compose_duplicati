# SSH source access and ACL dump plan

## Goal and feasibility

Back up host paths from the Duplicati container through the SSH (SFTP) source
without root login, and keep the POSIX ACLs of the live Samba shares
recoverable. The container reaches the host as `host-node1.bridge` (static
`extra_hosts` entry for the host bridge gateway).

Paths:

- `/data/docker/samba-fs/backup/*` and `/data/samba-ad-dc/backup/*`: `.tar`
  archives that already carry their ACLs; the file bytes are enough.
- `/data/file-storage/*` and `/data/mass-storage/*`: live Samba share data
  that relies on ACLs.

Findings that shape the plan:

- Over an SSH source Duplicati sees only what SFTP exposes. It records neither
  POSIX ACLs nor, usefully, owner/group of the host files, so "restore
  permissions" cannot recover them. ACLs and ownership must be saved
  separately.
- `--run-script-before` runs inside the container, not on the host. It can
  still trigger the dump: a script stored under the Duplicati data mount runs
  `ssh ssh_backup@host-node1.bridge <command>`. This needs an ssh client in the
  image (to be verified; otherwise a derived image or a host-side timer is
  needed) and the job's key readable by the container user.
- The dump is written per source as `<source>/permissions.facl`, i.e.
  `/data/file-storage/permissions.facl` and `/data/mass-storage/permissions.facl`.
  Neither top-level directory is a Samba share (only subfolders are), so the
  file is invisible to SMB clients. Only the top-level directories are touched.
- `ssh_backup` must stay read-only, so it must not be given write access to
  these top-level directories (it could rename or delete share folders). The
  remote command is therefore a fixed, argument-less root-owned wrapper run via
  a narrow `sudoers` rule (`ssh_backup ALL=(root) NOPASSWD: /usr/local/sbin/dump-acls`),
  which writes the files as `root:backup-read` mode `0640` through a temporary
  file and rename. The ssh key may additionally be restricted with
  `command="sudo /usr/local/sbin/dump-acls"` in a separate key from the SFTP
  one, because SFTP cannot be forced to a command.
- `getfacl -R -p` covers POSIX ACLs and numeric owner/group. The `smb.conf`
  uses `acl_xattr` with `ignore system acls = no` and `store dos attributes =
  yes`: no `security.NTACL` was found, so NT ACLs are not stored separately,
  but DOS attributes are kept in the `user.DOSATTRIB` xattr, which `getfacl`
  does not save. The dump also runs `getfattr -R -d -m '^user\.' -e hex
  --absolute-names` into `permissions.xattr` next to it, restored with
  `setfattr --restore`. `security.NTACL` should be rechecked on a share that was
  modified from Windows before relying on its absence.
- Exit codes of `run-script-before` control the operation: if the dump fails,
  the script must report an error so a backup is not silently made without
  current permissions (exact code semantics to be confirmed against the
  installed Duplicati version).

## Design

1. **Account.** System user `ssh_backup` with key-only login, no TTY or
   forwarding, restricted to the bridge network through an sshd `Match`
   block, and an `authorized_keys` entry limited with `from=` to the
   Duplicati bridge address. SFTP stays enabled; no chroot.
2. **Read access.** Group `backup-read` (member `ssh_backup`) gets a read-only
   ACL (`rX`, plus default ACLs) on the four source trees. Before applying it
   to Samba shares, test on a copy that the ACL mask change does not reduce
   effective share permissions. The Samba NT ACL layer must not be altered.
   An alternative is to grant access via an existing group if it already has
   read access.
3. **Metadata dump.** A root wrapper on the host writes
   `permissions.facl` and `permissions.xattr` into each live top-level source
   (`/data/file-storage`, `/data/mass-storage`) through temporary files and
   rename, keeping the previous dump when it fails.
4. **Trigger.** The Duplicati job option `run-script-before` calls a script in
   the Duplicati data mount that connects over ssh with the dump-only key and
   runs the wrapper, so every backup has a fresh dump. No separate timer is
   needed.
5. **Jobs.** Duplicati jobs use SSH sources with `host-node1.bridge`, a
   pinned host key fingerprint and the paths above, which include the dump
   files. Job creation uses the existing controller or manager, not manual
   UI edits where avoidable.
6. **Restore.** Restore the files, then run `setfacl --restore=permissions.facl`
   and `setfattr --restore=permissions.xattr` as root from the directory the
   dump was taken with. Test with a disposable directory first and document it.

## Implementation and validation

1. Verify the Duplicati image has an ssh client and which exit codes
   `run-script-before` honours.
2. Add `tools/` scripts: account and ACL setup (dry-run by default,
   `getfacl` backup of existing ACLs before changing them), the root dump
   wrapper with its `sudoers` and sshd snippets in `configs/`, and the
   container-side pre-backup script.
3. Test on disposable directories: ACL dump and `setfacl --restore` round
   trip, failure keeps the previous dump, and `ssh_backup` can read but not
   write or escape the allowed paths.
4. Document setup, restore, and known limits in `README.md`; record decisions
   under `doc/design/`.
5. Host changes (user creation, ACLs, sshd, units) on `host-node1` require the
   owner's explicit approval before execution.
