#!/usr/bin/env python3
"""Export appliance recovery material as a passphrase-encrypted archive."""

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import uuid

from rotation_disk import RotationDiskError
from rotation_journal import JournalError, RotationJournal
from rotation_manual import ManualRotationError, load_config, operation_lock


class BackupError(Exception):
    pass


def mount_identity(mount, expected_uuid):
    result = subprocess.run(
        ["findmnt", "--json", "--mountpoint", str(mount), "--output",
         "TARGET,UUID,FSTYPE,SOURCE,FSROOT"],
        text=True, capture_output=True, check=False,
    )
    if result.returncode:
        raise BackupError(f"Cannot identify destination mount: {result.stderr.strip()}")
    try:
        mounts = json.loads(result.stdout)["filesystems"]
        if len(mounts) != 1:
            raise BackupError("Destination mount is ambiguous")
        identity = mounts[0]
        if (identity["target"] != str(mount) or
                not identity["uuid"] or
                identity["uuid"].lower() != expected_uuid.lower() or
                not identity["fstype"] or not identity["source"] or
                not identity["fsroot"]):
            raise BackupError("Destination mount identity or filesystem UUID does not match")
        return identity
    except (ValueError, KeyError, TypeError) as exc:
        raise BackupError("Cannot parse destination mount identity") from exc


def collect_files(inputs, destination, destination_device):
    files = {}

    def add(path, root_device):
        metadata = path.lstat()
        if metadata.st_dev != root_device:
            raise BackupError(f"Input crosses a filesystem boundary: {path}")
        if metadata.st_dev == destination_device:
            raise BackupError(f"Input is on the destination filesystem: {path}")
        if stat.S_ISLNK(metadata.st_mode):
            raise BackupError(f"Symbolic links are not supported: {path}")
        if stat.S_ISREG(metadata.st_mode):
            files[path] = metadata
        elif stat.S_ISDIR(metadata.st_mode):
            for child in path.iterdir():
                add(child, root_device)
        else:
            raise BackupError(f"Input is not a regular file or directory: {path}")

    for path in inputs:
        if not path.is_absolute() or ".." in path.parts or path == Path("/"):
            raise BackupError(f"Input must be an absolute, non-root path without '..': {path}")
        if path.resolve(strict=True) != path:
            raise BackupError(f"Input path must not contain symbolic links: {path}")
        if path == destination or path in destination.parents or destination in path.parents:
            raise BackupError("The destination and input paths must not overlap")
        metadata = path.lstat()
        before = len(files)
        add(path, metadata.st_dev)
        if len(files) == before and not any(existing == path or path in existing.parents for existing in files):
            raise BackupError(f"Input contains no regular files: {path}")
    return dict(sorted(files.items()))


def start_gpg(operation, passphrase, *, stdin, stdout):
    read_fd, write_fd = os.pipe()
    try:
        command = [
            "gpg", "--no-options", "--batch", "--no-tty", "--no-symkey-cache",
            "--pinentry-mode", "loopback", "--passphrase-fd", str(read_fd),
        ]
        if operation == "encrypt":
            command += ["--cipher-algo", "AES256", "--symmetric"]
        else:
            command += ["--decrypt"]
        try:
            process = subprocess.Popen(
                command, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE,
                pass_fds=(read_fd,),
            )
        except OSError:
            os.close(write_fd)
            raise
    finally:
        os.close(read_fd)
    try:
        with os.fdopen(write_fd, "wb") as stream:
            stream.write(passphrase + b"\n")
    except OSError:
        process.kill()
        process.communicate()
        raise
    return process


def finish_gpg(process):
    _, stderr = process.communicate()
    if process.returncode:
        raise BackupError(f"GnuPG failed with status {process.returncode}: {stderr.decode(errors='replace').strip()}")


class HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size=-1):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def encrypt_archive(output, files, passphrase):
    process = start_gpg("encrypt", passphrase, stdin=subprocess.PIPE, stdout=output)
    hashes = {}
    try:
        with tarfile.open(fileobj=process.stdin, mode="w|") as archive:
            for path, original in files.items():
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as stream:
                    metadata = os.fstat(stream.fileno())
                    if not stat.S_ISREG(metadata.st_mode):
                        raise BackupError(f"Input is no longer a regular file: {path}")
                    if (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns) != (
                            original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns):
                        raise BackupError(f"Input changed during backup: {path}")
                    info = tarfile.TarInfo("root/" + str(path).lstrip("/"))
                    info.size = metadata.st_size
                    info.mode = 0o600
                    info.mtime = int(metadata.st_mtime)
                    reader = HashingReader(stream)
                    archive.addfile(info, reader)
                    after = os.fstat(stream.fileno())
                    if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                            metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns):
                        raise BackupError(f"Input changed during backup: {path}")
                    hashes[info.name] = reader.digest.hexdigest()
        process.stdin.close()
        process.stdin = None
        finish_gpg(process)
        return hashes
    except (OSError, tarfile.TarError, BackupError, KeyboardInterrupt):
        if process.poll() is None:
            process.kill()
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
            process.stdin = None
        process.communicate()
        raise


def verify_archive(archive_file, passphrase, expected):
    archive_file.seek(0)
    process = start_gpg("decrypt", passphrase, stdin=archive_file, stdout=subprocess.PIPE)
    found = {}
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                if not member.isfile() or member.name not in expected or member.name in found:
                    raise BackupError("Unexpected archive member")
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise BackupError("Cannot read archive member")
                digest = hashlib.sha256()
                while True:
                    data = extracted.read(1024 * 1024)
                    if not data:
                        break
                    digest.update(data)
                found[member.name] = digest.hexdigest()
        while process.stdout.read(1024 * 1024):
            pass
        process.stdout.close()
        process.stdout = None
        finish_gpg(process)
    except (OSError, tarfile.TarError, BackupError, KeyboardInterrupt):
        if process.poll() is None:
            process.kill()
        process.communicate()
        raise
    if found != expected:
        raise BackupError("Decrypted archive content verification failed")


