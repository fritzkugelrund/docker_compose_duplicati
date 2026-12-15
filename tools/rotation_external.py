#!/usr/bin/env python3
"""External-copy prototype; the caller must provide locking and a verified source."""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import uuid

from rotation_journal import JournalError
from rotation_disk_journal import SUBVOLUME as JOURNAL_SUBVOLUME


CURRENT = "current"
PREVIOUS = ".rotation-previous"
REPLACEMENT = ".rotation-replacement"
DIRTY = ".rotation-dirty"
NAMES = (CURRENT, PREVIOUS, REPLACEMENT, DIRTY)


class ExternalCopyError(Exception):
    pass


class Subvolume(NamedTuple):
    uuid: str
    parent: str | None
    readonly: bool


def _uuid(value):
    try:
        normalized = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ExternalCopyError("Invalid Btrfs UUID") from exc
    if normalized != value:
        raise ExternalCopyError("Btrfs UUID is not canonical")
    return normalized


def run(args, *, timeout=120):
    try:
        result = subprocess.run(
            args, check=False, text=True, capture_output=True,
            timeout=timeout,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/root"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExternalCopyError(f"Cannot execute {args[0]}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip()
        raise ExternalCopyError(
            f"{args[0]} failed with status {result.returncode}" + (f": {detail}" if detail else "")
        )
    return result.stdout


class RsyncProgress:
    """Estimate and report logical transferred bytes across rsync operations."""

    def __init__(self, commands, *, runner=run):
        self.commands = commands
        self.runner = runner
        self.total = 0
        self.completed = 0
        self.started = None
        self.last_report = 0

    @staticmethod
    def _options(command, *options):
        index = command.index("--")
        return command[:index] + list(options) + command[index:]

    @staticmethod
    def _size(line):
        match = re.fullmatch(r"Total transferred file size: ([0-9,]+) bytes", line.strip())
        return int(match.group(1).replace(",", "")) if match else None

    def estimate(self):
        print("Estimating data to transfer; this may take some time...", file=sys.stderr, flush=True)
        for command in self.commands:
            command = self._options(command, "--dry-run", "--stats", "--no-inc-recursive")
            output = self.runner(command, timeout=None) if self.runner is run else self.runner(command)
            sizes = [size for line in output.splitlines() if (size := self._size(line)) is not None]
            if len(sizes) != 1:
                raise ExternalCopyError("Cannot determine rsync transfer estimate")
            self.total += sizes[0]
        self.started = time.monotonic()
        self._report(0, force=True)

    def _report(self, current, *, force=False):
        now = time.monotonic()
        if not force and now - self.last_report < 1:
            return
        self.last_report = now
        percent = min(99, (self.completed + current) * 100 // self.total) if self.total else 0
        ending = "\r" if sys.stderr.isatty() else "\n"
        bar = "#" * (percent // 5) + "-" * (20 - percent // 5)
        print(f"Copy progress: [{bar}] {percent:3d}% (estimated)",
              end=ending, file=sys.stderr, flush=True)

    def copy(self, command):
        args = self._options(command, "--info=progress2", "--no-human-readable",
                             "--out-format=", "--stats", "--no-inc-recursive")
        size = None
        buffer = b""
        try:
            with tempfile.TemporaryFile() as errors:
                with subprocess.Popen(
                    args, stdout=subprocess.PIPE, stderr=errors,
                    env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/root"},
                ) as process:
                    try:
                        while chunk := os.read(process.stdout.fileno(), 65536):
                            buffer += chunk
                            lines = re.split(b"[\r\n]", buffer)
                            buffer = lines.pop()
                            for raw in lines:
                                line = raw.decode("utf-8", errors="replace")
                                match = re.match(r"\s*([0-9,]+)B?\s+[0-9]+%", line)
                                if match:
                                    self._report(int(match.group(1).replace(",", "")))
                                observed = self._size(line)
                                if observed is not None:
                                    size = observed
                        status = process.wait()
                    except (OSError, KeyboardInterrupt):
                        if process.poll() is None:
                            process.terminate()
                        raise
                errors.seek(0)
                detail = errors.read().decode("utf-8", errors="replace").strip()
                if status:
                    raise ExternalCopyError(
                        f"rsync failed with status {status}" + (f": {detail}" if detail else "")
                    )
                if detail:
                    print(detail, file=sys.stderr, flush=True)
        except OSError as exc:
            raise ExternalCopyError(f"Cannot execute or read rsync: {exc}") from exc
        if size is None:
            raise ExternalCopyError("Cannot determine rsync transferred file size")
        self.completed += size
        self._report(0)

    def finish(self):
        elapsed = time.monotonic() - self.started
        speed = self.completed / 1_000_000 / elapsed if elapsed > 0 else 0
        print(f"Copy progress: [{'#' * 20}] 100% | average: {speed:.2f} MB/s",
              file=sys.stderr, flush=True)


class BtrfsExternal:
    """Operate only on a caller-verified, exclusively managed top-level mount."""

    def __init__(self, mount, mapper, filesystem_uuid):
        self.mount = Path(mount)
        self.mapper = Path(mapper)
        self.filesystem_uuid = _uuid(filesystem_uuid)
        if not self.mount.is_absolute() or not self.mapper.is_absolute():
            raise ExternalCopyError("External mount and mapper must be absolute")

    def verify(self):
        try:
            if self.mount.resolve(strict=True) != self.mount:
                raise ExternalCopyError("External mount must not contain symlinks or relative components")
            for path in (self.mount, *self.mount.parents):
                metadata = path.stat()
                if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0
                        or stat.S_IMODE(metadata.st_mode) & 0o022):
                    raise ExternalCopyError(f"Untrusted external mount or parent: {path}")
            mapper = self.mapper.stat()
            if not stat.S_ISBLK(mapper.st_mode):
                raise ExternalCopyError("External mapper is not a block device")
            data = json.loads(run([
                "findmnt", "--json", "--submounts", "--mountpoint", str(self.mount),
                "--output", "TARGET,FSTYPE,UUID,FSROOT,OPTIONS,SOURCE",
            ]))
            filesystems = data["filesystems"]
            if len(filesystems) != 1:
                raise ExternalCopyError("External mount identity is ambiguous")
            item = filesystems[0]
            source = item["source"].split("[", 1)[0]
            source_stat = os.stat(source)
            if (item["target"] != str(self.mount) or item["fstype"] != "btrfs"
                    or item["uuid"] != self.filesystem_uuid or item["fsroot"] != "/"
                    or "rw" not in item["options"].split(",") or item.get("children")
                    or not stat.S_ISBLK(source_stat.st_mode)
                    or source_stat.st_rdev != mapper.st_rdev):
                raise ExternalCopyError("External mount, mapping, or filesystem identity is unexpected")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ExternalCopyError(f"Cannot verify external mount: {exc}") from exc

    def _path(self, name):
        if name not in (*NAMES, JOURNAL_SUBVOLUME):
            raise ExternalCopyError("Invalid external subvolume name")
        return self.mount / name

    def inspect(self, name):
        self.verify()
        path = self._path(name)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            self.verify()
            return None
        except OSError as exc:
            raise ExternalCopyError(f"Cannot inspect {path}: {exc}") from exc
        # verify() rejects nested mounts; Btrfs subvolume device IDs can differ.
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_ino != 256:
            raise ExternalCopyError(f"Expected a local Btrfs subvolume at {path}")
        if run(["btrfs", "subvolume", "list", "-o", str(path)]).strip():
            raise ExternalCopyError(f"Nested subvolumes are not supported in {path}")
        output = run(["btrfs", "subvolume", "show", str(path)])
        identifiers = {}
        for field in ("UUID", "Parent UUID"):
            matches = re.findall(rf"^\s*{field}:\s*(\S+)\s*$", output, re.MULTILINE)
            if len(matches) != 1:
                raise ExternalCopyError(f"Cannot determine {field} for {path}")
            identifiers[field] = matches[0]
        value = run(["btrfs", "property", "get", "-ts", str(path), "ro"]).strip()
        if value not in ("ro=true", "ro=false"):
            raise ExternalCopyError(f"Cannot determine read-only property for {path}")
        parent = identifiers["Parent UUID"]
        return Subvolume(_uuid(identifiers["UUID"]), None if parent == "-" else _uuid(parent),
                         value == "ro=true")

    def snapshot(self, source, destination, expected, readonly):
        actual = self.inspect(source)
        if actual is None or actual.uuid != expected or self.inspect(destination) is not None:
            raise ExternalCopyError("Snapshot source or destination changed")
        args = ["btrfs", "subvolume", "snapshot"]
        if readonly:
            args.append("-r")
        run(args + [str(self._path(source)), str(self._path(destination))])

    def rename(self, source, destination, expected):
        actual = self.inspect(source)
        if actual is None or actual.uuid != expected or self.inspect(destination) is not None:
            raise ExternalCopyError("Rename source or destination changed")
        try:
            os.rename(self._path(source), self._path(destination))
        except OSError as exc:
            raise ExternalCopyError(f"Cannot rename external subvolume: {exc}") from exc

    def delete(self, name, expected):
        actual = self.inspect(name)
        if actual is None or actual.uuid != expected:
            raise ExternalCopyError("Subvolume to delete changed")
        run(["btrfs", "subvolume", "delete", str(self._path(name))])

    def sync(self):
        self.verify()
        run(["btrfs", "filesystem", "sync", str(self.mount)])

    def copy(self, source, expected, *, exclude=None):
        current = self.inspect(CURRENT)
        if current is None or current.uuid != expected or current.readonly:
            raise ExternalCopyError("External current subvolume changed")
        path = Path(source)
        if not path.is_absolute() or path.is_symlink() or not path.is_dir():
            raise ExternalCopyError("Source must be a verified absolute snapshot directory")
        args = ["rsync", "--archive", "--hard-links", "--acls", "--xattrs", "--numeric-ids",
                "--delete", "--one-file-system"]
        if exclude is not None:
            if not re.fullmatch(r"\.rotation-source-[0-9a-f]{32}", exclude):
                raise ExternalCopyError("Invalid source snapshot exclusion")
            args += ["--filter", f"-s /{exclude}"]
        command = args + ["--", str(path) + "/", str(self._path(CURRENT)) + "/"]
        progress = RsyncProgress([command])
        progress.estimate()
        current = self.inspect(CURRENT)
        if current is None or current.uuid != expected or current.readonly:
            raise ExternalCopyError("External current subvolume changed")
        if path.is_symlink() or not path.is_dir():
            raise ExternalCopyError("Source must be a verified absolute snapshot directory")
        progress.copy(command)
        progress.finish()

    def copy_selected(self, source, expected, selected):
        source = Path(source)
        if (not source.is_absolute() or source.is_symlink() or not source.is_dir()
                or not selected or len(set(selected)) != len(selected)):
            raise ExternalCopyError("Invalid selected source directories")
        target = self._path(CURRENT)
        current = self.inspect(CURRENT)
        if current is None or current.uuid != expected or current.readonly:
            raise ExternalCopyError("External current subvolume changed")
        for name in selected:
            if not isinstance(name, str) or name in ("", ".", "..") or "/" in name:
                raise ExternalCopyError("Invalid selected directory name")
            source_entry, target_entry = source / name, target / name
            try:
                if not stat.S_ISDIR(source_entry.lstat().st_mode):
                    raise ExternalCopyError(f"Selected source is not a directory: {source_entry}")
                try:
                    metadata = target_entry.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISDIR(metadata.st_mode):
                        raise ExternalCopyError(f"Selected destination is not a directory: {target_entry}")
            except OSError as exc:
                raise ExternalCopyError(f"Cannot inspect selected directory: {exc}") from exc
        commands = [
            ["rsync", "--archive", "--hard-links", "--acls", "--xattrs", "--numeric-ids",
             "--delete", "--one-file-system", "--", str(source / name) + "/", str(target / name) + "/"]
            for name in selected
        ]
        progress = RsyncProgress(commands)
        progress.estimate()
        for command in commands:
            current = self.inspect(CURRENT)
            if current is None or current.uuid != expected or current.readonly:
                raise ExternalCopyError("External current subvolume changed")
            progress.copy(command)
        progress.finish()


def _match(value, expected, description, *, parent=None, readonly=None):
    if (value is None or value.uuid != expected
            or (parent is not None and value.parent != parent)
            or (readonly is not None and value.readonly is not readonly)):
        raise ExternalCopyError(f"Unexpected {description} identity")


def _absent(value, description):
    if value is not None:
        raise ExternalCopyError(f"Unexpected {description} subvolume")


class ExternalCopy:
    """Copy and recover one verified disk; external operation lock is mandatory."""

    def __init__(self, journal, disk):
        self.journal = journal
        self.disk = disk

    def _layout(self):
        return {name: self.disk.inspect(name) for name in NAMES}

    def copy(self, disk_uuid, filesystem_uuid, enrolled_uuid, source, *, exclude=None, selected=None):
        if filesystem_uuid != self.disk.filesystem_uuid:
            raise ExternalCopyError("External filesystem does not match the enrolled filesystem")
        if self.journal.status()["transaction"] is not None:
            raise ExternalCopyError("An existing rotation transaction requires recovery")
        layout = self._layout()
        current = layout[CURRENT]
        if current is None or current.readonly:
            raise ExternalCopyError("External current subvolume is missing or read-only")
        for name in (PREVIOUS, REPLACEMENT, DIRTY):
            _absent(layout[name], name)
        attempted = False
        try:
            attempted = True
            self.journal.begin(disk_uuid, filesystem_uuid, enrolled_uuid, current.uuid)
            self.disk.snapshot(CURRENT, PREVIOUS, current.uuid, True)
            self.disk.sync()
            previous = self.disk.inspect(PREVIOUS)
            if previous is None:
                raise ExternalCopyError("Rollback snapshot was not created")
            self.journal.snapshot_created(previous.uuid, previous.parent, previous.readonly)
            self.journal.start_copy()
            if selected is not None:
                self.disk.copy_selected(source, current.uuid, selected)
            elif exclude is None:
                self.disk.copy(source, current.uuid)
            else:
                self.disk.copy(source, current.uuid, exclude=exclude)
            self.disk.sync()
            self.journal.commit_copy()
        except (ExternalCopyError, JournalError) as exc:
            if attempted:
                try:
                    transaction = self.journal.status()["transaction"]
                    if transaction is not None and transaction["disk"] == disk_uuid:
                        self.recover(disk_uuid)
                except (ExternalCopyError, JournalError) as recovery:
                    raise ExternalCopyError(f"Copy failed: {exc}; recovery failed: {recovery}") from exc
            raise ExternalCopyError(f"Copy failed: {exc}") from exc
        self.recover(disk_uuid)

    def recover(self, disk_uuid):
        while True:
            state = self.journal.status()
            transaction = state["transaction"]
            if transaction is None:
                return
            if transaction["disk"] != disk_uuid:
                raise ExternalCopyError("Transaction belongs to a different disk")
            if state["disks"][disk_uuid]["filesystem"] != self.disk.filesystem_uuid:
                raise ExternalCopyError("Transaction belongs to a different filesystem")
            phase = transaction["phase"]
            old, previous, replacement = (transaction["current"], transaction["snapshot"],
                                          transaction["replacement"])
            layout = self._layout()
            current, prev, new, dirty = (layout[name] for name in NAMES)
            if phase in ("snapshot-intent", "snapshot-ready", "committed"):
                _match(current, old, CURRENT, readonly=False)
                _absent(new, REPLACEMENT)
                _absent(dirty, DIRTY)
                if prev is not None:
                    expected = previous if previous is not None else prev.uuid
                    _match(prev, expected, PREVIOUS, parent=old, readonly=True)
                    self.disk.delete(PREVIOUS, expected)
                self.disk.sync()
                self.journal.finish_cleanup(old)
                continue
            if phase == "copying":
                _match(current, old, CURRENT, readonly=False)
                _match(prev, previous, PREVIOUS, parent=old, readonly=True)
                _absent(new, REPLACEMENT)
                _absent(dirty, DIRTY)
                self.journal.start_rollback()
                continue
            if phase == "rollback-intent":
                _match(current, old, CURRENT, readonly=False)
                _match(prev, previous, PREVIOUS, parent=old, readonly=True)
                _absent(dirty, DIRTY)
                if new is None:
                    self.disk.snapshot(PREVIOUS, REPLACEMENT, previous, False)
                    new = self.disk.inspect(REPLACEMENT)
                if new is None:
                    raise ExternalCopyError("Rollback replacement was not created")
                self.disk.sync()
                self.journal.replacement_created(new.uuid, new.parent, new.readonly)
                continue
            if phase == "replacement-ready":
                _match(prev, previous, PREVIOUS, parent=old, readonly=True)
                if current is not None and current.uuid == old:
                    _match(current, old, CURRENT, readonly=False)
                    _match(new, replacement, REPLACEMENT, parent=previous, readonly=False)
                    _absent(dirty, DIRTY)
                    self.disk.rename(CURRENT, DIRTY, old)
                    self.disk.sync()
                    continue
                _match(dirty, old, DIRTY, readonly=False)
                if current is None:
                    _match(new, replacement, REPLACEMENT, parent=previous, readonly=False)
                    self.disk.rename(REPLACEMENT, CURRENT, replacement)
                    self.disk.sync()
                    continue
                _match(current, replacement, CURRENT, parent=previous, readonly=False)
                _absent(new, REPLACEMENT)
                self.disk.sync()
                self.journal.rollback_installed(current.uuid)
                continue
            if phase == "rolled-back":
                _match(current, replacement, CURRENT, parent=previous, readonly=False)
                _absent(new, REPLACEMENT)
                if dirty is not None:
                    _match(dirty, old, DIRTY, readonly=False)
                if prev is not None:
                    _match(prev, previous, PREVIOUS, parent=old, readonly=True)
                if dirty is not None:
                    self.disk.delete(DIRTY, old)
                    self.disk.sync()
                if prev is not None:
                    self.disk.delete(PREVIOUS, previous)
                self.disk.sync()
                self.journal.finish_cleanup(replacement)
                continue
            raise ExternalCopyError(f"Unsupported transaction phase: {phase}")
