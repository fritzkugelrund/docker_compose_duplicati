#!/usr/bin/env python3
"""Inspect an encrypted rotation disk or copy its repositories back."""

import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import uuid

import duplicati_manager as guard
from rotation_disk import RotationDiskError, _private_file, _unmounted_empty, find_enrolled_disk, list_devices
from rotation_external import ExternalCopyError, RsyncProgress, run
from rotation_journal import JournalError, RotationJournal
from rotation_disk_journal import SUBVOLUME as JOURNAL_SUBVOLUME, read_record
from rotation_manual import ManualRotationError, load_config, operation_lock
from rotation_source import RotationSourceError, _reject_nested, _subvolume


DEFAULT_CONFIG = Path("/etc/duplicati-backup/rotation.json")
STAGING_PREFIX = ".duplicati-restore-"


class InspectionError(Exception):
    pass


def canonical_uuid(value, description):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise InspectionError(f"Invalid {description} UUID") from exc
    return value


def enrollment(config_path, disk_uuid):
    _private_file(config_path)
    try:
        fd = os.open(config_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            content = stream.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise InspectionError("Rotation configuration is too large")
        config = json.loads(content)
        disks = config["disks"]
        if not isinstance(disks, list) or not all(isinstance(disk, dict) for disk in disks):
            raise InspectionError("Invalid rotation disk configuration")
        matches = [disk for disk in disks if disk.get("luks_uuid") == disk_uuid]
        if len(matches) != 1:
            raise InspectionError("Disk must occur exactly once in rotation configuration")
        record = matches[0]
        filesystem = canonical_uuid(record["filesystem_uuid"], "filesystem")
        key = record["key_file"]
        if (not isinstance(key, str) or "\x00" in key or not os.path.isabs(key)
                or os.path.normpath(key) != key):
            raise InspectionError("Disk key path must be a normalized absolute path")
        return filesystem, Path(key)
    except (OSError, ValueError, UnicodeError, KeyError, TypeError) as exc:
        raise InspectionError(f"Cannot read disk enrollment: {exc}") from exc


def mapping(disk_uuid):
    name = "duplicati-inspect-" + canonical_uuid(disk_uuid, "LUKS")
    return name, Path("/dev/mapper") / name


def verify_mapping(mapper, disk_uuid, filesystem_uuid):
    try:
        info = mapper.stat()
        if not stat.S_ISBLK(info.st_mode):
            raise InspectionError("Inspection mapping is not a block device")
        slaves = Path("/sys/dev/block") / f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}" / "slaves"
        devices = list(slaves.iterdir())
        if len(devices) != 1:
            raise InspectionError("Inspection mapping has unexpected backing devices")
        backing = Path("/dev") / devices[0].name
        backing_info = backing.stat()
        if not stat.S_ISBLK(backing_info.st_mode):
            raise InspectionError("Inspection backing device is not a block device")
        if run(["cryptsetup", "luksUUID", str(backing)]).strip() != disk_uuid:
            raise InspectionError("Inspection mapping has the wrong LUKS UUID")
        if run(["blockdev", "--getro", str(mapper)]).strip() != "1":
            raise InspectionError("Inspection mapping is not read-only")
        filesystem = run(["blkid", "--probe", "--output", "value", "--match-tag", "UUID", str(mapper)]).strip()
        canonical_uuid(filesystem, "probed filesystem")
        if filesystem_uuid is not None and filesystem != filesystem_uuid:
            raise InspectionError("Inspection mapping has the wrong filesystem UUID")
        filesystem_type = run(["blkid", "--probe", "--output", "value", "--match-tag", "TYPE", str(mapper)]).strip()
        if filesystem_type != "btrfs":
            raise InspectionError("Inspection mapping does not contain Btrfs")
        return info.st_rdev, filesystem
    except OSError as exc:
        raise InspectionError(f"Cannot inspect mapping: {exc}") from exc


def confirm_filesystem(filesystem_uuid):
    if not sys.stdin.isatty():
        raise InspectionError("An interactive terminal is required to confirm the filesystem UUID")
    print(f"Discovered Btrfs filesystem UUID: {filesystem_uuid}")
    print("WARNING: this UUID was read from the disk; it does not independently verify its identity.")
    try:
        answer = input("Is this the expected filesystem UUID? [y/N]: ")
    except EOFError as exc:
        raise InspectionError("Filesystem UUID confirmation declined") from exc
    if answer.strip().lower() not in ("y", "yes"):
        raise InspectionError("Filesystem UUID confirmation declined")


