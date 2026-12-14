#!/usr/bin/env python3
"""Open one enrolled rotation disk for a manually controlled run."""

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys

from prepare_rotation_disk import PreparationError, get_disk
from rotation_external import BtrfsExternal, ExternalCopyError, run


class RotationDiskError(Exception):
    pass


LOG = logging.getLogger(__name__)


def list_devices():
    return run(["lsblk", "-o", "NAME,SERIAL,FSTYPE,UUID,MOUNTPOINTS"])


def _private_file(path):
    try:
        if Path(path).resolve(strict=True) != Path(path):
            raise RotationDiskError("Private file path must not contain symlinks")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0
                    or stat.S_IMODE(metadata.st_mode) & 0o077 or metadata.st_nlink != 1):
                raise RotationDiskError("Disk key must be a root-owned private regular file")
        finally:
            os.close(fd)
        for parent in Path(path).parents:
            metadata = parent.stat()
            if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0
                    or stat.S_IMODE(metadata.st_mode) & 0o022):
                raise RotationDiskError(f"Untrusted disk key parent: {parent}")
    except OSError as exc:
        raise RotationDiskError(f"Cannot inspect disk key: {exc}") from exc


def _unmounted_empty(path):
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise RotationDiskError("External mount must be an existing absolute path without symlinks")
        for directory in (path, *path.parents):
            metadata = directory.stat()
            if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0
                    or stat.S_IMODE(metadata.st_mode) & 0o022):
                raise RotationDiskError(f"Untrusted external mount or parent: {directory}")
        result = subprocess.run(
            ["findmnt", "--mountpoint", str(path), "--noheadings"],
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
            text=True, capture_output=True, check=False,
        )
        if result.returncode not in (0, 1):
            raise RotationDiskError(f"Cannot inspect external mount: {result.stderr.strip()}")
        if result.returncode == 0:
            raise RotationDiskError("External mount is already mounted")
        with os.scandir(path) as entries:
            if next(entries, None) is not None:
                raise RotationDiskError("External mount directory is not empty")
    except OSError as exc:
        raise RotationDiskError(f"Cannot inspect external mount directory: {exc}") from exc


def find_enrolled_disk(luks_uuid):
    try:
        data = json.loads(run([
            "lsblk", "--json", "--list", "--paths", "--output", "PATH,TYPE,FSTYPE,UUID",
        ]))
        devices = data["blockdevices"]
        if not isinstance(devices, list):
            raise ValueError("invalid device list")
        matches = [item for item in devices if item.get("uuid") == luks_uuid]
        if len(matches) != 1 or matches[0].get("type") != "disk" or matches[0].get("fstype") != "crypto_LUKS":
            raise RotationDiskError("Enrolled LUKS UUID is absent, duplicated, or not a whole LUKS disk")
        path, details = get_disk(matches[0]["path"])
        if details.get("uuid") != luks_uuid or details.get("fstype") != "crypto_LUKS":
            raise RotationDiskError("Selected disk identity changed")
        if run(["cryptsetup", "luksUUID", path]).strip() != luks_uuid:
            raise RotationDiskError("LUKS UUID verification failed")
        return path, details
    except (ExternalCopyError, PreparationError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RotationDiskError(f"Cannot identify enrolled disk: {exc}") from exc


@contextmanager
def mounted_disk(record, mount):
    """Yield a verified disk; leave ambiguous mounts or mappings for inspection."""
    mount = Path(mount)
    key = Path(record["key_file"])
    if not key.is_absolute():
        raise RotationDiskError("Disk key path must be absolute")
    _private_file(key)
    _unmounted_empty(mount)
    path, details = find_enrolled_disk(record["luks_uuid"])
    mapper_name = "duplicati-rotation-" + record["luks_uuid"]
    mapper = Path("/dev/mapper") / mapper_name
    if os.path.lexists(mapper):
        raise RotationDiskError("Rotation mapper already exists; inspect it before continuing")
    checked_path, checked = find_enrolled_disk(record["luks_uuid"])
    if (path, details) != (checked_path, checked):
        raise RotationDiskError("Disk changed before opening")
    try:
        LOG.info("Opening enrolled disk %s", record["luks_uuid"])
        run(["cryptsetup", "open", "--key-file", str(key), path, mapper_name])
    except ExternalCopyError as exc:
        raise RotationDiskError(f"Disk open failed; inspect any mapping before retrying: {exc}") from exc
    mounted = False
    ambiguous_mount = False
    try:
        disk = BtrfsExternal(mount, mapper, record["filesystem_uuid"])
        observed = run(["blkid", "--probe", "--output", "value", "--match-tag", "UUID", str(mapper)]).strip()
        if observed != record["filesystem_uuid"]:
            raise RotationDiskError("Unlocked filesystem UUID does not match enrollment")
        try:
            LOG.info("Mounting verified external filesystem at %s", mount)
            run(["mount", "-t", "btrfs", "-o", "subvolid=5,nosuid,nodev", str(mapper), str(mount)])
        except ExternalCopyError as exc:
            ambiguous_mount = True
            raise RotationDiskError(f"Mount failed; inspect the mount and mapping before retrying: {exc}") from exc
        mounted = True
        disk.verify()
        yield disk
    except ExternalCopyError as exc:
        raise RotationDiskError(str(exc)) from exc
    finally:
        original = sys.exc_info()[1]
        try:
            if mounted:
                disk.verify()
                LOG.info("Unmounting external filesystem")
                run(["umount", str(mount)])
                _unmounted_empty(mount)
                mounted = False
            if not ambiguous_mount:
                LOG.info("Closing external disk mapping")
                run(["cryptsetup", "close", mapper_name])
        except (ExternalCopyError, RotationDiskError) as exc:
            prefix = f"{original}; " if original is not None else ""
            raise RotationDiskError(f"{prefix}disk cleanup failed; inspect mount and mapping: {exc}") from exc
