#!/usr/bin/env python3
"""Manage the host-local Duplicati container and validate its storage."""

import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid


ROOT = Path("/etc/duplicati-backup")
KEY = Path("/etc/duplicati-backup/private/duplicati-settings.key")
LOCK = Path("/var/lib/duplicati-backup/guard.lock")
PROJECT = "duplicati-poc"
MOUNT_SETTINGS = {
    "/data": ("DUPLICATI_DATA_FILESYSTEM_UUID", "DUPLICATI_DATA_FILESYSTEM_ROOT"),
    "/backup-repositories": ("BACKUP_REPOSITORY_FILESYSTEM_UUID", "BACKUP_REPOSITORY_FILESYSTEM_ROOT"),
}
BASE_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}


class GuardError(Exception):
    pass


def load_manager_configuration():
    global PROJECT, KEY
    path = ROOT / "configs/manager.json"
    try:
        metadata = path.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0
                or stat.S_IMODE(metadata.st_mode) & 0o077 or metadata.st_nlink != 1):
            raise GuardError("Manager configuration must be a root-owned private regular file")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {"project", "settings_key"}:
            raise GuardError("Invalid manager configuration")
        project, key = data["project"], data["settings_key"]
        if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
            raise GuardError("Invalid manager project name")
        if (not isinstance(key, str) or "\x00" in key or not os.path.isabs(key)
                or os.path.normpath(key) != key):
            raise GuardError("Settings key must be a normalized absolute path")
        PROJECT, KEY = project, Path(key)
    except (OSError, ValueError, UnicodeError) as exc:
        raise GuardError(f"Cannot read manager configuration: {exc}") from exc