def verify_mount(target, mapper_device, filesystem_uuid):
    try:
        if not target.is_absolute() or target.resolve(strict=True) != target:
            raise InspectionError("Mount target must be absolute and contain no symlinks")
        data = json.loads(run([
            "findmnt", "--json", "--submounts", "--mountpoint", str(target),
            "--output", "TARGET,SOURCE,FSTYPE,UUID,FSROOT,OPTIONS",
        ]))
        filesystems = data["filesystems"]
        if len(filesystems) != 1:
            raise InspectionError("Inspection mount is ambiguous")
        item = filesystems[0]
        source = os.stat(item["source"].split("[", 1)[0])
        if (item["target"] != str(target) or item["fstype"] != "btrfs"
                or item["uuid"] != filesystem_uuid or item["fsroot"] != "/"
                or "ro" not in item["options"].split(",") or item.get("children")
                or not stat.S_ISBLK(source.st_mode) or source.st_rdev != mapper_device):
            raise InspectionError("Inspection mount identity or read-only state is unexpected")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise InspectionError(f"Cannot verify inspection mount: {exc}") from exc


def mount_disk(disk_uuid, target, filesystem_uuid, key):
    name, mapper = mapping(disk_uuid)
    _unmounted_empty(target)
    if os.path.lexists(mapper):
        raise InspectionError("Inspection mapping already exists; investigate before continuing")
    path, details = find_enrolled_disk(disk_uuid)
    if key is not None:
        _private_file(key)
    elif not sys.stdin.isatty():
        raise InspectionError("An interactive terminal is required for the recovery passphrase")
    if find_enrolled_disk(disk_uuid) != (path, details):
        raise InspectionError("Disk identity changed before opening")
    args = ["cryptsetup", "open", "--readonly"]
    if key is not None:
        args += ["--key-file", str(key)]
    args += [path, name]
    try:
        if key is None:
            result = subprocess.run(args, check=False)
            if result.returncode:
                raise InspectionError(f"cryptsetup failed with status {result.returncode}")
        else:
            run(args)
        device, observed = verify_mapping(mapper, disk_uuid, filesystem_uuid)
        if filesystem_uuid is None:
            try:
                confirm_filesystem(observed)
            except (InspectionError, KeyboardInterrupt) as exc:
                _unmounted_empty(target)
                verify_mapping(mapper, disk_uuid, observed)
                run(["cryptsetup", "close", name])
                raise InspectionError(f"{exc}; inspection mapping closed") from exc
            _unmounted_empty(target)
            current_device, _ = verify_mapping(mapper, disk_uuid, observed)
            if current_device != device:
                raise InspectionError("Inspection mapping changed during confirmation")
        filesystem_uuid = observed
        run(["mount", "-t", "btrfs", "-o", "ro,rescue=nologreplay,subvolid=5,nosuid,nodev",
             str(mapper), str(target)])
        verify_mount(target, device, filesystem_uuid)
    except (ExternalCopyError, InspectionError, RotationDiskError, OSError, KeyboardInterrupt) as exc:
        raise InspectionError(f"{exc}; inspect the mapping and mount before retrying or cleanup") from exc
    print(f"Mounted read-only at {target}; inspect {target / 'current'}")


def unmount_disk(disk_uuid, target, filesystem_uuid):
    name, mapper = mapping(disk_uuid)
    device, observed = verify_mapping(mapper, disk_uuid, filesystem_uuid)
    verify_mount(target, device, observed)
    if filesystem_uuid is None:
        confirm_filesystem(observed)
        current_device, _ = verify_mapping(mapper, disk_uuid, observed)
        if current_device != device:
            raise InspectionError("Inspection mapping changed during confirmation")
        verify_mount(target, device, observed)
    try:
        run(["umount", str(target)])
        _unmounted_empty(target)
        verify_mapping(mapper, disk_uuid, observed)
        run(["cryptsetup", "close", name])
    except (ExternalCopyError, InspectionError, RotationDiskError, KeyboardInterrupt) as exc:
        raise InspectionError(f"{exc}; inspect mount and mapping before continuing") from exc
    print("Inspection disk unmounted and mapping closed.")


