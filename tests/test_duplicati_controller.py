import asyncio
from contextlib import nullcontext
import copy
import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


TOOLS = Path(__file__).resolve().parents[1] / "tools"
with patch.object(sys, "path", [str(TOOLS), *sys.path]):
    SPEC = importlib.util.spec_from_file_location("controller_tests", TOOLS / "duplicati_controller.py")
    controller = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(controller)

DISK = "00000000-0000-0000-0000-000000000001"
IDENTITY = "a" * 64
CONFIG = {"source": {"repository": "*", "container": "duplicati"}, "disks": [{"luks_uuid": DISK}],
          "state_directory": "/state", "external_mount": "/external"}


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.saved = []
        self.persistence = patch.object(controller, "write_state", side_effect=lambda state: self.saved.append(copy.deepcopy(state)))
        self.persistence.start()
        self.addCleanup(self.persistence.stop)
        self.manager = controller.Controller()
        self.manager.state.update(state="running", container=IDENTITY)
        self.manager.state["operation"] = {"status": "running", "phase": "preflight"}

    async def test_accepts_one_explicit_rotation_and_never_queues_duplicate(self):
        manager = self.manager
        finished = asyncio.Event()
        async def rotate(*_):
            await finished.wait()
        request = {"command": "rotate", "disk": DISK, "disposable": True, "confirm_root_mirror": True}
        with patch.object(controller, "rotation_config", return_value=CONFIG), \
                patch.object(controller, "operation_lock", return_value=nullcontext()), \
                patch.object(controller, "recovery_clear"), \
                patch.object(manager, "rotate", side_effect=rotate):
            response = await manager.request(request)
            self.assertTrue(response["accepted"])
            self.assertEqual(manager.state["operation"]["id"], response["operation"])
            self.assertEqual(manager.state["operation"]["status"], "running")
            with self.assertRaisesRegex(controller.manager.GuardError, "already active"):
                await manager.request(request)
            finished.set()
            await manager.rotation_task

    async def test_rejects_bad_requests_and_missing_acknowledgements_before_start(self):
        with patch.object(controller, "rotation_config", return_value=CONFIG):
            for request in (
                {"command": "start"},
                {"command": "rotate", "disk": DISK, "disposable": False, "confirm_root_mirror": True},
                {"command": "rotate", "disk": DISK, "disposable": True, "confirm_root_mirror": False},
                {"command": "rotate", "disk": "not-enrolled", "disposable": True, "confirm_root_mirror": True},
            ):
                with self.subTest(request=request), self.assertRaises(controller.manager.GuardError):
                    await self.manager.request(request)
        self.assertIsNone(self.manager.rotation_task)

    async def test_competing_operation_lock_blocks_request(self):
        request = {"command": "rotate", "disk": DISK, "disposable": True, "confirm_root_mirror": True}
        with patch.object(controller, "rotation_config", return_value=CONFIG), \
                patch.object(controller, "operation_lock", side_effect=controller.ManualRotationError("locked")):
            with self.assertRaisesRegex(controller.ManualRotationError, "locked"):
                await self.manager.request(request)
        self.assertIsNone(self.manager.rotation_task)

    async def test_fault_during_restart_validation_prevents_docker_start(self):
        manager = self.manager
        manager.expected = "stopped"
        started = asyncio.Event()
        release = asyncio.Event()
        async def check():
            started.set()
            await release.wait()
            return True
        with patch.object(manager, "check", side_effect=check), \
                patch.object(manager, "command", new_callable=AsyncMock) as command:
            restart = asyncio.create_task(manager.lifecycle({"action": "restart", "container": IDENTITY}))
            await started.wait()
            await manager.fault("internal mount lost")
            self.assertEqual(self.saved[-1]["state"], "fault")
            release.set()
            with self.assertRaisesRegex(controller.manager.GuardError, "faulted"):
                await restart
        self.assertFalse(any(call.args[:2] == ("docker", "start") for call in command.call_args_list))

    async def test_graceful_stop_is_bounded_and_never_requests_force_kill(self):
        manager = self.manager
        with patch.object(manager, "check", new_callable=AsyncMock, return_value=True), \
                patch.object(manager, "command", new_callable=AsyncMock) as command:
            await manager.lifecycle({"action": "stop", "container": IDENTITY})
        command.assert_awaited_once_with("docker", "stop", "--time", "-1", IDENTITY,
                                        timeout=120, lifecycle=True)
        self.assertEqual(manager.expected, "stopped")

    async def test_transition_epoch_retries_obsolete_monitor_result(self):
        async def obsolete(*_):
            self.manager.generation += 1
            raise controller.manager.GuardError("container stopped during old running check")
        with patch.object(self.manager, "helper", side_effect=obsolete):
            self.assertFalse(await self.manager.check())

    async def test_storage_and_unexpected_container_errors_are_not_ignored(self):
        with patch.object(self.manager, "helper", new_callable=AsyncMock,
                          side_effect=controller.manager.GuardError("source mount absent")):
            with self.assertRaisesRegex(controller.manager.GuardError, "source mount absent"):
                await self.manager.check()
        with patch.object(self.manager, "helper", new_callable=AsyncMock, return_value={"container": "b" * 64}):
            with self.assertRaisesRegex(controller.manager.GuardError, "identity changed"):
                await self.manager.check()

    async def test_fault_is_persisted_before_terminating_workers_and_stopping_container(self):
        manager = self.manager
        manager.worker = MagicMock()
        events = []
        async def terminate(_):
            self.assertEqual(manager.state["state"], "fault")
            self.assertEqual(self.saved[-1]["state"], "fault")
            events.append("terminate worker")
        async def stop(*_, **_kwargs):
            events.append("stop container")
        with patch.object(controller, "terminate_group", side_effect=terminate), \
                patch.object(manager, "command", side_effect=stop):
            await manager.fault("storage failed")
        self.assertEqual(events, ["terminate worker", "stop container"])
        self.assertEqual(manager.state["operation"]["status"], "failed")
        with self.assertRaises(controller.manager.GuardError):
            manager.allowed()

    async def test_monitor_latches_failure_and_still_notifies_watchdog(self):
        manager = self.manager
        async def failed_check():
            raise controller.manager.GuardError("device UUID changed")
        def notify(message):
            self.assertEqual(message, "WATCHDOG=1")
            manager.stop_event.set()
            manager.stopping = True
        with patch.object(manager, "check", side_effect=failed_check), \
                patch.object(manager, "command", new_callable=AsyncMock), \
                patch.object(controller, "notify", side_effect=notify):
            await manager.monitor()
        self.assertEqual(manager.state["state"], "fault")
        self.assertIn("device UUID changed", manager.state["fault"])

    async def test_command_timeout_terminates_the_supervised_process_group(self):
        process = MagicMock()
        process.communicate = AsyncMock(side_effect=TimeoutError)
        with patch.object(controller.asyncio, "create_subprocess_exec", new_callable=AsyncMock, return_value=process), \
                patch.object(controller, "terminate_group", new_callable=AsyncMock) as terminate:
            with self.assertRaises(TimeoutError):
                await self.manager.command("not-executed")
        terminate.assert_awaited_once_with(process)

    async def test_fault_while_spawning_lifecycle_client_cancels_the_new_process(self):
        process = MagicMock()
        process.communicate = AsyncMock()
        async def spawn(*_args, **_kwargs):
            self.manager.state.update(state="fault", fault="storage failed during spawn")
            return process
        with patch.object(controller.asyncio, "create_subprocess_exec", side_effect=spawn), \
                patch.object(controller, "terminate_group", new_callable=AsyncMock) as terminate:
            with self.assertRaisesRegex(controller.manager.GuardError, "faulted"):
                await self.manager.command("not-executed", lifecycle=True)
        terminate.assert_awaited_once_with(process)
        process.communicate.assert_not_awaited()
        self.assertIsNone(self.manager.lifecycle_process)

    async def test_watchdog_heartbeat_continues_during_bounded_monitor_work(self):
        monitoring = asyncio.create_task(asyncio.Event().wait())
        messages = []
        def notify(message):
            messages.append(message)
            if len(messages) == 2:
                self.manager.stopping = True
                self.manager.stop_event.set()
        try:
            with patch.object(controller, "WATCHDOG_INTERVAL", 0.01), \
                    patch.object(controller, "notify", side_effect=notify):
                await asyncio.wait_for(self.manager.heartbeat(monitoring), 1)
            self.assertEqual(messages, ["WATCHDOG=1", "WATCHDOG=1"])
            self.assertFalse(monitoring.done())
        finally:
            monitoring.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await monitoring

    async def test_real_command_deadline_reaps_the_child(self):
        create = asyncio.create_subprocess_exec
        processes = []
        async def launch(*args, **kwargs):
            process = await create(*args, **kwargs)
            processes.append(process)
            return process
        with patch.object(controller.asyncio, "create_subprocess_exec", side_effect=launch):
            with self.assertRaises(TimeoutError):
                await self.manager.command(sys.executable, "-c", "import time; time.sleep(60)", timeout=0.05)
        self.assertIsNotNone(processes[0].returncode)

    async def test_real_worker_channel_reports_progress_and_external_failure_without_stopping_backups(self):
        create = asyncio.create_subprocess_exec
        async def worker(*args, **kwargs):
            fd = args[3]
            script = (
                "import json,socket,sys\n"
                "s=socket.socket(fileno=int(sys.argv[1])); f=s.makefile('rwb',buffering=0)\n"
                "f.write(b'{\"action\":\"checkpoint\",\"phase\":\"copying\"}\\n'); f.readline()\n"
                "print('Copy progress: [##########----------]  50% (estimated)',file=sys.stderr,flush=True)\n"
                "f.write(b'{\"action\":\"done\",\"result\":\"failed\",\"error\":\"external disk full\"}\\n')\n"
            )
            return await create(sys.executable, "-c", script, fd, **kwargs)
        with patch.object(controller.asyncio, "create_subprocess_exec", side_effect=worker), \
                patch.object(controller, "rotation_config", return_value=CONFIG), \
                patch.object(controller.os.path, "lexists", return_value=False), \
                patch.object(self.manager, "command", new_callable=AsyncMock) as command:
            await self.manager.rotate(DISK, True)
        self.assertEqual(self.manager.state["operation"]["status"], "failed")
        self.assertEqual(self.manager.state["operation"]["error"], "external disk full")
        self.assertEqual(self.manager.state["operation"]["percent"], 50)
        self.assertIsNone(self.manager.state["fault"])
        command.assert_not_called()

    async def test_worker_exit_without_outcome_latches_fault(self):
        create = asyncio.create_subprocess_exec
        async def worker(*_args, **kwargs):
            return await create(sys.executable, "-c", "", **kwargs)
        with patch.object(controller.asyncio, "create_subprocess_exec", side_effect=worker), \
                patch.object(self.manager, "command", new_callable=AsyncMock) as command:
            await self.manager.rotate(DISK, True)
        self.assertIn("without a confirmed outcome", self.manager.state["fault"])
        self.assertEqual(self.manager.state["operation"]["status"], "failed")
        command.assert_awaited_once()

    async def test_shutdown_cancels_real_worker_and_marks_operation_interrupted(self):
        create = asyncio.create_subprocess_exec
        ready = asyncio.Event()
        processes = []
        lifecycle = self.manager.lifecycle
        async def checkpoint(event):
            await lifecycle(event)
            ready.set()
        async def worker(*args, **kwargs):
            script = (
                "import socket,sys,time\n"
                "s=socket.socket(fileno=int(sys.argv[1])); f=s.makefile('rwb',buffering=0)\n"
                "f.write(b'{\"action\":\"checkpoint\",\"phase\":\"copying\"}\\n'); f.readline()\n"
                "time.sleep(60)\n"
            )
            process = await create(sys.executable, "-c", script, args[3], **kwargs)
            processes.append(process)
            return process
        with patch.object(controller.asyncio, "create_subprocess_exec", side_effect=worker), \
                patch.object(self.manager, "lifecycle", side_effect=checkpoint):
            task = asyncio.create_task(self.manager.rotate(DISK, True))
            try:
                await asyncio.wait_for(ready.wait(), 2)
            finally:
                self.manager.stopping = True
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertIsNotNone(processes[0].returncode)
        self.assertEqual(self.manager.state["operation"]["status"], "interrupted")
        self.assertIsNone(self.manager.worker)

    async def test_socket_protocol_requires_root_and_complete_framing(self):
        for uid, payload, expected in (
                (0, b'{"command":"status"}\n', True),
                (1000, b'{"command":"status"}\n', False),
                (0, b'{"command":"status"}', False)):
            with self.subTest(uid=uid, payload=payload):
                reader = asyncio.StreamReader()
                reader.feed_data(payload)
                reader.feed_eof()
                writer = MagicMock()
                writer.drain = AsyncMock()
                writer.get_extra_info.return_value.getsockopt.return_value = struct.pack("3i", 1, uid, 0)
                await self.manager.client(reader, writer)
                response = json.loads(writer.write.call_args.args[0])
                self.assertEqual(response["ok"], expected)
                if expected:
                    self.assertEqual(response["container"], IDENTITY)
                    self.assertEqual(response["container_state"], "running")
                writer.close.assert_called_once_with()

    async def test_empty_timeout_message_still_latches_a_nonempty_fault(self):
        with patch.object(self.manager, "command", new_callable=AsyncMock):
            await self.manager.fault(TimeoutError())
        self.assertEqual(self.manager.state["fault"], "TimeoutError")
        with self.assertRaises(controller.manager.GuardError):
            self.manager.allowed()

    async def test_worker_lifecycle_uses_private_channel_and_rejects_closed_channel(self):
        parent, child = socket.socketpair()
        self.addCleanup(parent.close)
        self.addCleanup(child.close)
        parent.setblocking(False)
        lifecycle = controller.WorkerLifecycle(child)
        self.addCleanup(lifecycle.stream.close)
        task = asyncio.create_task(asyncio.to_thread(lifecycle.checkpoint, "snapshotting"))
        raw = await asyncio.get_running_loop().sock_recv(parent, 8192)
        self.assertEqual(json.loads(raw), {"action": "checkpoint", "phase": "snapshotting"})
        await asyncio.get_running_loop().sock_sendall(parent, b'{"ok":true}\n')
        await task
        parent.close()
        with self.assertRaises((controller.RotationSourceError, BrokenPipeError)):
            await asyncio.to_thread(lifecycle.restart, IDENTITY)

    async def test_abrupt_previous_exit_never_bootstraps_automatically(self):
        manager = self.manager
        previous = copy.deepcopy(manager.state)
        previous["state"] = "running"
        runtime = MagicMock()
        runtime.parent.lstat.return_value.st_uid = 0
        runtime.parent.lstat.return_value.st_mode = 0o40700
        runtime.parent.resolve.return_value = runtime.parent
        server = MagicMock()
        server.wait_closed = AsyncMock()
        manager.stop_event.set()
        with patch.object(controller, "read_state", return_value=previous), \
                patch.object(controller, "SOCKET", runtime), \
                patch.object(controller.os.path, "lexists", return_value=False), \
                patch.object(controller.asyncio, "start_unix_server", new_callable=AsyncMock, return_value=server), \
                patch.object(controller, "notify"), \
                patch.object(manager, "helper", new_callable=AsyncMock) as helper, \
                patch.object(manager, "command", new_callable=AsyncMock):
            self.assertEqual(await manager.serve(), 1)
        helper.assert_not_called()
        self.assertEqual(manager.state["state"], "fault")

    async def test_normal_shutdown_and_interrupted_startup_record_different_outcomes(self):
        start_unix_server = asyncio.start_unix_server
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                manager = controller.Controller()
                runtime = MagicMock()
                runtime.parent.lstat.return_value.st_uid = 0
                runtime.parent.lstat.return_value.st_mode = 0o40700
                runtime.parent.resolve.return_value = runtime.parent
                cancelled = asyncio.Event()
                async def startup(*_args, **_kwargs):
                    if interrupted:
                        manager.stopping = True
                        manager.stop_event.set()
                        try:
                            await asyncio.Event().wait()
                        finally:
                            cancelled.set()
                    return {"container": IDENTITY}
                async def listen(*_args, **_kwargs):
                    path = Path(directory) / "control.sock"
                    runtime.unlink.side_effect = path.unlink
                    server = await start_unix_server(lambda reader, writer: writer.close(), path=path)
                    manager.stop_event.set()
                    return server
                with tempfile.TemporaryDirectory() as directory, \
                        patch.object(controller, "read_state", return_value=None), \
                        patch.object(controller, "rotation_config", return_value=CONFIG), \
                        patch.object(controller, "operation_lock", return_value=nullcontext()), \
                        patch.object(controller, "SOCKET", runtime), \
                        patch.object(controller.os.path, "lexists", return_value=False), \
                        patch.object(controller.asyncio, "start_unix_server", side_effect=listen), \
                        patch.object(controller, "notify"), \
                        patch.object(manager, "helper", side_effect=startup), \
                        patch.object(manager, "command", new_callable=AsyncMock) as command:
                    self.assertEqual(await manager.serve(), int(interrupted))
                self.assertEqual(manager.state["state"], "fault" if interrupted else "stopped")
                self.assertEqual(cancelled.is_set(), interrupted)
                self.assertTrue(any(call.args[-1] == "_stop" for call in command.call_args_list))