def backup(mount, expected_uuid, inputs, passphrase):
    mount = mount.resolve(strict=True)
    if mount == Path("/") or not mount.is_dir():
        raise BackupError("Destination must be a non-root mount point")
    identity = mount_identity(mount, expected_uuid)
    directory = os.open(mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = f".recovery-material-{uuid.uuid4().hex}.tmp"
    final = f"recovery-material-{uuid.uuid4().hex}.tar.gpg"
    created = False
    try:
        directory_info = os.fstat(directory)
        if directory_info.st_dev != mount.stat().st_dev:
            raise BackupError("Destination mount changed")
        if directory_info.st_uid != os.geteuid() or stat.S_IMODE(directory_info.st_mode) & 0o022:
            raise BackupError("Destination mount must be owned by the current user and not group/world writable")
        files = collect_files(inputs, mount, directory_info.st_dev)
        fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        created = True
        with os.fdopen(fd, "w+b") as output:
            hashes = encrypt_archive(output, files, passphrase)
            output.flush()
            os.fsync(output.fileno())
            verify_archive(output, passphrase, hashes)
        if mount_identity(mount, expected_uuid) != identity or os.fstat(directory).st_dev != mount.stat().st_dev:
            raise BackupError("Destination mount changed during backup")
        os.link(temporary, final, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.unlink(temporary, dir_fd=directory)
        created = False
        os.fsync(directory)
        return mount / final
    finally:
        if created:
            os.unlink(temporary, dir_fd=directory)
        os.close(directory)


def recovery_inputs(args):
    manager_config = args.config_dir / "configs/manager.json"
    required = [args.rotation_config, args.config_dir / "compose.yaml",
                args.config_dir / "configs/compose.env", manager_config, args.settings_key]
    for path in required:
        if not path.is_file() or path.stat().st_size == 0:
            raise BackupError(f"Required file is missing or empty: {path}")
    try:
        manager = json.loads(manager_config.read_text(encoding="utf-8"))
        if not isinstance(manager, dict) or manager.get("settings_key") != str(args.settings_key):
            raise BackupError("Settings key does not match manager configuration")
    except (ValueError, UnicodeError) as exc:
        raise BackupError(f"Invalid manager configuration: {exc}") from exc
    rotation = load_config(args.rotation_config)
    for disk in rotation["disks"]:
        key = Path(disk["key_file"])
        if not key.is_relative_to(args.key_dir) or not key.is_file() or key.stat().st_size == 0:
            raise BackupError(f"Enrolled disk key is missing or outside key directory: {key}")
    ca = Path(rotation["api"]["ca_file"])
    journal = Path(rotation["state_directory"]) / "rotation.json"
    for path in (ca, journal):
        if not path.is_file() or path.stat().st_size == 0:
            raise BackupError(f"Required file is missing or empty: {path}")
    inputs = [args.key_dir, *required, ca, journal, *args.include]
    marker = journal.parent / "source-operation.json"
    if os.path.lexists(marker):
        inputs.append(marker)
    return inputs, journal.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", type=Path, required=True, help="exact mount point of the separate backup device")
    parser.add_argument("--filesystem-uuid", required=True, help="expected filesystem UUID of that device")
    parser.add_argument("--key-dir", type=Path, default=Path("/etc/duplicati-backup/private/rotation"),
                        help="rotation host-key directory")
    parser.add_argument("--rotation-config", type=Path, default=Path("/etc/duplicati-backup/rotation.json"),
                        help="rotation JSON configuration")
    parser.add_argument("--config-dir", type=Path, default=Path("/etc/duplicati-backup"),
                        help="directory containing installed compose.yaml, configs/compose.env and configs/manager.json")
    parser.add_argument("--settings-key", type=Path, default=Path("/etc/duplicati-backup/private/duplicati-settings.key"),
                        help="Duplicati settings encryption key file")
    parser.add_argument("--include", type=Path, action="append", default=[],
                        help="additional absolute file or directory to include (repeatable; no symlinks)")
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise BackupError("Run as root to read all recovery material")
        if not sys.stdin.isatty():
            raise BackupError("An interactive terminal is required")
        if not args.filesystem_uuid.strip():
            raise BackupError("Filesystem UUID cannot be empty")
        inputs, state_directory = recovery_inputs(args)
        first = getpass.getpass("Independent archive passphrase: ")
        second = getpass.getpass("Confirm archive passphrase: ")
        if not first or first != second or any(char in first for char in "\n\r\0") or len(first.encode()) > 1024:
            raise BackupError("Passphrases must match, be nonempty and contain no newline (maximum 1024 bytes)")
        with operation_lock(state_directory):
            inputs, locked_state = recovery_inputs(args)
            if locked_state != state_directory:
                raise BackupError("Rotation state directory changed during recovery export")
            RotationJournal(state_directory).status()
            result = backup(args.mount, args.filesystem_uuid, inputs, first.encode())
        print(f"Encrypted archive verified and saved: {result}")
        return 0
    except (BackupError, ManualRotationError, RotationDiskError, JournalError,
            OSError, tarfile.TarError, EOFError, KeyboardInterrupt) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
