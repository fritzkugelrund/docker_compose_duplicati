#!/usr/bin/env python3
"""Durable, inspectable rotation state stored outside the repository mirror."""

from datetime import datetime, timezone
import json
import os
import secrets
import stat

from rotation_journal import JournalError, MAX_JOURNAL, _uuid, _validate


SUBVOLUME = "journal"
FILENAME = "status.json"
MAX_RECORD = MAX_JOURNAL + 16384
ROOT_UID = 0


class DiskJournalError(JournalError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if metadata.st_uid != ROOT_UID or stat.S_IMODE(metadata.st_mode) & 0o077:
        os.close(fd)
        raise DiskJournalError("Disk journal directory must be root-owned and private")
    return fd


def _validate_record(record):
    fields = {"version", "disk", "filesystem", "journal_subvolume", "current",
              "status", "started_at", "finished_at", "failed_at", "recovery",
              "last_success_at", "updated_at", "host_journal"}
    if not isinstance(record, dict) or set(record) != fields or type(record["version"]) is not int \
            or record["version"] != 1:
        raise DiskJournalError("Invalid disk journal record")
    for field in ("disk", "filesystem", "journal_subvolume", "current"):
        _uuid(record[field])
    status = record["status"]
    if status not in ("never-run", "in-progress", "succeeded", "failed"):
        raise DiskJournalError("Invalid disk journal status")
    for field in ("started_at", "finished_at", "failed_at", "last_success_at", "updated_at"):
        value = record[field]
        if value is not None:
            try:
                parsed = datetime.fromisoformat(value)
                if parsed.utcoffset() is None:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise DiskJournalError(f"Invalid disk journal {field}") from exc
    if record["updated_at"] is None:
        raise DiskJournalError("Disk journal has no update time")
    if status == "never-run":
        if record["started_at"] is not None or record["finished_at"] is not None or record["last_success_at"] is not None:
            raise DiskJournalError("Invalid never-run disk journal")
    elif record["started_at"] is None or (status == "in-progress") != (record["finished_at"] is None):
        raise DiskJournalError("Invalid disk journal timestamps")
    if status == "succeeded" and record["last_success_at"] != record["finished_at"]:
        raise DiskJournalError("Invalid disk journal success time")
    if status in ("never-run", "succeeded") and (record["failed_at"] is not None or record["recovery"] is not None):
        raise DiskJournalError("Unexpected disk journal failure")
    if status == "failed" and (record["failed_at"] is None or record["recovery"] != "resolved"):
        raise DiskJournalError("Invalid resolved disk journal failure")
    if status == "in-progress" and (
            (record["failed_at"] is None and record["recovery"] is not None)
            or (record["failed_at"] is not None and record["recovery"] != "unresolved")):
        raise DiskJournalError("Invalid unresolved disk journal failure")
    host = record["host_journal"]
    if host is not None:
        _validate(host)
    elif status != "never-run":
        raise DiskJournalError("Disk journal has no host journal snapshot")


def read_record(directory):
    try:
        folder = _directory(directory)
        try:
            fd = os.open(FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as stream:
                metadata = os.fstat(stream.fileno())
                if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != ROOT_UID
                        or stat.S_IMODE(metadata.st_mode) & 0o077 or metadata.st_nlink != 1):
                    raise DiskJournalError("Disk journal file must be root-owned and private")
                data = stream.read(MAX_RECORD + 1)
            if len(data) > MAX_RECORD:
                raise DiskJournalError("Disk journal is too large")
            record = json.loads(data)
            _validate_record(record)
            return record
        finally:
            os.close(folder)
    except (OSError, ValueError, UnicodeError) as exc:
        raise DiskJournalError(f"Cannot read disk journal: {exc}") from exc


def _write_record(directory, record, *, create=False):
    _validate_record(record)
    data = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
    if len(data) > MAX_RECORD:
        raise DiskJournalError("Disk journal is too large")
    temporary = ".status-" + secrets.token_hex(16) + ".tmp"
    created = False
    try:
        folder = _directory(directory)
        try:
            if create:
                try:
                    os.stat(FILENAME, dir_fd=folder, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise DiskJournalError("Disk journal already exists")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
            created = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, FILENAME, src_dir_fd=folder, dst_dir_fd=folder)
            created = False
            os.fsync(folder)
        finally:
            if created:
                os.unlink(temporary, dir_fd=folder)
            os.close(folder)
    except OSError as exc:
        raise DiskJournalError(f"Cannot write disk journal: {exc}") from exc


def initialize(directory, disk, filesystem, journal_subvolume, current):
    record = {
        "version": 1, "disk": disk, "filesystem": filesystem,
        "journal_subvolume": journal_subvolume, "current": current,
        "status": "never-run", "started_at": None, "finished_at": None, "failed_at": None, "recovery": None,
        "last_success_at": None, "updated_at": _now(), "host_journal": None,
    }
    _write_record(directory, record, create=True)


class DiskJournal:
    def __init__(self, disk, enrollment):
        self.disk = disk
        self.enrollment = enrollment
        self.directory = disk.mount / SUBVOLUME

    def read(self):
        volume = self.disk.inspect(SUBVOLUME)
        if volume is None or volume.readonly or volume.uuid != self.enrollment["journal_subvolume_uuid"]:
            raise DiskJournalError("Disk journal subvolume identity or writable state is unexpected")
        record = read_record(self.directory)
        if (record["disk"] != self.enrollment["luks_uuid"]
                or record["filesystem"] != self.enrollment["filesystem_uuid"]
                or record["journal_subvolume"] != volume.uuid):
            raise DiskJournalError("Disk journal record identity does not match enrollment")
        return record

    def write(self, record):
        self.read()
        _write_record(self.directory, record)
        self.disk.sync()

    def start(self, host, current):
        record = self.read()
        if record["status"] == "in-progress":
            raise DiskJournalError("Disk journal reports an unresolved rotation; investigate first")
        if record["current"] != current:
            raise DiskJournalError("Disk journal current subvolume does not match the disk")
        known = host["disks"].get(record["disk"])
        if host["transaction"] is not None:
            raise DiskJournalError("Host journal has an unresolved transaction")
        if record["status"] != "never-run" and (
                known is None or known["current"] != current or known["filesystem"] != record["filesystem"]):
            raise DiskJournalError("Host journal does not recognize this disk's completed state")
        record.update(status="in-progress", started_at=_now(), finished_at=None,
                      failed_at=None, recovery=None, updated_at=_now(), host_journal=host)
        self.write(record)
        return record

    def progress(self, record, host):
        record.update(updated_at=_now(), host_journal=host)
        current = host["disks"].get(record["disk"])
        if current is not None:
            record["current"] = current["current"]
        self.write(record)

    def note_failure(self, record, host):
        record.update(failed_at=record["failed_at"] or _now(), recovery="unresolved",
                      updated_at=_now(), host_journal=host)
        current = host["disks"].get(record["disk"])
        if current is not None:
            record["current"] = current["current"]
        self.write(record)

    def finish(self, record, host, outcome, current):
        if host["transaction"] is not None or outcome not in ("succeeded", "failed"):
            raise DiskJournalError("Cannot finish an unresolved disk journal")
        now = _now()
        record.update(status=outcome, finished_at=now, updated_at=now, current=current, host_journal=host)
        if outcome == "succeeded":
            record["last_success_at"] = now
            record["failed_at"] = record["recovery"] = None
        else:
            record["failed_at"] = record["failed_at"] or now
            record["recovery"] = "resolved"
        self.write(record)


class TrackedJournal:
    """Mirror successful host transitions without changing their authority."""

    def __init__(self, journal, disk_journal, record):
        self.journal = journal
        self.disk_journal = disk_journal
        self.record = record
        self.committed = False

    def status(self):
        state = self.journal.status()
        if state["transaction"] is not None and state["transaction"]["phase"] == "committed":
            self.committed = True
        return state

    def __getattr__(self, name):
        method = getattr(self.journal, name)

        def transition(*args, **kwargs):
            result = method(*args, **kwargs)
            self.disk_journal.progress(self.record, self.status())
            return result
        return transition