class RecoveryTests(unittest.TestCase):
    def test_durable_fault_round_trip_and_invalid_state_are_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "controller.json"
            api = sys.modules["duplicati_rotation_api"]
            with patch.object(controller, "STATE", path), patch.object(api, "ROOT_UID", os.getuid()):
                self.assertIsNone(controller.read_state())
                data = {"version": 1, "state": "fault", "fault": "mount missing",
                        "container": None, "operation": None}
                controller.write_state(data)
                self.assertEqual(controller.read_state(), data)
                controller.write_state({**data, "operation": {}})
                with self.assertRaisesRegex(controller.manager.GuardError, "Invalid controller operation"):
                    controller.read_state()
                controller.write_state({**data, "state": "stopped"})
                with self.assertRaisesRegex(controller.manager.GuardError, "Invalid controller state"):
                    controller.read_state()
                controller.write_state({"version": 0, "state": "running"})
                with self.assertRaisesRegex(controller.manager.GuardError, "Invalid controller state"):
                    controller.read_state()

    def test_cleanup_runs_on_failure_without_socket_or_lock_and_skips_success(self):
        with patch.dict(os.environ, {"SERVICE_RESULT": "watchdog"}), \
                patch.object(controller, "read_state", return_value=None), \
                patch.object(controller, "write_state") as write, \
                patch.object(controller, "stop_without_force") as stop, \
                patch.object(controller, "ownership") as ownership:
            controller.failure_cleanup()
            self.assertEqual(write.call_args.args[0]["state"], "fault")
            stop.assert_called_once_with()
            ownership.assert_not_called()
        with patch.dict(os.environ, {"SERVICE_RESULT": "success"}), \
                patch.object(controller, "stop_without_force") as stop:
            controller.failure_cleanup()
            stop.assert_not_called()

    def test_cleanup_still_stops_if_durable_state_cannot_be_read(self):
        with patch.dict(os.environ, {"SERVICE_RESULT": "exit-code"}), \
                patch.object(controller, "read_state", side_effect=controller.RotationAPIError("corrupt state")), \
                patch.object(controller, "stop_without_force") as stop:
            with self.assertRaisesRegex(controller.manager.GuardError, "incomplete"):
                controller.failure_cleanup()
            stop.assert_called_once_with()

    def test_offline_reset_requires_clear_journals_and_never_starts_container(self):
        source = MagicMock()
        data = {"version": 1, "state": "fault", "fault": "failure"}
        with patch.object(controller, "ownership", return_value=nullcontext()), \
                patch.object(controller, "rotation_config", return_value=CONFIG), \
                patch.object(controller, "operation_lock", return_value=nullcontext()), \
                patch.object(controller, "recovery_clear") as clear, \
                patch.object(controller, "source_for", return_value=source), \
                patch.object(controller, "read_state", return_value=data), \
                patch.object(controller, "write_state") as write, \
                patch.object(controller.manager, "run") as run:
            controller.reset_fault()
        clear.assert_called_once_with(CONFIG)
        self.assertEqual(write.call_args.args[0]["state"], "stopped")
        run.assert_not_called()

    def test_bootstrap_adopts_existing_container_without_recreating_it(self):
        source = MagicMock()
        source.container._inspect.return_value = True
        with patch.object(controller, "rotation_config", return_value=CONFIG), \
                patch.object(controller, "recovery_clear"), \
                patch.object(controller, "source_for", return_value=source), \
                patch.object(controller, "probe", return_value={"container": IDENTITY}), \
                patch.object(controller.manager, "run", side_effect=[
                    "ActiveState=inactive\nUnitFileState=disabled\n",
                    "ActiveState=inactive\nUnitFileState=disabled\n",
                    "ActiveState=inactive\nUnitFileState=static\n", IDENTITY,
                ]) as run:
            self.assertEqual(controller.bootstrap(), {"container": IDENTITY})
        self.assertFalse(any("up" in call.args[0] or "start" in call.args[0] for call in run.call_args_list))

    def test_bootstrap_start_and_create_recheck_storage_before_mutation(self):
        for existing, healthy in ((False, True), (True, True), (True, False)):
            with self.subTest(existing=existing, healthy=healthy):
                source = MagicMock()
                source.container._inspect.return_value = False
                if not healthy:
                    source.verify_storage.side_effect = controller.manager.GuardError("mount disappeared")
                calls = []
                def run(args, **_kwargs):
                    calls.append(args)
                    if args[0] == "systemctl":
                        return "ActiveState=inactive\nUnitFileState=disabled\n"
                    if args[:2] == ["docker", "ps"]:
                        return IDENTITY if existing else ""
                    source.verify_storage.assert_called_once_with()
                    return ""
                with patch.object(controller, "rotation_config", return_value=CONFIG), \
                        patch.object(controller, "recovery_clear"), \
                        patch.object(controller, "source_for", return_value=source), \
                        patch.object(controller, "probe", return_value={"container": IDENTITY}), \
                        patch.object(controller.manager, "read_settings_key", return_value="test-key"), \
                        patch.object(controller.manager, "run", side_effect=run):
                    if healthy:
                        self.assertEqual(controller.bootstrap(), {"container": IDENTITY})
                    else:
                        with self.assertRaisesRegex(controller.manager.GuardError, "mount disappeared"):
                            controller.bootstrap()
                mutations = [args for args in calls if args[:2] == ["docker", "start"] or "up" in args]
                self.assertEqual(len(mutations), int(healthy))
                if healthy and not existing:
                    self.assertIn("--no-recreate", mutations[0])
                    self.assertIn("--pull", mutations[0])

    def test_legacy_cli_cannot_bypass_controller_lifecycle(self):
        result = subprocess.run([sys.executable, str(TOOLS / "duplicati_manager.py"), "start"],
                                text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid choice", result.stderr)


if __name__ == "__main__":
    unittest.main()
