#!/usr/bin/env python3
"""List, mount or unmount an encrypted rotation disk for read-only inspection."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import uuid

from rotation_disk import RotationDiskError, _private_file, _unmounted_empty, find_enrolled_disk
from rotation_external import ExternalCopyError, run


DEFAULT_CONFIG = Path("/etc/duplicati-backup-rotation/rotation.json")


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
        if filesystem != filesystem_uuid:
            raise InspectionError("Inspection mapping has the wrong filesystem UUID")
        return info.st_rdev
    except OSError as exc:
        raise InspectionError(f"Cannot inspect mapping: {exc}") from exc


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
        device = verify_mapping(mapper, disk_uuid, filesystem_uuid)
        run(["mount", "-t", "btrfs", "-o", "ro,rescue=nologreplay,subvolid=5,nosuid,nodev",
             str(mapper), str(target)])
        verify_mount(target, device, filesystem_uuid)
    except (ExternalCopyError, InspectionError, OSError, KeyboardInterrupt) as exc:
        raise InspectionError(f"{exc}; inspect the mapping and mount before retrying or cleanup") from exc
    print(f"Mounted read-only at {target}; inspect {target / 'current'}")


def unmount_disk(disk_uuid, target, filesystem_uuid):
    name, mapper = mapping(disk_uuid)
    device = verify_mapping(mapper, disk_uuid, filesystem_uuid)
    verify_mount(target, device, filesystem_uuid)
    try:
        run(["umount", str(target)])
        _unmounted_empty(target)
        verify_mapping(mapper, disk_uuid, filesystem_uuid)
        run(["cryptsetup", "close", name])
    except (ExternalCopyError, InspectionError, RotationDiskError, KeyboardInterrupt) as exc:
        raise InspectionError(f"{exc}; inspect mount and mapping before continuing") from exc
    print("Inspection disk unmounted and mapping closed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Stop rotation and other disk users during inspection. Use the enrolled configuration "
        "by default. Without it, use --rescue-passphrase and --filesystem-uuid on mount, "
        "and the same --filesystem-uuid on unmount. Mount points must already exist and be empty."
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
    args = parser.parse_args()
    try:
        if args.command == "list":
            print(run(["lsblk", "-o", "NAME,SERIAL,FSTYPE,UUID,MOUNTPOINTS"]), end="")
            return 0
        if os.geteuid() != 0:
            raise InspectionError("Run mount and unmount as root")
        canonical_uuid(args.disk_uuid, "LUKS")
        if args.filesystem_uuid is not None:
            filesystem = canonical_uuid(args.filesystem_uuid, "filesystem")
            if args.command == "mount" and not args.rescue_passphrase:
                raise InspectionError("--filesystem-uuid without configuration requires --rescue-passphrase")
            key = None
        else:
            filesystem, key = enrollment(args.config, args.disk_uuid)
        if args.command == "mount":
            mount_disk(args.disk_uuid, args.target, filesystem, None if args.rescue_passphrase else key)
        else:
            unmount_disk(args.disk_uuid, args.target, filesystem)
    except (InspectionError, RotationDiskError, ExternalCopyError, OSError, KeyboardInterrupt) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
