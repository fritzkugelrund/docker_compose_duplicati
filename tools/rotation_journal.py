#!/usr/bin/env python3
"""Durable external-copy state for the unfinished rotation service."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import uuid


ROOT_UID = 0
MAX_JOURNAL = 1024 * 1024


class JournalError(Exception):
    pass


def _uuid(value):
    try:
        result = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise JournalError("Invalid UUID in rotation journal") from exc
    if result != value:
        raise JournalError("Rotation journal UUID must be canonical")
    return result


def _private(metadata, directory=False):
    expected = stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)
    if (not expected or metadata.st_uid != ROOT_UID or stat.S_IMODE(metadata.st_mode) & 0o077
            or (not directory and metadata.st_nlink != 1)):
        raise JournalError("Rotation journal files and directory must be root-owned and private")


def _validate(state):
    if not isinstance(state, dict) or set(state) != {"version", "disks", "holds", "transaction"}:
        raise JournalError("Invalid rotation journal")
    if type(state["version"]) is not int or state["version"] != 1:
        raise JournalError("Unsupported rotation journal version")
    disks, holds, transaction = state["disks"], state["holds"], state["transaction"]
    if not isinstance(disks, dict) or not isinstance(holds, list):
        raise JournalError("Invalid rotation journal disks or holds")
    for disk, record in disks.items():
        _uuid(disk)
        if not isinstance(record, dict) or set(record) != {"filesystem", "enrolled", "current"}:
            raise JournalError("Invalid rotation journal disk record")
        for value in record.values():
            _uuid(value)
    for disk in holds:
        _uuid(disk)
    if len(set(holds)) != len(holds):
        raise JournalError("Duplicate rotation exchange hold")
    if transaction is None:
        return
    if not isinstance(transaction, dict) or set(transaction) != {
            "disk", "current", "phase", "snapshot", "replacement"}:
        raise JournalError("Invalid rotation transaction")
    disk = _uuid(transaction["disk"])
    current = _uuid(transaction["current"])
    if disk not in disks:
        raise JournalError("Rotation transaction has no disk record")
    phase = transaction["phase"]
    phases = {"snapshot-intent", "snapshot-ready", "copying", "committed",
              "rollback-intent", "replacement-ready", "rolled-back"}
    if not isinstance(phase, str) or phase not in phases:
        raise JournalError("Unknown rotation transaction phase")
    snapshot, replacement = transaction["snapshot"], transaction["replacement"]
    if phase == "snapshot-intent":
        if snapshot is not None or replacement is not None:
            raise JournalError("Unexpected snapshot in rotation transaction")
    else:
        _uuid(snapshot)
        if snapshot == current:
            raise JournalError("Snapshot has the current subvolume UUID")
        if phase in {"replacement-ready", "rolled-back"}:
            _uuid(replacement)
            if replacement in (snapshot, current):
                raise JournalError("Invalid replacement subvolume UUID")
        elif replacement is not None:
            raise JournalError("Unexpected replacement in rotation transaction")
    expected = replacement if phase == "rolled-back" else current
    if disks[disk]["current"] != expected:
        raise JournalError("Rotation transaction contradicts the authorized UUID")


class RotationJournal:
    """Atomic state transitions; callers must verify on-disk evidence themselves."""

    def __init__(self, directory):
        self.directory = Path(directory)
        if not self.directory.is_absolute():
            raise JournalError("Rotation journal directory must be absolute")

    @contextmanager
    def _locked(self):
        try:
            directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise JournalError(f"Cannot open rotation journal directory: {exc}") from exc
        try:
            _private(os.fstat(directory), directory=True)
            lock = os.open("rotation.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                           dir_fd=directory)
            try:
                _private(os.fstat(lock))
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield directory
            finally:
                os.close(lock)
        except OSError as exc:
            raise JournalError(f"Rotation journal lock failed: {exc}") from exc
        finally:
            os.close(directory)

    def _read(self, directory):
        try:
            fd = os.open("rotation.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        except OSError as exc:
            raise JournalError(f"Cannot open rotation journal: {exc}") from exc
        try:
            with os.fdopen(fd, "rb") as stream:
                _private(os.fstat(stream.fileno()))
                data = stream.read(MAX_JOURNAL + 1)
            if len(data) > MAX_JOURNAL:
                raise JournalError("Rotation journal is too large")
            state = json.loads(data)
        except (OSError, ValueError, UnicodeError) as exc:
            raise JournalError(f"Cannot read rotation journal: {exc}") from exc
        _validate(state)
        return state

    def _write(self, directory, state):
        _validate(state)
        data = (json.dumps(state, sort_keys=True, indent=2) + "\n").encode()
        if len(data) > MAX_JOURNAL:
            raise JournalError("Rotation journal is too large")
        temporary = ".rotation-" + secrets.token_hex(16) + ".tmp"
        created = False
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            created = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, "rotation.json", src_dir_fd=directory, dst_dir_fd=directory)
            created = False
            os.fsync(directory)
        except OSError as exc:
            raise JournalError(f"Cannot persist rotation journal: {exc}") from exc
        finally:
            if created:
                os.unlink(temporary, dir_fd=directory)

    def _update(self, action):
        with self._locked() as directory:
            state = self._read(directory)
            result = action(state)
            self._write(directory, state)
            return result

    def status(self):
        with self._locked() as directory:
            return self._read(directory)

    def initialize(self):
        """Create a new journal only after the operator has checked all disks."""
        with self._locked() as directory:
            try:
                os.stat("rotation.json", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                self._write(directory, {"version": 1, "disks": {}, "holds": [], "transaction": None})
                return
            except OSError as exc:
                raise JournalError(f"Cannot inspect rotation journal: {exc}") from exc
            raise JournalError("Rotation journal already exists")

    def hold(self, disk):
        disk = _uuid(disk)

        def action(state):
            if disk not in state["holds"]:
                state["holds"].append(disk)
        self._update(action)

    def observe_absent(self, disk):
        """Clear a hold only after the caller has positively verified disk absence."""
        disk = _uuid(disk)

        def action(state):
            transaction = state["transaction"]
            if transaction is not None and transaction["disk"] == disk:
                raise JournalError("Cannot clear an exchange hold during a transaction")
            if disk in state["holds"]:
                state["holds"].remove(disk)
        self._update(action)

    def begin(self, disk, filesystem, enrolled, observed):
        disk, filesystem, enrolled, observed = map(_uuid, (disk, filesystem, enrolled, observed))

        def action(state):
            if state["transaction"] is not None:
                raise JournalError("A rotation transaction already exists")
            if disk in state["holds"]:
                raise JournalError("The disk has an exchange hold")
            record = state["disks"].get(disk)
            if record is None:
                record = {"filesystem": filesystem, "enrolled": enrolled, "current": enrolled}
                state["disks"][disk] = record
            if record["filesystem"] != filesystem or record["enrolled"] != enrolled:
                raise JournalError("Enrolled disk identity changed")
            if record["current"] != observed:
                raise JournalError("Current subvolume UUID does not match the authorized UUID")
            state["transaction"] = {
                "disk": disk, "current": observed, "phase": "snapshot-intent",
                "snapshot": None, "replacement": None,
            }
        self._update(action)

    def _transition(self, phases, action):
        def update(state):
            transaction = state["transaction"]
            if transaction is None or transaction["phase"] not in phases:
                raise JournalError("Invalid rotation transaction transition")
            action(state, transaction)
        self._update(update)

    def snapshot_created(self, snapshot, parent, readonly):
        snapshot, parent = map(_uuid, (snapshot, parent))

        def action(_, transaction):
            if parent != transaction["current"] or snapshot == parent or readonly is not True:
                raise JournalError("Rollback snapshot identity or read-only property is incorrect")
            transaction.update(phase="snapshot-ready", snapshot=snapshot)
        self._transition({"snapshot-intent"}, action)

    def start_copy(self):
        def action(state, transaction):
            if transaction["disk"] in state["holds"]:
                raise JournalError("The disk has an exchange hold")
            transaction["phase"] = "copying"
        self._transition({"snapshot-ready"}, action)

    def commit_copy(self):
        """Call only after rsync succeeded and the external filesystem was flushed."""
        self._transition({"copying"},
                         lambda _, transaction: transaction.update(phase="committed"))

    def start_rollback(self):
        self._transition({"copying"},
                         lambda _, transaction: transaction.update(phase="rollback-intent"))

    def replacement_created(self, replacement, parent, readonly):
        replacement, parent = map(_uuid, (replacement, parent))

        def action(_, transaction):
            if (parent != transaction["snapshot"] or readonly is not False
                    or replacement in (parent, transaction["current"])):
                raise JournalError("Rollback replacement identity or writable property is incorrect")
            transaction.update(phase="replacement-ready", replacement=replacement)
        self._transition({"rollback-intent"}, action)

    def rollback_installed(self, observed):
        observed = _uuid(observed)

        def action(state, transaction):
            if observed != transaction["replacement"]:
                raise JournalError("Installed current subvolume is not the verified replacement")
            state["disks"][transaction["disk"]]["current"] = observed
            transaction["phase"] = "rolled-back"
        self._transition({"replacement-ready"}, action)

    def finish_cleanup(self, observed):
        """Call only after verifying the current subvolume and completing cleanup."""
        observed = _uuid(observed)

        def action(state, transaction):
            if observed != state["disks"][transaction["disk"]]["current"]:
                raise JournalError("Current subvolume changed before cleanup")
            state["transaction"] = None
        self._transition({"snapshot-intent", "snapshot-ready", "committed", "rolled-back"}, action)
