#!/usr/bin/env python3
"""Coordinate a manually controlled Duplicati source snapshot."""

from contextlib import contextmanager
import http.client
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib import error, request
import uuid

from duplicati_rotation_api import CredentialStore, RotationAPIError
from rotation_external import ExternalCopyError, run


class RotationSourceError(Exception):
    pass


LOG = logging.getLogger(__name__)


def is_root_source(repository):
    return repository == "*" or repository.startswith("regex:")


def select_directories(snapshot, expression, excluded):
    try:
        pattern = re.compile(expression)
        with os.scandir(snapshot) as entries:
            selected = sorted(entry.name for entry in entries
                              if entry.name != excluded and pattern.fullmatch(entry.name)
                              and entry.is_dir(follow_symlinks=False))
    except (OSError, re.error) as exc:
        raise RotationSourceError(f"Cannot select source directories: {exc}") from exc
    if not selected:
        raise RotationSourceError("Repository regex matched no source directories")
    return selected


def _mount(path, expected_uuid, fsroot, *, exact=False):
    args = ["findmnt", "--json"]
    if exact:
        args += ["--submounts", "--mountpoint", str(path)]
    else:
        args += ["--target", str(path)]
    args += ["--output", "TARGET,SOURCE,FSTYPE,UUID,FSROOT"]
    try:
        items = json.loads(run(args))["filesystems"]
        if len(items) != 1:
            raise RotationSourceError(f"Ambiguous mount for {path}")
        item = items[0]
        if (item["fstype"] != "btrfs" or item["uuid"] != expected_uuid
                or item["fsroot"] != fsroot or (exact and item["target"] != str(path))
                or (exact and item.get("children"))):
            raise RotationSourceError(f"Unexpected or nested mount for {path}")
        device = item["source"].split("[", 1)[0]
        if not Path(device).is_block_device():
            raise RotationSourceError(f"Missing backing device for {path}")
        observed = run(["blkid", "--probe", "--output", "value", "--match-tag", "UUID", device]).strip()
        if observed != expected_uuid:
            raise RotationSourceError(f"Backing device UUID changed for {path}")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RotationSourceError(f"Cannot parse mount for {path}") from exc


def _subvolume(path):
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise RotationSourceError(f"Cannot inspect source subvolume {path}: {exc}") from exc
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_ino != 256:
        raise RotationSourceError(f"Expected a Btrfs subvolume at {path}")
    output = run(["btrfs", "subvolume", "show", str(path)])
    fields = {}
    for name in ("UUID", "Parent UUID"):
        matches = re.findall(rf"^\s*{name}:\s*(\S+)\s*$", output, re.MULTILINE)
        if len(matches) != 1:
            raise RotationSourceError(f"Cannot determine {name} for {path}")
        fields[name] = matches[0]
    try:
        if fields["UUID"] == "-":
            raise ValueError
        for value in fields.values():
            if value != "-" and str(uuid.UUID(value)) != value:
                raise ValueError
    except ValueError as exc:
        raise RotationSourceError(f"Invalid Btrfs UUID for {path}") from exc
    ro = run(["btrfs", "property", "get", "-ts", str(path), "ro"]).strip()
    if ro not in ("ro=true", "ro=false"):
        raise RotationSourceError(f"Cannot determine read-only property for {path}")
    return fields["UUID"], fields["Parent UUID"], ro == "ro=true"


def _reject_nested(repository, *, root_subvolume=False, snapshot_stub=None):
    try:
        root = repository.lstat()
        if (not stat.S_ISDIR(root.st_mode)
                or (root.st_ino != 256 if root_subvolume else root.st_ino in (2, 256))):
            raise RotationSourceError("Unexpected repository directory or subvolume")

        def walk_error(exc):
            raise RotationSourceError(f"Cannot inspect repository: {exc}") from exc

        for directory, names, _ in os.walk(repository, followlinks=False, onerror=walk_error):
            for name in list(names):
                path = Path(directory) / name
                metadata = path.lstat()
                if snapshot_stub is not None and path == repository / snapshot_stub:
                    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_ino != 2:
                        raise RotationSourceError("Unexpected source snapshot entry")
                    names.remove(name)
                    continue
                if stat.S_ISLNK(metadata.st_mode):
                    continue
                if metadata.st_dev != root.st_dev or metadata.st_ino in (2, 256):
                    raise RotationSourceError(f"Nested mount or subvolume in repository: {path}")
    except OSError as exc:
        raise RotationSourceError(f"Cannot inspect repository: {exc}") from exc


