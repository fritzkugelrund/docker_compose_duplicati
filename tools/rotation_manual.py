#!/usr/bin/env python3
"""Manually test Duplicati rotation on an enrolled disposable disk."""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import uuid

from duplicati_rotation_api import DuplicatiAPI, RotationAPIError
from rotation_disk import RotationDiskError, _private_file, list_devices, mounted_disk
from rotation_external import CURRENT, DIRTY, PREVIOUS, REPLACEMENT, ExternalCopy, ExternalCopyError
from rotation_journal import JournalError, RotationJournal
from rotation_disk_journal import DiskJournal, DiskJournalError, TrackedJournal
from rotation_source import RotationSourceError, SourceSnapshot, is_root_source, select_directories


class ManualRotationError(Exception):
    pass


def _uuid(value, field):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ManualRotationError(f"Invalid {field} UUID") from exc


def _path(value, field):
    if (not isinstance(value, str) or "\x00" in value or not os.path.isabs(value)
            or os.path.normpath(value) != value):
        raise ManualRotationError(f"{field} must be a normalized absolute path")


def load_config(path):
    _private_file(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            content = stream.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise ManualRotationError("Rotation configuration is too large")
        config = json.loads(content)
        if not isinstance(config, dict):
            raise ManualRotationError("Rotation configuration must be an object")
        for field in ("external_mount", "state_directory"):
            _path(config[field], field)
        source = config["source"]
        api = config["api"]
        disks = config["disks"]
        if not isinstance(source, dict) or not isinstance(api, dict) or not isinstance(disks, list):
            raise ManualRotationError("Invalid source, API, or disk configuration")
        for field in ("source_parent", "data_path"):
            _path(source[field], field)
        paths = [config["external_mount"], config["state_directory"],
                 source["source_parent"], source["data_path"]]
        for index, first in enumerate(paths):
            for second in paths[index + 1:]:
                if os.path.commonpath((first, second)) in (first, second):
                    raise ManualRotationError("External, state, source and data paths must not overlap")
        for field in ("source_filesystem_uuid", "source_subvolume_uuid", "data_filesystem_uuid"):
            _uuid(source[field], field)
        for field in ("source_fsroot", "data_fsroot"):
            _path(source[field], field)
        repository = source["repository"]
        if not isinstance(repository, str) or repository in ("", ".", "..") or "\x00" in repository:
            raise ManualRotationError("repository must be *, regex:PATTERN, or a single directory name")
        if repository == "/":
            raise ManualRotationError("repository / is no longer supported; use * with --confirm-root-mirror")
        if repository.startswith("regex:"):
            pattern = repository[len("regex:"):]
            if not pattern:
                raise ManualRotationError("repository regex must not be empty")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ManualRotationError(f"Invalid repository regex: {exc}") from exc
        elif repository != "*" and "/" in repository:
            raise ManualRotationError("repository must be *, regex:PATTERN, or a single directory name")
        for field in ("container", "project"):
            if not isinstance(source[field], str) or not source[field] or "\x00" in source[field]:
                raise ManualRotationError(f"Invalid {field}")
        for field in ("ca_file", "credentials"):
            _path(api[field], field)
        if not isinstance(api["url"], str) or not isinstance(api["connect_ip"], str):
            raise ManualRotationError("Invalid API address configuration")
        seen = {"luks_uuid": set(), "filesystem_uuid": set(), "subvolume_uuid": set(), "key_file": set(),
                "journal_subvolume_uuid": set()}
        for disk in disks:
            if not isinstance(disk, dict):
                raise ManualRotationError("Invalid disk enrollment")
            for field in ("luks_uuid", "filesystem_uuid", "subvolume_uuid"):
                _uuid(disk[field], field)
            if "journal_subvolume_uuid" in disk:
                _uuid(disk["journal_subvolume_uuid"], "journal_subvolume_uuid")
            _path(disk["key_file"], "key_file")
            for field, values in seen.items():
                if field == "journal_subvolume_uuid" and field not in disk:
                    continue
                if disk[field] in values:
                    raise ManualRotationError(f"Duplicate enrolled {field}")
                values.add(disk[field])
        return config
    except (OSError, ValueError, UnicodeError, KeyError, TypeError) as exc:
        raise ManualRotationError(f"Cannot read rotation configuration: {exc}") from exc


@contextmanager
def operation_lock(directory):
    path = Path(directory)
    with ExitStack() as cleanup:
        try:
            if path.resolve(strict=True) != path:
                raise ManualRotationError("State directory must not contain symlinks")
            for parent in (path, *path.parents):
                metadata = parent.stat()
                if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0
                        or stat.S_IMODE(metadata.st_mode) & (0o077 if parent == path else 0o022)):
                    raise ManualRotationError(f"Untrusted state directory or parent: {parent}")
            directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            cleanup.callback(os.close, directory_fd)
            fd = os.open("operation.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
            cleanup.callback(os.close, fd)
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0
                    or stat.S_IMODE(metadata.st_mode) & 0o077 or metadata.st_nlink != 1):
                raise ManualRotationError("Invalid operation lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ManualRotationError("Another rotation operation is running") from exc
        except OSError as exc:
            raise ManualRotationError(f"Rotation operation lock failed: {exc}") from exc
        yield


def _disk(config, selected):
    matches = [record for record in config["disks"] if record["luks_uuid"] == selected]
    if len(matches) != 1:
        raise ManualRotationError("Select exactly one enrolled LUKS UUID")
    return matches[0]


def finish_disk_journal(journal, disk_journal, record, outcome):
    state = journal.status()
    if state["transaction"] is not None:
        raise DiskJournalError("External transaction remains unresolved")
    disk = disk_journal.disk
    current = disk.inspect(CURRENT)
    enrolled = disk_journal.enrollment
    authorized = state["disks"].get(enrolled["luks_uuid"])
    expected = authorized["current"] if authorized is not None else enrolled["subvolume_uuid"]
    if current is None or current.readonly or current.uuid != expected:
        raise DiskJournalError("Cannot finish disk journal: current subvolume is not authorized")
    if any(disk.inspect(name) is not None for name in (PREVIOUS, REPLACEMENT, DIRTY)):
        raise DiskJournalError("Cannot finish disk journal: external cleanup remains incomplete")
    disk_journal.finish(record, state, outcome, current.uuid)


def execute(config, command, selected=None, confirm_root_mirror=False, *, lifecycle=None):
    state_path = Path(config["state_directory"])
    journal = RotationJournal(state_path)
    with operation_lock(state_path):
        if command == "init":
            if os.path.lexists(state_path / "source-operation.json"):
                raise ManualRotationError("Source-operation marker exists; investigate first")
            if not sys.stdin.isatty():
                raise ManualRotationError("Journal initialization requires an interactive terminal")
            print("WARNING: initialize only after inspecting all enrolled disks and any previous rotation state.")
            if input("Type INITIALIZE to create a new journal: ") != "INITIALIZE":
                raise ManualRotationError("Initialization cancelled")
            journal.initialize()
            print("Rotation journal initialized.")
            return
        state = journal.status()
        if command == "status":
            marker = state_path / "source-operation.json"
            print(json.dumps({"journal": state, "source_marker_present": os.path.lexists(marker)}, indent=2))
            return
        record = _disk(config, selected)
        if command == "run":
            if is_root_source(config["source"]["repository"]) and not confirm_root_mirror:
                raise ManualRotationError("Root-source mirror requires --confirm-root-mirror")
            if "journal_subvolume_uuid" not in record:
                raise ManualRotationError("Disk has no enrolled journal subvolume; use a newly prepared disk")
            if state["transaction"] is not None:
                raise ManualRotationError("An external transaction requires recovery first")
            if selected in state["holds"]:
                raise ManualRotationError("The selected disk has an exchange hold")
            if os.path.lexists(state_path / "source-operation.json"):
                raise ManualRotationError("A source-operation marker exists; investigate before continuing")
            api_settings = config["api"]
            api = DuplicatiAPI(api_settings["url"], api_settings["credentials"], api_settings["ca_file"],
                               connect_ip=api_settings["connect_ip"])
        elif state["transaction"] is None or state["transaction"]["disk"] != selected:
            raise ManualRotationError("The selected disk has no external transaction to recover")
        with mounted_disk(record, config["external_mount"]) as disk:
            if command == "recover-external":
                if "journal_subvolume_uuid" not in record:
                    ExternalCopy(journal, disk).recover(selected)
                    print("External transaction recovered; disk cleanup follows.")
                    return
                disk_journal = DiskJournal(disk, record)
                disk_state = disk_journal.read()
                if disk_state["status"] != "in-progress":
                    raise ManualRotationError("Disk journal does not show the unresolved transaction; investigate")
                outcome = "succeeded" if state["transaction"]["phase"] == "committed" else "failed"
                copy = ExternalCopy(TrackedJournal(journal, disk_journal, disk_state), disk)
                copy.recover(selected)
                finish_disk_journal(journal, disk_journal, disk_state, outcome)
                print("External transaction recovered; disk cleanup follows.")
                return
            disk_journal = DiskJournal(disk, record)
            current = disk.inspect(CURRENT)
            disk_state = disk_journal.read()
            if current is None or current.readonly or disk_state["current"] != current.uuid:
                raise ManualRotationError("Disk journal and current subvolume do not match")
            if disk_state["status"] == "in-progress":
                raise ManualRotationError("Disk journal reports an unresolved rotation; investigate first")
            source = (SourceSnapshot(config["source"], api, state_path) if lifecycle is None else
                      SourceSnapshot(config["source"], api, state_path, lifecycle=lifecycle))
            with source.capture() as repository:
                logging.info("Copying the source snapshot to the external disk")
                selector = config["source"]["repository"]
                excluded = repository.name if is_root_source(selector) else None
                matched_directories = (select_directories(repository, selector[len("regex:"):], excluded)
                                       if selector.startswith("regex:") else None)
                if matched_directories is not None:
                    logging.info("Selected source directories: %s", ", ".join(repr(name) for name in matched_directories))
                current = disk.inspect(CURRENT)
                if current is None or current.readonly:
                    raise ManualRotationError("External current subvolume is missing or read-only")
                disk_state = disk_journal.start(journal.status(), current.uuid)
                tracked = TrackedJournal(journal, disk_journal, disk_state)
                copy = ExternalCopy(tracked, disk)
                try:
                    if selector.startswith("regex:"):
                        copy.copy(selected, record["filesystem_uuid"], record["subvolume_uuid"],
                                  repository, selected=matched_directories)
                    else:
                        copy.copy(selected, record["filesystem_uuid"], record["subvolume_uuid"],
                                  repository, exclude=excluded)
                except (ExternalCopyError, JournalError) as exc:
                    try:
                        failure_state = journal.status()
                        if failure_state["transaction"] is None:
                            outcome = "succeeded" if tracked.committed else "failed"
                            finish_disk_journal(journal, disk_journal, disk_state, outcome)
                        else:
                            disk_journal.note_failure(disk_state, failure_state)
                    except (ExternalCopyError, JournalError) as status_error:
                        raise ManualRotationError(f"{exc}; disk journal finalization failed: {status_error}") from exc
                    raise
                finish_disk_journal(journal, disk_journal, disk_state, "succeeded")
        print("Copy completed and disk was unmounted and locked; verify restores separately.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("list", "init", "status", "run", "recover-external"),
                        help="list devices, initialize or inspect state, run a copy, or recover an external copy")
    parser.add_argument("--config", type=Path, help="rotation configuration (required except for list)")
    parser.add_argument("--disk", help="enrolled LUKS UUID (required for run and recover-external)")
    parser.add_argument("--disposable", action="store_true",
                        help="confirm run uses disposable media and temporarily stops Duplicati")
    parser.add_argument("--confirm-root-mirror", action="store_true",
                        help="confirm root-source rsync may delete files from the external disk")
    if len(sys.argv) == 1:
        parser.print_help(sys.stderr)
        parser.exit(2)
    args = parser.parse_args()
    if args.command == "list":
        if args.config is not None or args.disk is not None or args.disposable or args.confirm_root_mirror:
            parser.error("list does not accept rotation options")
        try:
            print(list_devices(), end="")
        except ExternalCopyError as exc:
            parser.exit(1, f"ERROR: {exc}\n")
        return
    if args.config is None:
        parser.error("--config is required except for list")
    if (args.command in ("run", "recover-external")) != (args.disk is not None):
        parser.error("--disk is required for run and recover-external only")
    if args.disposable != (args.command == "run"):
        parser.error("--disposable is required for run only")
    if args.confirm_root_mirror and args.command != "run":
        parser.error("--confirm-root-mirror is valid for run only")
    if os.geteuid() != 0:
        parser.exit(1, "ERROR: run as root\n")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        execute(load_config(args.config), args.command, args.disk, args.confirm_root_mirror)
    except (ManualRotationError, RotationDiskError, RotationSourceError, RotationAPIError,
            ExternalCopyError, JournalError, OSError, EOFError, KeyboardInterrupt) as exc:
        parser.exit(1, f"ERROR: {exc}\n")


if __name__ == "__main__":
    main()