def run(args, *, env=None, timeout=30):
    try:
        result = subprocess.run(
            args, env=env or BASE_ENV, text=True, capture_output=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuardError(f"{args[0]} could not complete: {exc}") from exc
    if result.returncode:
        raise GuardError(f"{args[0]} failed with exit status {result.returncode}")
    return result.stdout


def compose_args():
    return [
        "docker", "compose", "--project-directory", str(ROOT),
        "--env-file", str(ROOT / "configs/compose.env"),
        "-f", str(ROOT / "compose.yaml"),
    ]


def parse_json(output, description):
    try:
        return json.loads(output)
    except (ValueError, TypeError) as exc:
        raise GuardError(f"Invalid {description} JSON") from exc


def check_configuration():
    env = {**BASE_ENV, "DUPLICATI_SETTINGS_ENCRYPTION_KEY": "validation-only"}
    config = parse_json(run(compose_args() + ["config", "--format", "json"], env=env), "Compose")
    environment = {}
    for line in run(compose_args() + ["config", "--environment"], env=env).splitlines():
        name, separator, value = line.partition("=")
        if separator:
            if name in environment:
                raise GuardError(f"Duplicate Compose environment setting: {name}")
            environment[name] = value
    try:
        service = config["services"]["duplicati"]
        volumes = service["volumes"]
        if config["name"] != PROJECT or service.get("restart") != "no":
            raise GuardError("Unexpected Compose project name or restart policy")
        mounts = {}
        for target, (uuid_key, root_key) in MOUNT_SETTINGS.items():
            matches = [volume for volume in volumes if volume.get("target") == target]
            if len(matches) != 1 or matches[0].get("type") != "bind":
                raise GuardError(f"Unexpected Compose bind mount for {target}")
            source = matches[0].get("source")
            if not isinstance(source, str) or not os.path.isabs(source):
                raise GuardError(f"Compose bind mount source for {target} must be absolute")
            if uuid_key not in environment or root_key not in environment:
                raise GuardError(f"Missing filesystem identity settings for {target}: {uuid_key}, {root_key}")
            expected_uuid = environment[uuid_key]
            try:
                if str(uuid.UUID(expected_uuid)) != expected_uuid.lower():
                    raise ValueError
            except ValueError as exc:
                raise GuardError(f"Invalid filesystem UUID in {uuid_key}") from exc
            fsroot = environment[root_key]
            if not os.path.isabs(fsroot) or os.path.normpath(fsroot) != fsroot:
                raise GuardError(f"Invalid absolute filesystem root in {root_key}")
            mounts[target] = (source, expected_uuid.lower(), fsroot)
        for volume in volumes:
            target = volume.get("target", "")
            if target not in MOUNT_SETTINGS and any(
                target == "/" or target.startswith(protected + "/")
                or protected.startswith(target.rstrip("/") + "/")
                for protected in MOUNT_SETTINGS
            ):
                raise GuardError(f"Compose mount overlaps a protected target: {target}")
        return mounts
    except (KeyError, TypeError, AttributeError) as exc:
        raise GuardError("Missing or invalid Duplicati Compose configuration") from exc


def check_mounts(mounts):
    for source, expected_uuid, fsroot in mounts.values():
        if not Path(source).is_dir():
            raise GuardError(f"Required bind path is missing: {source}")
        output = run(["findmnt", "--json", "--target", source, "--output", "SOURCE,FSTYPE,UUID,FSROOT"])
        data = parse_json(output, "findmnt")
        try:
            filesystems = data["filesystems"]
            actual = filesystems[0]
            if len(filesystems) != 1 or (
                actual["fstype"], actual["uuid"], actual["fsroot"]
            ) != ("btrfs", expected_uuid, fsroot):
                raise GuardError(f"Unexpected filesystem identity for {source}")
            device = actual["source"].split("[", 1)[0]
            if not device.startswith("/dev/") or not Path(device).is_block_device():
                raise GuardError(f"Missing backing block device for {source}")
            probed_uuid = run(
                ["blkid", "--probe", "--output", "value", "--match-tag", "UUID", device],
                timeout=15,
            ).strip()
            if probed_uuid != expected_uuid:
                raise GuardError(f"Unexpected backing device UUID for {source}")
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise GuardError(f"Missing filesystem identity for {source}") from exc


def running_containers():
    output = run([
        "docker", "ps", "-q",
        "--filter", f"label=com.docker.compose.project={PROJECT}",
        "--filter", "label=com.docker.compose.service=duplicati",
    ])
    return output.split()


def check_containers(containers, expected_mounts):
    if len(containers) > 1:
        raise GuardError("More than one Duplicati PoC container is running")
    for container in containers:
        output = run(["docker", "inspect", "--format", "{{json .Mounts}}", container])
        mounts = parse_json(output, "Docker mounts")
        try:
            for target, (source, _, _) in expected_mounts.items():
                matches = [mount for mount in mounts if mount.get("Destination") == target]
                if len(matches) != 1 or matches[0].get("Type") != "bind" or matches[0].get("Source") != source:
                    raise GuardError(f"Running container has unexpected bind mount for {target}")
        except (TypeError, AttributeError) as exc:
            raise GuardError("Invalid running container mounts") from exc
        policy = run(["docker", "inspect", "--format", "{{.HostConfig.RestartPolicy.Name}}", container]).strip()
        if policy != "no":
            raise GuardError("Running container has an unsafe Docker restart policy")


def stop_containers():
    containers = running_containers()
    if containers:
        run(["docker", "stop", "--time", "10", *containers], timeout=60)


def emergency_stop():
    errors = []
    try:
        run(["systemctl", "--no-block", "stop", "duplicati.service"])
    except GuardError as exc:
        errors.append(f"could not stop Duplicati unit: {exc}")
    try:
        stop_containers()
    except GuardError as exc:
        errors.append(f"could not stop Duplicati container: {exc}")
    if errors:
        raise GuardError("; ".join(errors))


def validate():
    mounts = check_configuration()
    check_mounts(mounts)
    check_containers(running_containers(), mounts)


def read_settings_key():
    try:
        if KEY.resolve(strict=True) != KEY:
            raise GuardError("Settings key path must not contain symlinks")
        for parent in KEY.parents:
            metadata = parent.stat()
            if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0
                    or stat.S_IMODE(metadata.st_mode) & 0o022):
                raise GuardError(f"Untrusted settings key parent: {parent}")
        fd = os.open(KEY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0
                    or stat.S_IMODE(metadata.st_mode) & 0o077 or metadata.st_nlink != 1):
                raise GuardError("Settings key must be a root-owned private regular file")
            key = stream.read(4097)
        if len(key) > 4096:
            raise GuardError("Settings key is too large")
        key = key.rstrip("\n")
    except (OSError, UnicodeError) as exc:
        raise GuardError(f"Unable to read settings key: {exc}") from exc
    if not key:
        raise GuardError("Settings key is empty")
    return key


def start():
    validate()
    key = read_settings_key()
    env = {**BASE_ENV, "DUPLICATI_SETTINGS_ENCRYPTION_KEY": key}
    run(compose_args() + ["up", "-d", "--force-recreate", "--no-deps", "--pull", "never", "duplicati"],
        env=env, timeout=180)
    validate()
    if len(running_containers()) != 1:
        raise GuardError("Duplicati container did not remain running after startup")


def locked_run(action):
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    try:
        fd = os.open(LOCK, flags, 0o600)
        with os.fdopen(fd, "r+") as lock:
            metadata = os.fstat(lock.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0:
                raise GuardError("Guard lock is not a root-owned regular file")
            fcntl.flock(lock, fcntl.LOCK_EX)
            if action == "stop":
                stop_containers()
                return
            try:
                if action == "start":
                    start()
                else:
                    validate()
            except GuardError:
                try:
                    stop_containers()
                except GuardError as stop_error:
                    print(f"ERROR: could not stop Duplicati: {stop_error}", file=sys.stderr)
                raise
    except OSError as exc:
        raise GuardError(f"Guard lock failed: {exc}") from exc


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("start", "monitor", "stop", "emergency-stop"):
        print("Usage: duplicati_manager.py {start|monitor|stop|emergency-stop}", file=sys.stderr)
        return 2
    try:
        load_manager_configuration()
        if sys.argv[1] == "emergency-stop":
            emergency_stop()
        else:
            locked_run(sys.argv[1])
    except GuardError as exc:
        print(f"ERROR: Duplicati guard: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