def trusted_directory(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise InspectionError(f"Directory must be absolute and contain no symlinks: {path}")
    for directory in (path, *path.parents):
        metadata = directory.stat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0
                or stat.S_IMODE(metadata.st_mode) & 0o022):
            raise InspectionError(f"Untrusted directory or parent: {directory}")


def reject_nested_mounts(path):
    try:
        data = json.loads(run([
            "findmnt", "--json", "--submounts", "--target", str(path),
            "--output", "TARGET",
        ]))
        items = data["filesystems"]
        if len(items) != 1:
            raise InspectionError(f"Ambiguous mount for {path}")

        def check_children(item):
            for child in item.get("children", []):
                target = Path(child["target"])
                if target == path or path in target.parents:
                    raise InspectionError(f"Nested mount under destination: {target}")
                check_children(child)

        check_children(items[0])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise InspectionError(f"Cannot inspect destination mounts: {exc}") from exc


def source_entries(source):
    _reject_nested(source, root_subvolume=True)

    def walk_error(exc):
        raise InspectionError(f"Cannot inspect restore source: {exc}") from exc

    for directory, names, files in os.walk(source, followlinks=False, onerror=walk_error):
        for name in names + files:
            path = Path(directory) / name
            metadata = path.lstat()
            if not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
                raise InspectionError(f"Restore source contains a symlink or special file: {path}")
    entries = sorted(source.iterdir(), key=lambda path: path.name)
    if not entries:
        raise InspectionError("The source subvolume is empty")
    if any(entry.name.startswith(STAGING_PREFIX) for entry in entries):
        raise InspectionError("Source contains a reserved restore staging name")
    return entries


def plan_restore(source, destination):
    entries = source_entries(source)
    existing = list(destination.iterdir())
    if any(entry.name.startswith(STAGING_PREFIX) for entry in existing):
        raise InspectionError(f"Unresolved restore staging exists in {destination}; investigate it first")
    root_files = [entry for entry in entries if entry.is_file()]
    existing_root_files = any(not entry.is_dir() or entry.is_symlink() for entry in existing)
    skip_root = bool(root_files and (
        existing_root_files or any(os.path.lexists(destination / entry.name) for entry in root_files)))
    copied, skipped = [], []
    for entry in entries:
        if (entry in root_files and skip_root) or os.path.lexists(destination / entry.name):
            skipped.append(entry.name)
        else:
            copied.append(entry.name)
    return copied, skipped


