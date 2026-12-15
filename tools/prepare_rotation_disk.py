#!/usr/bin/env python3
"""Prepare and enroll an explicitly selected whole external backup disk."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import uuid

from rotation_disk_journal import DiskJournalError, SUBVOLUME, initialize


class PreparationError(Exception):
    pass


def run(args, *, capture=True):
    try:
        result = subprocess.run(
            args, check=False, text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
    except OSError as exc:
        raise PreparationError(f"Unable to run {args[0]}: {exc}") from exc
    if result.returncode:
        detail = f": {result.stderr.strip()}" if capture and result.stderr else ""
        raise PreparationError(f"{args[0]} failed with status {result.returncode}{detail}")
    return result.stdout.strip() if capture else ""


def get_disk(path):
    if not path.startswith("/dev/"):
        raise PreparationError("Select an absolute whole-disk path under /dev")
    resolved = os.path.realpath(path)
    if not resolved.startswith("/dev/"):
        raise PreparationError("Disk resolves outside /dev")
    try:
        metadata = os.stat(resolved)
        if not stat.S_ISBLK(metadata.st_mode):
            raise PreparationError("Selected path is not a block device")
    except OSError as exc:
        raise PreparationError(f"Cannot inspect selected disk: {exc}") from exc
    try:
        output = run([
            "lsblk", "--json", "--tree", "--paths", "--output",
            "PATH,TYPE,SIZE,FSTYPE,UUID,MOUNTPOINTS,MAJ:MIN,SERIAL,WWN", resolved,
        ])
        devices = json.loads(output)["blockdevices"]
        if len(devices) != 1 or devices[0]["path"] != resolved:
            raise PreparationError("Cannot uniquely identify the selected disk")
        device = devices[0]
        if device["type"] != "disk":
            raise PreparationError("Only a whole disk can be prepared")
        if device.get("maj:min") != f"{os.major(metadata.st_rdev)}:{os.minor(metadata.st_rdev)}":
            raise PreparationError("Disk device identity is inconsistent")
        if not device.get("serial") and not device.get("wwn"):
            raise PreparationError("Disk has no serial number or WWN; identity is ambiguous")
        mountpoints = device["mountpoints"]
        if not isinstance(mountpoints, list) or any(
                point is not None and not isinstance(point, str) for point in mountpoints):
            raise PreparationError("Cannot determine disk mount status")
        if any(mountpoints) or device.get("children"):
            raise PreparationError("Disk is mounted, in use, partitioned, or has dependent devices")
        return resolved, device
    except (ValueError, KeyError, TypeError) as exc:
        raise PreparationError("Cannot parse disk information") from exc


def load_config(path):
    try:
        with path.open(encoding="utf-8") as file:
            config = json.load(file)
    except (OSError, ValueError) as exc:
        raise PreparationError(f"Cannot read rotation configuration: {exc}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("disks"), list):
        raise PreparationError("Rotation configuration must contain a disks array")
    return config


def write_config(path, config):
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".rotation-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump(config, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise PreparationError(f"Cannot save rotation configuration: {exc}") from exc
    finally:
        if temporary is not None:
            os.unlink(temporary)


def read_uuid(value, description):
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        raise PreparationError(f"Invalid {description} UUID") from exc
    return str(parsed)


def subvolume_uuid(path):
    output = run(["btrfs", "subvolume", "show", str(path)])
    match = re.search(r"^\s*UUID:\s*(\S+)\s*$", output, re.MULTILINE)
    if not match:
        raise PreparationError("Cannot determine Btrfs subvolume UUID")
    return read_uuid(match.group(1), "subvolume")


def prepare(disk, config_path, key_dir):
    if os.geteuid() != 0:
        raise PreparationError("Run as root")
    if not sys.stdin.isatty():
        raise PreparationError("An interactive terminal is required for confirmation and recovery passphrase")
    config = load_config(config_path)
    path, info = get_disk(disk)
    print("WARNING: all data and the partition table on this entire disk will be destroyed.")
    print(json.dumps(info, indent=2))
    print(f"Configuration: {config_path}")
    confirmation = input(f"Type the exact device path {path} to continue: ")
    if confirmation != path:
        raise PreparationError("Confirmation did not match; nothing was formatted")
    checked_path, checked_info = get_disk(path)
    if checked_path != path or checked_info != info:
        raise PreparationError("Disk identity changed; refusing to format")
    if not key_dir.is_dir():
        raise PreparationError(f"Key directory does not exist: {key_dir}")
    metadata = key_dir.stat()
    if metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise PreparationError("Key directory must be root-owned and inaccessible to others")
    key_path = key_dir / f"rotation-{uuid.uuid4()}.key"
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(secrets.token_bytes(64))
            file.flush()
            os.fsync(file.fileno())
        directory_fd = os.open(key_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise PreparationError(f"Cannot create unlock key: {exc}") from exc

    print(f"Host key created at {key_path}; preserve a separately secured copy.")
    mapper = f"duplicati-prep-{uuid.uuid4().hex}"
    mapped = f"/dev/mapper/{mapper}"
    opened = False
    mounted = False
    try:
        run(["cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode", "--key-file", str(key_path), path])
        luks_uuid = read_uuid(run(["cryptsetup", "luksUUID", path]), "LUKS")
        print("Set a separate recovery passphrase; keep it off-site.")
        run(["cryptsetup", "luksAddKey", "--key-file", str(key_path), path], capture=False)
        run(["cryptsetup", "open", "--key-file", str(key_path), path, mapper])
        opened = True
        run(["mkfs.btrfs", mapped])
        fs_uuid = read_uuid(run(["blkid", "--probe", "--output", "value", "--match-tag", "UUID", mapped]), "filesystem")
        directory = tempfile.mkdtemp(prefix="duplicati-prepare-")
        try:
            run(["mount", "-t", "btrfs", "-o", "subvolid=5", mapped, directory])
            mounted = True
            current = Path(directory) / "current"
            run(["btrfs", "subvolume", "create", str(current)])
            current_uuid = subvolume_uuid(current)
            journal = Path(directory) / SUBVOLUME
            run(["btrfs", "subvolume", "create", str(journal)])
            journal.chmod(0o700)
            journal_uuid = subvolume_uuid(journal)
            initialize(journal, luks_uuid, fs_uuid, journal_uuid, current_uuid)
            run(["btrfs", "filesystem", "sync", directory])
        finally:
            if mounted:
                run(["umount", directory])
                mounted = False
            os.rmdir(directory)
        if any(isinstance(disk, dict) and disk.get("luks_uuid") == luks_uuid for disk in config["disks"]):
            raise PreparationError("LUKS UUID is already enrolled")
        config["disks"].append({
            "luks_uuid": luks_uuid,
            "filesystem_uuid": fs_uuid,
            "subvolume_uuid": current_uuid,
            "journal_subvolume_uuid": journal_uuid,
            "key_file": str(key_path),
        })
        write_config(config_path, config)
    except (PreparationError, DiskJournalError, OSError, KeyboardInterrupt) as exc:
        raise PreparationError(
            f"{exc}. Preparation may be incomplete; key retained at {key_path}. Inspect the disk before retrying"
        ) from exc
    finally:
        if opened and not mounted:
            run(["cryptsetup", "close", mapper])
    print(f"Enrolled LUKS UUID {luks_uuid}; retain the recovery passphrase and key separately.")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Storage layout created by this prototype:
  entire dedicated disk (all existing data and its partition table are destroyed)
    LUKS2 encrypted container
      unlocked device-mapper device
        Btrfs filesystem and its top-level subvolume (ID 5)
          current/  Btrfs subvolume for the external backup repository
          journal/  Btrfs subvolume for rotation status and journal snapshots

The helper does not create partitions and refuses partitions and disks with
partitions or other dependent devices. It refuses mounted disks, swap and disks
without an observable serial number or WWN. Verify the identity independently.
It creates a per-disk host key, prompts for a separate recovery passphrase,
temporarily mounts the filesystem, and records the LUKS, filesystem and
current- and journal-subvolume UUIDs in the configuration.

Scheduled rotation is not implemented. Stop the manager before preparation.
Use this prototype only with
disposable test disks; do not rely on it for production backups.""",
    )
    parser.add_argument("disk", help="unmounted whole disk without partitions to erase and prepare")
    parser.add_argument("--config", type=Path, default=Path("/etc/duplicati-backup/rotation.json"),
                        help="existing rotation JSON configuration")
    parser.add_argument("--key-dir", type=Path, default=Path("/etc/duplicati-backup/private/rotation"),
                        help="existing root-owned private directory for per-disk keys")
    args = parser.parse_args()
    from duplicati_controller import ownership
    from duplicati_manager import GuardError
    try:
        with ownership():
            prepare(args.disk, args.config, args.key_dir)
    except (PreparationError, GuardError, OSError, EOFError, KeyboardInterrupt) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
