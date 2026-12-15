#!/usr/bin/env python3
"""Supervised Duplicati lifecycle and manual rotation controller."""

import argparse
import asyncio
from contextlib import contextmanager, suppress
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import stat
import struct
import sys
import time
import uuid

import duplicati_manager as manager
from duplicati_rotation_api import CredentialStore, DuplicatiAPI, RotationAPIError
from rotation_disk import RotationDiskError, _unmounted_empty
from rotation_external import ExternalCopyError
from rotation_journal import JournalError, RotationJournal
from rotation_manual import ManualRotationError, execute, load_config, operation_lock
from rotation_source import RotationSourceError, SourceSnapshot, is_root_source


STATE = Path("/var/lib/duplicati-backup/controller.json")
SOCKET = Path("/run/duplicati-backup/control.sock")
MONITOR_INTERVAL = 60
WATCHDOG_INTERVAL = 15
PROBE_TIMEOUT = 60
STOP_TIMEOUT = 120
LIMIT = 8192
LOG = logging.getLogger(__name__)
ERRORS = (manager.GuardError, RotationAPIError, RotationDiskError, ExternalCopyError,
          JournalError, ManualRotationError, RotationSourceError, OSError, ValueError)


@contextmanager
def ownership():
    """Also exclude legacy lifecycle commands and offline recovery."""
    for parent in manager.LOCK.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise manager.GuardError("Untrusted manager lock parent: " + str(parent))
    fd = os.open(manager.LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1):
            raise manager.GuardError("Untrusted manager ownership lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise manager.GuardError("Manager is running or a lifecycle operation is active") from exc
        yield
    finally:
        os.close(fd)


def rotation_config():
    return load_config(manager.ROOT / "rotation.json")


def source_for(config):
    source = SourceSnapshot(config["source"], None, config["state_directory"])
    mounts = manager.check_configuration()
    expected = {"/data": config["source"]["data_path"], "/backup-repositories": str(source.repository)}
    if manager.PROJECT != config["source"]["project"] or any(
            mounts[target][0] != path for target, path in expected.items()):
        raise manager.GuardError("Manager and rotation source configurations disagree")
    manager.check_mounts(mounts)
    source.verify_storage()
    return source


def recovery_clear(config):
    directory = Path(config["state_directory"])
    if os.path.lexists(directory / "source-operation.json"):
        raise manager.GuardError("Unresolved source-operation marker; investigate before recovery")
    if RotationJournal(directory).status()["transaction"] is not None:
        raise manager.GuardError("Unresolved rotation transaction; recover it offline")
    _unmounted_empty(Path(config["external_mount"]))
    for disk in config["disks"]:
        if os.path.lexists("/dev/mapper/duplicati-rotation-" + disk["luks_uuid"]):
            raise manager.GuardError("An external mapper remains open; investigate offline")


def read_state():
    store = CredentialStore(STATE)
    with store.locked() as directory:
        if not os.path.lexists(STATE):
            return None
        data = store.read(directory)
    if (set(data) != {"version", "state", "fault", "container", "operation"}
            or data.get("version") != 1 or data.get("state") not in ("starting", "running", "stopped", "fault")
            or not isinstance(data.get("fault"), (str, type(None)))
            or ((data["state"] == "fault") != (data["fault"] is not None))
            or (data["fault"] is not None and not data["fault"])
            or (data["container"] is not None and (
                not isinstance(data["container"], str) or not re.fullmatch("[a-f0-9]{64}", data["container"])))
            or (data["operation"] is not None and not isinstance(data["operation"], dict))):
        raise manager.GuardError("Invalid controller state; inspect it offline")
    operation = data["operation"]
    if operation is not None and (
            set(operation) != {"id", "disk", "status", "phase", "percent", "progress", "error"}
            or not isinstance(operation["id"], str) or not re.fullmatch("[a-f0-9]{32}", operation["id"])
            or not isinstance(operation["disk"], str)
            or not re.fullmatch("[a-f0-9-]{36}", operation["disk"])
            or operation["status"] not in ("running", "succeeded", "failed", "skipped", "interrupted")
            or operation["phase"] not in ("preflight", "pausing", "snapshotting", "restarting", "copying", "cleanup")
            or (operation["percent"] is not None and (
                type(operation["percent"]) is not int or not 0 <= operation["percent"] <= 100))
            or any(not isinstance(operation[field], (str, type(None))) for field in ("progress", "error"))):
        raise manager.GuardError("Invalid controller operation; inspect it offline")
    return data


def write_state(data):
    store = CredentialStore(STATE)
    with store.locked() as directory:
        store.write(directory, data)


def notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as connection:
            connection.connect(address)
            connection.sendall(message.encode())


def probe(expected):
    config = rotation_config()
    source = source_for(config)
    running = None if expected == "transition" else expected == "running"
    identity = source.container.inspect(config["source"]["container"], running)
    return {"container": identity}


def bootstrap():
    for unit in ("duplicati-monitor.service", "duplicati-monitor.timer", "duplicati-emergency.service"):
        fields = dict(line.split("=", 1) for line in manager.run([
            "systemctl", "show", unit, "--property=ActiveState,UnitFileState",
        ]).splitlines() if "=" in line)
        if (fields.get("ActiveState") != "inactive"
                or fields.get("UnitFileState", "") not in ("", "disabled", "masked", "static")):
            raise manager.GuardError("Legacy unit must be inactive and disabled: " + unit)
    config = rotation_config()
    recovery_clear(config)
    source = source_for(config)
    output = manager.run([
        "docker", "ps", "-a", "--no-trunc", "-q",
        "--filter", "label=com.docker.compose.project=" + manager.PROJECT,
        "--filter", "label=com.docker.compose.service=duplicati",
    ]).split()
    if not output:
        key = manager.read_settings_key()
        source.verify_storage()
        manager.run(manager.compose_args() + [
            "up", "-d", "--no-recreate", "--no-deps", "--pull", "never", "duplicati",
        ], env={**manager.BASE_ENV, "DUPLICATI_SETTINGS_ENCRYPTION_KEY": key}, timeout=120)
    else:
        if len(output) != 1:
            raise manager.GuardError("Ambiguous existing Duplicati containers")
        running = source.container._inspect(output[0], ".State.Running")
        if type(running) is not bool:
            raise manager.GuardError("Invalid Docker running state")
        source.container.inspect(output[0], running)
        if not running:
            source.verify_storage()
            manager.run(["docker", "start", output[0]], timeout=120)
    return probe("running")


def stop_without_force():
    containers = manager.running_containers()
    if containers:
        manager.run(["docker", "stop", "--time", "-1", *containers], timeout=STOP_TIMEOUT)


def failure_cleanup():
    if os.environ.get("SERVICE_RESULT") == "success":
        return
    errors = []
    try:
        data = read_state() or {"version": 1, "operation": None, "container": None}
        data.update(state="fault", fault="Controller failed; inspect workers, mounts and journals before reset")
        write_state(data)
    except ERRORS as exc:
        errors.append(str(exc))
    try:
        stop_without_force()
    except ERRORS as exc:
        errors.append(str(exc))
    if errors:
        raise manager.GuardError("Failure cleanup incomplete: " + "; ".join(errors))


class WorkerLifecycle:
    def __init__(self, connection):
        self.stream = connection.makefile("rwb", buffering=0)

    def request(self, action, **fields):
        self.stream.write(json.dumps({"action": action, **fields}).encode() + b"\n")
        line = self.stream.readline(LIMIT + 1)
        if len(line) > LIMIT or not line.endswith(b"\n"):
            raise RotationSourceError("Controller lifecycle channel closed or invalid")
        response = json.loads(line)
        if response != {"ok": True}:
            raise RotationSourceError("Controller refused lifecycle action: " + str(response.get("error")))

    def checkpoint(self, phase):
        self.request("checkpoint", phase=phase)

    def stop(self, identity):
        self.request("stop", container=identity)

    def restart(self, identity):
        self.request("restart", container=identity)


def rotation_worker(fd, disk, confirmed):
    with socket.socket(fileno=fd) as connection:
        lifecycle = WorkerLifecycle(connection)
        try:
            config = rotation_config()
            settings = config["api"]
            api = DuplicatiAPI(settings["url"], settings["credentials"], settings["ca_file"],
                               connect_ip=settings["connect_ip"])
            state, idle = api.status()
            if state != "Running" or not idle:
                result = {"action": "done", "result": "skipped", "error": "Duplicati is busy, paused or queued"}
            else:
                execute(config, "run", disk, confirmed, lifecycle=lifecycle)
                result = {"action": "done", "result": "succeeded", "error": None}
        except ERRORS as exc:
            LOG.error("Rotation failed: %s", exc)
            result = {"action": "done", "result": "failed", "error": str(exc)[:2048]}
        lifecycle.stream.write(json.dumps(result).encode() + b"\n")
        lifecycle.stream.close()


async def terminate_group(process):
    # The leader may already have exited while descendants still hold pipes.
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        LOG.error("Worker group %s did not terminate gracefully", process.pid)
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await asyncio.wait_for(process.wait(), 5)


class Controller:
    def __init__(self):
        self.state = {"version": 1, "state": "starting", "fault": None, "container": None, "operation": None}
        self.expected = "running"
        self.generation = 0
        self.stopping = False
        self.stop_event = asyncio.Event()
        self.lifecycle_lock = asyncio.Lock()
        self.rotation_task = None
        self.worker = None
        self.lifecycle_process = None
        self.fault_stop_attempted = False

    def persist(self):
        write_state(self.state)

    def allowed(self):
        if self.state["state"] != "running" or self.stopping:
            raise manager.GuardError("Controller is faulted or stopping")

    async def command(self, *args, timeout=PROBE_TIMEOUT, lifecycle=False):
        if lifecycle:
            self.allowed()
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        if lifecycle:
            self.lifecycle_process = process
        try:
            if lifecycle:
                self.allowed()
            output, error = await asyncio.wait_for(process.communicate(), timeout)
        finally:
            await terminate_group(process)
            if lifecycle:
                self.lifecycle_process = None
        if process.returncode:
            # Do not echo configuration or environment from subprocesses.
            raise manager.GuardError(f"{Path(args[0]).name} failed: {error.decode(errors='replace')[-2048:]}")
        return output.decode()

    async def helper(self, action, *args, timeout=PROBE_TIMEOUT):
        output = await self.command(sys.executable, str(Path(__file__).resolve()), action, *args, timeout=timeout)
        result = json.loads(output)
        if not isinstance(result, dict):
            raise manager.GuardError("Invalid controller helper response")
        return result

    async def check(self):
        generation = self.generation
        try:
            result = await self.helper("_probe", self.expected)
        except (*ERRORS, TimeoutError):
            if generation != self.generation:
                return False
            raise
        if self.state["container"] is not None and result.get("container") != self.state["container"]:
            raise manager.GuardError("Duplicati container identity changed")
        return generation == self.generation

    async def fault(self, reason):
        reason = str(reason) or type(reason).__name__
        self.state.update(state="fault", fault=self.state["fault"] or reason[:2048])
        operation = self.state["operation"]
        if operation is not None and operation["status"] == "running":
            operation.update(status="failed", error=str(reason)[:2048])
        self.persist()
        LOG.error("Controller fault: %s", reason)
        if not self.fault_stop_attempted:
            self.fault_stop_attempted = True
            if self.lifecycle_process is not None:
                await terminate_group(self.lifecycle_process)
            if self.worker is not None:
                await terminate_group(self.worker)
            try:
                await self.command(sys.executable, str(Path(__file__).resolve()), "_stop", timeout=STOP_TIMEOUT + 5)
            except (*ERRORS, TimeoutError) as exc:
                self.state["fault"] += "; stop unconfirmed: " + str(exc)[:1024]
                self.persist()
                LOG.error("Emergency stop unconfirmed: %s", exc)

    async def lifecycle(self, event):
        async with self.lifecycle_lock:
            self.allowed()
            operation = self.state["operation"]
            action = event.get("action")
            if action == "checkpoint":
                phase = event.get("phase")
                if phase not in ("preflight", "pausing", "snapshotting", "restarting", "copying", "cleanup"):
                    raise manager.GuardError("Invalid rotation phase")
                operation["phase"] = phase
                self.persist()
                return
            if event.get("container") != self.state["container"] or action not in ("stop", "restart"):
                raise manager.GuardError("Invalid lifecycle request or container")
            if (action == "stop" and self.expected != "running"
                    or action == "restart" and self.expected != "stopped"):
                raise manager.GuardError("Unexpected lifecycle transition")
            await self.check()
            self.allowed()
            self.expected = "transition"
            self.generation += 1
            args = (["docker", "stop", "--time", "-1"] if action == "stop" else ["docker", "start"])
            await self.command(*args, self.state["container"], timeout=STOP_TIMEOUT, lifecycle=True)
            self.allowed()
            self.expected = "stopped" if action == "stop" else "running"
            self.generation += 1
            await self.check()

    async def monitor(self):
        while not self.stopping:
            if self.state["fault"] is None:
                try:
                    if not await self.check():
                        continue
                except (*ERRORS, TimeoutError) as exc:
                    await self.fault(exc)
            else:
                try:
                    await self.command(sys.executable, str(Path(__file__).resolve()), "_stop",
                                       timeout=STOP_TIMEOUT + 5)
                except (*ERRORS, TimeoutError) as exc:
                    LOG.error("Latched-fault stop retry unconfirmed: %s", exc)
            notify("WATCHDOG=1")
            try:
                await asyncio.wait_for(self.stop_event.wait(), MONITOR_INTERVAL)
            except TimeoutError:
                pass

    async def heartbeat(self, monitoring):
        while not self.stopping and not monitoring.done():
            notify("WATCHDOG=1")
            try:
                await asyncio.wait_for(self.stop_event.wait(), WATCHDOG_INTERVAL)
            except TimeoutError:
                pass

    async def progress(self, stream):
        while line := await stream.readline():
            message = line.decode(errors="replace").strip()
            LOG.info("Rotation: %s", message)
            match = re.search(r"Copy progress: \[[#-]+\]\s+(\d+)%", message)
            if match:
                self.state["operation"]["progress"] = message
                self.state["operation"]["percent"] = int(match.group(1))

    async def rotate(self, disk, confirmed):
        parent, child = socket.socketpair()
        parent.setblocking(False)
        result = None
        try:
            self.worker = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).resolve()), "_rotate", str(child.fileno()),
                disk, str(int(confirmed)), pass_fds=(child.fileno(),),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            child.close()
            reader, writer = await asyncio.open_connection(sock=parent, limit=LIMIT)
            progress = asyncio.create_task(self.progress(self.worker.stderr))
            try:
                while line := await reader.readline():
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise manager.GuardError("Invalid rotation worker event")
                    if event.get("action") == "done":
                        if event.get("result") not in ("succeeded", "failed", "skipped"):
                            raise manager.GuardError("Invalid rotation outcome")
                        result = event
                        break
                    try:
                        await self.lifecycle(event)
                        response = {"ok": True}
                    except (*ERRORS, TimeoutError) as exc:
                        await self.fault(exc)
                        response = {"ok": False, "error": str(exc)[:2048]}
                    writer.write(json.dumps(response).encode() + b"\n")
                    await writer.drain()
                await asyncio.wait_for(self.worker.wait(), 10)
                if result is None or self.worker.returncode:
                    raise manager.GuardError("Rotation worker exited without a confirmed outcome")
            finally:
                writer.close()
                await terminate_group(self.worker)
                await progress
            if self.state["fault"]:
                result.update(result="failed", error=self.state["fault"])
            self.state["operation"].update(status=result["result"], error=result.get("error"))
            config = rotation_config()
            if os.path.lexists(Path(config["state_directory"]) / "source-operation.json"):
                await self.fault("Rotation left unresolved source state")
            if self.expected != "running":
                await self.fault("Rotation did not restore the expected running state")
        except (*ERRORS, TimeoutError) as exc:
            self.state["operation"].update(status="failed", error=str(exc)[:2048])
            await self.fault(exc)
        finally:
            parent.close()
            child.close()
            if self.worker is not None:
                await terminate_group(self.worker)
            self.worker = None
            if self.stopping:
                self.state["operation"]["status"] = "interrupted"
            self.persist()
            LOG.info("Operation %s: %s", self.state["operation"].get("id"),
                     self.state["operation"]["status"])

    async def request(self, request):
        if request == {"command": "status"}:
            return {"ok": True, **self.state,
                    "container_state": self.expected if self.state["state"] == "running" else "unknown"}
        if (not isinstance(request, dict) or set(request) != {
                "command", "disk", "disposable", "confirm_root_mirror"} or request["command"] != "rotate"):
            raise manager.GuardError("Invalid request")
        self.allowed()
        if self.rotation_task is not None and not self.rotation_task.done():
            raise manager.GuardError("A rotation is already active; request not queued")
        if request["disposable"] is not True or type(request["confirm_root_mirror"]) is not bool:
            raise manager.GuardError("Explicit disposable-media acknowledgement required")
        config = rotation_config()
        disk = request["disk"]
        if not isinstance(disk, str) or sum(d.get("luks_uuid") == disk for d in config["disks"]) != 1:
            raise manager.GuardError("Select exactly one enrolled disk UUID")
        if is_root_source(config["source"]["repository"]) and not request["confirm_root_mirror"]:
            raise manager.GuardError("Root mirror acknowledgement required")
        with operation_lock(Path(config["state_directory"])):
            pass
        operation = {"id": uuid.uuid4().hex, "disk": disk, "status": "running",
                     "phase": "preflight", "percent": None, "progress": None, "error": None}
        self.state["operation"] = operation
        self.persist()
        self.rotation_task = asyncio.create_task(self.rotate(disk, request["confirm_root_mirror"]))
        LOG.info("Accepted operation %s for disk %s", operation["id"], disk)
        return {"ok": True, "accepted": True, "operation": operation["id"]}

    async def client(self, reader, writer):
        try:
            credentials = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", credentials)[1] != 0:
                raise manager.GuardError("Root peer required")
            line = await asyncio.wait_for(reader.readline(), 5)
            if len(line) > LIMIT or not line.endswith(b"\n"):
                raise manager.GuardError("Invalid request framing")
            response = await self.request(json.loads(line))
        except (*ERRORS, TimeoutError) as exc:
            LOG.warning("Controller request rejected: %s", exc)
            response = {"ok": False, "error": str(exc)[:2048]}
        try:
            writer.write(json.dumps(response).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 5)
        finally:
            writer.close()

    async def serve(self):
        previous = read_state()
        if previous is not None and previous["state"] != "stopped":
            self.state = previous
            await self.fault(previous.get("fault") or "Previous controller did not shut down cleanly")
        else:
            self.persist()
            try:
                config = rotation_config()
                with operation_lock(Path(config["state_directory"])):
                    startup = asyncio.create_task(self.helper("_bootstrap", timeout=180))
                    stopping = asyncio.create_task(self.stop_event.wait())
                    try:
                        done, _ = await asyncio.wait((startup, stopping), return_when=asyncio.FIRST_COMPLETED)
                        if stopping in done:
                            raise manager.GuardError("Controller startup interrupted; inspect container state")
                        result = await startup
                    finally:
                        for task in (startup, stopping):
                            if not task.done():
                                task.cancel()
                            with suppress(asyncio.CancelledError):
                                await task
                self.state.update(container=result["container"], state="running")
                self.persist()
            except (*ERRORS, TimeoutError) as exc:
                await self.fault(exc)
        SOCKET.parent.mkdir(mode=0o700, exist_ok=True)
        info = SOCKET.parent.lstat()
        if (SOCKET.parent.resolve(strict=True) != SOCKET.parent or info.st_uid != 0
                or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077):
            raise manager.GuardError("Untrusted runtime directory")
        if os.path.lexists(SOCKET):
            info = SOCKET.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
                raise manager.GuardError("Unexpected control socket path")
            SOCKET.unlink()
        server = await asyncio.start_unix_server(self.client, path=SOCKET, limit=LIMIT)
        SOCKET.chmod(0o600)
        monitoring = asyncio.create_task(self.monitor())
        heartbeat = asyncio.create_task(self.heartbeat(monitoring))
        notify("READY=1\nSTATUS=" + self.state["state"])
        try:
            await self.stop_event.wait()
        finally:
            self.stopping = True
            server.close()
            await server.wait_closed()
            monitoring.cancel()
            with suppress(asyncio.CancelledError):
                await monitoring
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
            active = self.rotation_task is not None and not self.rotation_task.done()
            if active:
                self.rotation_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.rotation_task
                self.state.update(state="fault", fault="Rotation interrupted by shutdown; inspect recovery evidence")
            try:
                await self.command(sys.executable, str(Path(__file__).resolve()), "_stop", timeout=STOP_TIMEOUT + 5)
            except (*ERRORS, TimeoutError) as exc:
                self.state.update(state="fault", fault="Shutdown stop unconfirmed: " + str(exc)[:2048])
            if self.state["fault"] is None:
                self.state["state"] = "stopped"
            self.persist()
            SOCKET.unlink(missing_ok=True)
        return 1 if self.state["fault"] else 0