def publish_noreplace(source_dir, destination_dir, name):
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise InspectionError("Atomic no-replace rename is unavailable on this system") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    source_fd = os.open(source_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        destination_fd = os.open(destination_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if rename(source_fd, os.fsencode(name), destination_fd, os.fsencode(name), 1) != 0:
                error = ctypes.get_errno()
                if error == errno.EEXIST:
                    raise InspectionError(f"Destination entry appeared during copy: {name!r}")
                raise OSError(error, os.strerror(error), str(destination_dir / name))
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def confirm_restore(source, destination, bind_root, copied, skipped):
    if not sys.stdin.isatty():
        raise InspectionError("An interactive terminal is required to approve a restore copy")
    print(f"Source: {source}")
    print(f"Configured repository bind: {bind_root} -> /backup-repositories")
    print(f"Destination: {destination} -> /backup-repositories"
          f"{'' if destination == bind_root else '/' + destination.relative_to(bind_root).as_posix()}")
    for name in copied:
        print(f"  COPY {name!r}")
    for name in skipped:
        print(f"  SKIP {name!r}")
    if skipped:
        print("Existing top-level entries are not merged; root-level files are skipped as a group.")
    print("WARNING: prevent all writes to the selected destination until copying completes.")
    try:
        answer = input("Copy the listed entries to this destination? [y/N]: ")
    except EOFError as exc:
        raise InspectionError("Restore copy declined") from exc
    if answer.strip().lower() not in ("y", "yes"):
        raise InspectionError("Restore copy declined")


def confirm_unverified_state(disk_uuid, filesystem, subvolume, reason):
    if not sys.stdin.isatty():
        raise InspectionError("An interactive terminal is required for unverified rotation state")
    print(f"WARNING: {reason}")
    print(f"LUKS UUID: {disk_uuid}")
    print(f"Filesystem UUID: {filesystem}; current subvolume UUID: {subvolume}")
    print("Independently verify the disk and investigate interrupted or stale rotation state.")
    try:
        answer = input("Type UNVERIFIED to accept this risk: ")
    except EOFError as exc:
        raise InspectionError("Unverified rotation state not accepted") from exc
    if answer != "UNVERIFIED":
        raise InspectionError("Unverified rotation state not accepted")


def verify_disk_journal(mount, enrollment, current):
    expected = enrollment.get("journal_subvolume_uuid")
    if expected is None:
        return
    directory = mount / JOURNAL_SUBVOLUME
    if _subvolume(directory)[0] != expected:
        raise InspectionError("Disk journal subvolume identity does not match enrollment")
    record = read_record(directory)
    if (record["disk"] != enrollment["luks_uuid"]
            or record["filesystem"] != enrollment["filesystem_uuid"]
            or record["journal_subvolume"] != expected or record["current"] != current):
        raise InspectionError("Disk journal identity does not match the mounted disk")
    if (record["status"] not in ("succeeded", "failed") or record["last_success_at"] is None
            or record["host_journal"] is None or record["host_journal"]["transaction"] is not None):
        raise InspectionError("Disk journal does not establish a completed copy; investigate first")
    saved = record["host_journal"]["disks"].get(record["disk"])
    if saved is None or saved["filesystem"] != record["filesystem"] or saved["current"] != current:
        raise InspectionError("Disk journal snapshot does not match the mounted disk")


def copy_entries(source, destination, copied, verify):
    if not copied:
        print("No entries to copy; existing entries were left unchanged.")
        return
    staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=destination))
    try:
        commands = [
            ["rsync", "--archive", "--hard-links", "--acls", "--xattrs", "--numeric-ids",
             "--", str(source / name), str(staging) + "/"]
            for name in copied
        ]
        verify()
        progress = RsyncProgress(commands, runner=run)
        progress.estimate()
        for name, command in zip(copied, commands):
            verify()
            print(f"Copying {name!r}", flush=True)
            progress.copy(command)
            verify()
            publish_noreplace(staging, destination, name)
        progress.finish()
        run(["btrfs", "filesystem", "sync", str(destination)])
        staging.rmdir()
    except (InspectionError, RotationSourceError, RotationDiskError, ExternalCopyError, JournalError, guard.GuardError,
            OSError, KeyboardInterrupt) as exc:
        raise InspectionError(
            f"Restore copy incomplete: {exc}; some entries may already be published. "
            f"Inspect the destination and retained staging directory {staging} before retrying"
        ) from exc
    print("Copy completed; skipped entries were not changed. Test a Duplicati restore separately.")


