#!/usr/bin/env python3
"""External-copy prototype; the caller must provide locking and a verified source."""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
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


def run(args):
    try:
        result = subprocess.run(
            args, check=False, text=True, capture_output=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/root"},
        )
    except OSError as exc:
        raise ExternalCopyError(f"Cannot execute {args[0]}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip()
        raise ExternalCopyError(
            f"{args[0]} failed with status {result.returncode}" + (f": {detail}" if detail else "")
        )
    return result.stdout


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
        run(args + ["--", str(path) + "/", str(self._path(CURRENT)) + "/"])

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
        for name in selected:
            current = self.inspect(CURRENT)
            if current is None or current.uuid != expected or current.readonly:
                raise ExternalCopyError("External current subvolume changed")
            run(["rsync", "--archive", "--hard-links", "--acls", "--xattrs", "--numeric-ids",
                 "--delete", "--one-file-system", "--", str(source / name) + "/", str(target / name) + "/"])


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