class DuplicatiContainer:
    def __init__(self, config, repository):
        self.config = config
        self.repository = str(repository)

    def _inspect(self, container, expression):
        try:
            return json.loads(run(["docker", "inspect", "--format", "{{json " + expression + "}}", container]))
        except (ValueError, TypeError) as exc:
            raise RotationSourceError("Invalid Docker inspection output") from exc

    def guards_inactive(self):
        for unit in ("duplicati.service", "duplicati-monitor.service",
                     "duplicati-monitor.timer", "duplicati-emergency.service"):
            output = run(["systemctl", "show", unit, "--property=LoadState,ActiveState,UnitFileState"])
            fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
            if (fields.get("ActiveState") != "inactive"
                    or fields.get("LoadState") not in ("loaded", "not-found")
                    or fields.get("UnitFileState", "") not in ("", "disabled", "masked", "static")):
                raise RotationSourceError(f"Storage guard must be inactive and disabled: {unit}")

    def inspect(self, container, running):
        identity = self._inspect(container, ".Id")
        if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise RotationSourceError("Invalid Duplicati container identity")
        if container != self.config["container"] and identity != container:
            raise RotationSourceError("Duplicati container identity changed")
        if running is not None and self._inspect(identity, ".State.Running") is not running:
            raise RotationSourceError("Duplicati container has an unexpected running state")
        if self._inspect(identity, ".HostConfig.RestartPolicy.Name") != "no":
            raise RotationSourceError("Duplicati container restart policy must be no")
        labels = self._inspect(identity, ".Config.Labels")
        if (not isinstance(labels, dict) or labels.get("com.docker.compose.project") != self.config["project"]
                or labels.get("com.docker.compose.service") != "duplicati"):
            raise RotationSourceError("Unexpected Duplicati container labels")
        matches = run([
            "docker", "ps", "-a", "--no-trunc", "-q",
            "--filter", "label=com.docker.compose.project=" + self.config["project"],
            "--filter", "label=com.docker.compose.service=duplicati",
        ]).split()
        if matches != [identity]:
            raise RotationSourceError("Duplicati container identity is ambiguous")
        mounts = self._inspect(identity, ".Mounts")
        if not isinstance(mounts, list):
            raise RotationSourceError("Invalid Duplicati container mounts")
        expected = {"/backup-repositories": self.repository, "/data": self.config["data_path"]}
        for target, source in expected.items():
            selected = [item for item in mounts if isinstance(item, dict) and item.get("Destination") == target]
            if (len(selected) != 1 or selected[0].get("Type") != "bind"
                    or selected[0].get("Source") != source or selected[0].get("RW") is not True):
                raise RotationSourceError(f"Unexpected Duplicati bind for {target}")
        for item in mounts:
            if not isinstance(item, dict) or not isinstance(item.get("Destination"), str):
                raise RotationSourceError("Invalid Duplicati container mount")
            target = item["Destination"]
            if target not in expected and any(
                    target == "/" or target.startswith(protected + "/")
                    or protected.startswith(target.rstrip("/") + "/") for protected in expected):
                raise RotationSourceError("Duplicati has an overlapping bind")
        return identity