def restore_disk(disk_uuid, mount, config_path, requested_destination, allow_unverified=False):
    config = load_config(config_path)
    matches = [disk for disk in config["disks"] if disk["luks_uuid"] == disk_uuid]
    if len(matches) != 1:
        raise InspectionError("Disk must occur exactly once in rotation configuration")
    record = matches[0]
    state = Path(config["state_directory"])
    with operation_lock(state):
        if os.path.lexists(state / "source-operation.json"):
            raise InspectionError("Unresolved rotation transaction or source operation; investigate first")
        journal_path = state / "rotation.json"
        try:
            os.lstat(journal_path)
        except FileNotFoundError:
            journal, disk = None, None
        else:
            journal = RotationJournal(state).status()
            if journal["transaction"] is not None:
                raise InspectionError("Unresolved rotation transaction or source operation; investigate first")
            disk = journal["disks"].get(disk_uuid)
        guard.load_manager_configuration()
        mounts = guard.check_configuration()
        guard.check_mounts({"/backup-repositories": mounts["/backup-repositories"]})
        guard.check_containers(guard.running_containers(), mounts)
        bind_root = Path(mounts["/backup-repositories"][0])
        destination = requested_destination if requested_destination is not None else bind_root
        trusted_directory(bind_root)
        trusted_directory(destination)
        if destination != bind_root and bind_root not in destination.parents:
            raise InspectionError("Destination must be inside the configured repository bind")
        if (mount == destination or mount in destination.parents or destination in mount.parents):
            raise InspectionError("Inspection mount and destination must not overlap")
        reject_nested_mounts(bind_root)
        source = mount / "current"
        mapper = mapping(disk_uuid)[1]
        device, _ = verify_mapping(mapper, disk_uuid, record["filesystem_uuid"])
        verify_mount(mount, device, record["filesystem_uuid"])
        current_uuid = _subvolume(source)[0]
        verify_disk_journal(mount, record, current_uuid)
        if (disk is None or disk["filesystem"] != record["filesystem_uuid"]
                or disk["current"] != current_uuid):
            if not allow_unverified:
                raise InspectionError("Rotation journal is missing or does not authorize this disk; investigate first")
            confirm_unverified_state(disk_uuid, record["filesystem_uuid"], current_uuid,
                                     "Rotation journal is missing or does not authorize this disk.")

        def verify():
            if os.path.lexists(state / "source-operation.json"):
                raise InspectionError("An unresolved source operation appeared")
            if journal is None:
                if os.path.lexists(journal_path):
                    raise InspectionError("Rotation journal appeared during restore")
            elif RotationJournal(state).status() != journal:
                raise InspectionError("Rotation journal changed during restore")
            device, _ = verify_mapping(mapper, disk_uuid, record["filesystem_uuid"])
            verify_mount(mount, device, record["filesystem_uuid"])
            if _subvolume(source)[0] != current_uuid:
                raise InspectionError("Source subvolume UUID changed during restore")
            verify_disk_journal(mount, record, current_uuid)
            trusted_directory(destination)
            guard.check_mounts({"/backup-repositories": mounts["/backup-repositories"]})
            reject_nested_mounts(bind_root)

        verify()
        copied, skipped = plan_restore(source, destination)
        confirm_restore(source, destination, bind_root, copied, skipped)
        verify()
        if plan_restore(source, destination) != (copied, skipped):
            raise InspectionError("Restore source or destination changed during confirmation")
        copy_entries(source, destination, copied, verify)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Stop rotation and other disk users during inspection. Use the enrolled configuration "
        "by default. Without it, use --rescue-passphrase on mount and confirm the discovered "
        "filesystem UUID interactively, or supply --filesystem-uuid for mount and unmount. "
        "Mount points must already exist and be empty."
    ))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list block devices, serials, filesystems, UUIDs and mounts")
    for action in ("mount", "unmount"):
        sub = commands.add_parser(action, help=f"{action} a rotation disk")
        sub.add_argument("disk_uuid", help="enrolled LUKS UUID")
        sub.add_argument("target", type=Path, help="existing absolute inspection mount point")
        sub.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="rotation configuration")
        sub.add_argument("--filesystem-uuid", help="expected Btrfs UUID, for recovery without configuration")
        if action == "mount":
            sub.add_argument("--rescue-passphrase", action="store_true", help="prompt for the LUKS recovery passphrase")
    restore = commands.add_parser("restore", help="copy inspected repositories to the configured internal bind")
    restore.add_argument("disk_uuid", help="enrolled LUKS UUID")
    restore.add_argument("target", type=Path, help="existing read-only inspection mount point")
    restore.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="rotation configuration")
    restore.add_argument("--destination", type=Path, help="existing directory inside the configured repository bind")
    restore.add_argument("--allow-unverified-state", action="store_true",
                         help="interactively accept a missing or unrecognized journal after independent inspection")
    args = parser.parse_args()
    try:
        if args.command == "list":
            print(list_devices(), end="")
            return 0
        if os.geteuid() != 0:
            raise InspectionError("Run mount, unmount and restore as root")
        canonical_uuid(args.disk_uuid, "LUKS")
        if args.command == "restore":
            restore_disk(args.disk_uuid, args.target, args.config, args.destination, args.allow_unverified_state)
            return 0
        if args.filesystem_uuid is not None:
            filesystem = canonical_uuid(args.filesystem_uuid, "filesystem")
            if args.command == "mount" and not args.rescue_passphrase:
                raise InspectionError("--filesystem-uuid without configuration requires --rescue-passphrase")
            key = None
        else:
            try:
                os.lstat(args.config)
            except FileNotFoundError:
                if args.command == "mount" and not args.rescue_passphrase:
                    raise InspectionError("Rotation configuration is missing; use --rescue-passphrase")
                print("WARNING: rotation configuration missing; filesystem UUID requires confirmation.",
                      file=sys.stderr)
                filesystem, key = None, None
            else:
                filesystem, key = enrollment(args.config, args.disk_uuid)
        if args.command == "mount":
            mount_disk(args.disk_uuid, args.target, filesystem, None if args.rescue_passphrase else key)
        else:
            unmount_disk(args.disk_uuid, args.target, filesystem)
    except (InspectionError, RotationDiskError, ExternalCopyError, ManualRotationError,
            JournalError, RotationSourceError, guard.GuardError, OSError, KeyboardInterrupt) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