def reset_fault():
    with ownership():
        config = rotation_config()
        with operation_lock(Path(config["state_directory"])):
            recovery_clear(config)
            source = source_for(config)
            source.container.inspect(config["source"]["container"], None)
            data = read_state()
            if data is None or data["state"] != "fault":
                raise manager.GuardError("No latched controller fault to reset")
            data.update(state="stopped", fault=None)
            write_state(data)
    print("Fault reset; service remains stopped. Start only after reviewing recovery state.")


def client_request(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(str(SOCKET))
        connection.sendall(json.dumps(payload).encode() + b"\n")
        with connection.makefile("rb") as stream:
            line = stream.readline(LIMIT + 1)
    if len(line) > LIMIT or not line.endswith(b"\n"):
        raise manager.GuardError("Invalid controller response")
    response = json.loads(line)
    if not response.get("ok"):
        raise manager.GuardError(str(response.get("error")))
    return response


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "status", "cleanup", "reset-fault"):
        commands.add_parser(name)
    rotate = commands.add_parser("rotate")
    rotate.add_argument("--disk", required=True)
    rotate.add_argument("--disposable", action="store_true", required=True)
    rotate.add_argument("--confirm-root-mirror", action="store_true")
    rotate.add_argument("--wait", action="store_true", help="follow progress until the accepted operation finishes")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if os.geteuid() != 0:
            raise manager.GuardError("Run as root")
        if args.command in ("status", "rotate"):
            request = {"command": args.command}
            if args.command == "rotate":
                request.update(disk=args.disk, disposable=args.disposable,
                               confirm_root_mirror=args.confirm_root_mirror)
            response = client_request(request)
            if args.command == "rotate" and args.wait:
                identifier = response["operation"]
                last = None
                while True:
                    response = client_request({"command": "status"})
                    operation = response.get("operation")
                    if operation is None or operation["id"] != identifier:
                        raise manager.GuardError("Operation status was replaced; inspect controller journal")
                    if operation["progress"] != last:
                        last = operation["progress"]
                        if last:
                            print(last, file=sys.stderr, flush=True)
                    if operation["status"] != "running":
                        print(json.dumps(response, indent=2))
                        return 0 if operation["status"] == "succeeded" else 1
                    time.sleep(1)
            print(json.dumps(response, indent=2))
            return 0
        manager.load_manager_configuration()
        if args.command == "cleanup":
            failure_cleanup()
        elif args.command == "reset-fault":
            reset_fault()
        else:
            with ownership():
                async def run():
                    controller = Controller()
                    loop = asyncio.get_running_loop()
                    def stop():
                        controller.stopping = True
                        controller.stop_event.set()
                    for signum in (signal.SIGTERM, signal.SIGINT):
                        loop.add_signal_handler(signum, stop)
                    return await controller.serve()
                return asyncio.run(run())
    except (*ERRORS, TimeoutError, KeyboardInterrupt) as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if os.geteuid() != 0:
            raise manager.GuardError("Root worker required")
        manager.load_manager_configuration()
        action = sys.argv[1]
        if action == "_probe" and len(sys.argv) == 3 and sys.argv[2] in ("running", "stopped", "transition"):
            print(json.dumps(probe(sys.argv[2])))
        elif action == "_bootstrap" and len(sys.argv) == 2:
            print(json.dumps(bootstrap()))
        elif action == "_stop" and len(sys.argv) == 2:
            stop_without_force()
        elif action == "_rotate" and len(sys.argv) == 5:
            rotation_worker(int(sys.argv[2]), sys.argv[3], bool(int(sys.argv[4])))
        else:
            raise manager.GuardError("Invalid internal worker invocation")
    except ERRORS as exc:
        LOG.error("%s", exc)
        sys.exit(1)