class SourceSnapshot:
    def __init__(self, config, api, state_directory, *, lifecycle=None):
        self.config = config
        self.api = api
        self.parent = Path(config["source_parent"])
        self.root_source = is_root_source(config["repository"])
        self.repository = self.parent if self.root_source else self.parent / config["repository"]
        self.container = DuplicatiContainer(config, self.repository)
        self.marker = CredentialStore(Path(state_directory) / "source-operation.json")
        self.lifecycle = lifecycle

    def coordinate(self, phase):
        if self.lifecycle is None:
            self.container.guards_inactive()
        else:
            self.lifecycle.checkpoint(phase)

    def verify_storage(self):
        try:
            if (not self.parent.is_absolute() or self.parent.resolve(strict=True) != self.parent
                    or self.repository.resolve(strict=True) != self.repository
                    or Path(self.config["data_path"]).resolve(strict=True) != Path(self.config["data_path"])):
                raise RotationSourceError("Source paths must exist without symlinks")
        except OSError as exc:
            raise RotationSourceError(f"Cannot inspect source storage: {exc}") from exc
        _mount(self.parent, self.config["source_filesystem_uuid"], self.config["source_fsroot"], exact=True)
        source_uuid, _, readonly = _subvolume(self.parent)
        if source_uuid != self.config["source_subvolume_uuid"] or readonly:
            raise RotationSourceError("Source subvolume identity or writable property is unexpected")
        _mount(Path(self.config["data_path"]), self.config["data_filesystem_uuid"], self.config["data_fsroot"])

    def _ready(self):
        deadline = time.monotonic() + 90
        while True:
            try:
                with self.api.opener.open(request.Request(self.api.base_url + "/"), timeout=self.api.timeout) as response:
                    if response.status == 200:
                        return
            except error.HTTPError as exc:
                exc.close()
            except (error.URLError, OSError, TimeoutError, http.client.HTTPException):
                pass
            if time.monotonic() >= deadline:
                raise RotationSourceError("Duplicati did not become ready after restart")
            time.sleep(2)

    @contextmanager
    def capture(self):
        self.verify_storage()
        self.coordinate("preflight")
        identity = self.container.inspect(self.config["container"], True)
        state, idle = self.api.status()
        if state != "Running" or not idle:
            raise RotationSourceError("Duplicati is paused, busy, or has queued work")
        snapshot = self.parent / (".rotation-source-" + uuid.uuid4().hex)
        with self.marker.locked() as directory:
            try:
                os.stat(self.marker.path.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise RotationSourceError("A source-operation marker exists; investigate before continuing")
            marker = {"container": identity, "snapshot": str(snapshot), "phase": "pause-intent"}
            self.marker.write(directory, marker)
            restarted = False
            stopped = False
            try:
                LOG.info("Pausing and verifying idle Duplicati")
                self.api.pause_idle()
                marker["phase"] = "paused"
                self.marker.write(directory, marker)
                self.verify_storage()
                self.coordinate("pausing")
                self.container.inspect(identity, True)
                self.api.verify_paused_idle()
                marker["phase"] = "stop-intent"
                self.marker.write(directory, marker)
                LOG.info("Gracefully stopping Duplicati")
                if self.lifecycle is None:
                    run(["docker", "stop", "--time", "-1", identity])
                else:
                    self.lifecycle.stop(identity)
                self.container.inspect(identity, False)
                stopped = True
                try:
                    self.verify_storage()
                    self.coordinate("snapshotting")
                    _reject_nested(self.repository, root_subvolume=self.root_source)
                    if os.path.lexists(snapshot):
                        raise RotationSourceError("Source snapshot path already exists")
                    marker["phase"] = "snapshot-intent"
                    self.marker.write(directory, marker)
                    LOG.info("Creating read-only source snapshot")
                    run(["btrfs", "subvolume", "snapshot", "-r", str(self.parent), str(snapshot)])
                    snapshot_uuid, parent_uuid, readonly = _subvolume(snapshot)
                    if parent_uuid != self.config["source_subvolume_uuid"] or not readonly:
                        raise RotationSourceError("Source snapshot identity or read-only property is unexpected")
                    marker.update(phase="snapshot-created", snapshot_uuid=snapshot_uuid)
                    self.marker.write(directory, marker)
                    if self.root_source:
                        _reject_nested(snapshot, root_subvolume=True, snapshot_stub=snapshot.name)
                finally:
                    if stopped:
                        original = sys.exc_info()[1]
                        try:
                            self.verify_storage()
                            self.coordinate("restarting")
                            self.container.inspect(identity, False)
                            marker["phase"] = "restart-intent"
                            self.marker.write(directory, marker)
                            LOG.info("Restarting Duplicati")
                            if self.lifecycle is None:
                                run(["docker", "start", identity])
                            else:
                                self.lifecycle.restart(identity)
                            self.container.inspect(identity, True)
                            self._ready()
                            state, _ = self.api.status()
                            if state == "Paused":
                                self.api.resume()
                            elif state != "Running":
                                raise RotationSourceError("Duplicati did not return to a running state")
                            restarted = True
                            marker["phase"] = "copy"
                            self.marker.write(directory, marker)
                        except (RotationAPIError, RotationSourceError, ExternalCopyError, OSError) as exc:
                            prefix = f"{original}; " if original is not None else ""
                            raise RotationSourceError(f"{prefix}Duplicati restart failed: {exc}") from exc
                if self.lifecycle is not None:
                    self.lifecycle.checkpoint("copying")
                yield snapshot if self.root_source else snapshot / self.config["repository"]
            finally:
                if restarted:
                    original = sys.exc_info()[1]
                    try:
                        if self.lifecycle is not None:
                            self.lifecycle.checkpoint("cleanup")
                        self.verify_storage()
                        if os.path.lexists(snapshot):
                            actual, parent, readonly = _subvolume(snapshot)
                            expected = marker.get("snapshot_uuid")
                            if (parent != self.config["source_subvolume_uuid"] or not readonly
                                    or (expected is not None and actual != expected)):
                                raise RotationSourceError("Refusing to delete an unexpected source snapshot")
                            LOG.info("Deleting source snapshot")
                            run(["btrfs", "subvolume", "delete", str(snapshot)])
                            run(["btrfs", "filesystem", "sync", str(self.parent)])
                        os.unlink(self.marker.path.name, dir_fd=directory)
                        os.fsync(directory)
                    except (RotationAPIError, RotationSourceError, ExternalCopyError, OSError) as exc:
                        prefix = f"{original}; " if original is not None else ""
                        raise RotationSourceError(f"{prefix}source cleanup failed: {exc}") from exc
                else:
                    LOG.error("Source operation is unresolved; inspect Duplicati and marker %s",
                              self.marker.path)
