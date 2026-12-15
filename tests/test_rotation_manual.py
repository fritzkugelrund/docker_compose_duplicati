from contextlib import contextmanager, nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


TOOLS = Path(__file__).resolve().parents[1] / "tools"
SPEC = importlib.util.spec_from_file_location("rotation_manual", TOOLS / "rotation_manual.py")
manual = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(TOOLS), *sys.path]):
    SPEC.loader.exec_module(manual)
disk_module = sys.modules["rotation_disk"]
source_module = sys.modules["rotation_source"]
api_module = sys.modules["duplicati_rotation_api"]

LUKS = "00000000-0000-0000-0000-000000000001"
FILESYSTEM = "00000000-0000-0000-0000-000000000002"
SOURCE = "00000000-0000-0000-0000-000000000003"
SNAPSHOT = "00000000-0000-0000-0000-000000000004"
CONTAINER = "a" * 64


class RotationDiskTests(unittest.TestCase):
    def setUp(self):
        self.record = {"luks_uuid": LUKS, "filesystem_uuid": FILESYSTEM, "key_file": "/private/key"}

    def exercise(self, failure=None, observed=FILESYSTEM):
        commands = []

        def fake_run(args):
            commands.append(args)
            operation = tuple(args[:2])
            if operation == failure:
                raise disk_module.ExternalCopyError("simulated failure")
            return observed if args[0] == "blkid" else ""

        class FakeDisk:
            def __init__(self, *_):
                pass

            def verify(self):
                commands.append(["verify"])

        with patch.object(disk_module, "_private_file"), \
                patch.object(disk_module, "_unmounted_empty"), \
                patch.object(disk_module, "find_enrolled_disk", return_value=("/dev/test", {"uuid": LUKS})), \
                patch.object(disk_module.os.path, "lexists", return_value=False), \
                patch.object(disk_module, "BtrfsExternal", FakeDisk), \
                patch.object(disk_module, "run", side_effect=fake_run):
            try:
                with disk_module.mounted_disk(self.record, "/mount"):
                    commands.append(["copy"])
                error = None
            except disk_module.RotationDiskError as exc:
                error = str(exc)
        return commands, error

    def test_mount_and_cleanup_order(self):
        commands, error = self.exercise()
        self.assertIsNone(error)
        operations = [command[0] for command in commands]
        self.assertLess(operations.index("cryptsetup"), operations.index("mount"))
        self.assertLess(operations.index("mount"), operations.index("copy"))
        self.assertLess(operations.index("copy"), operations.index("umount"))
        self.assertEqual(commands[-1][:2], ["cryptsetup", "close"])

    def test_ambiguous_mount_or_failed_unmount_never_closes_mapping(self):
        for failure in (("mount", "-t"), ("umount", "/mount")):
            with self.subTest(failure=failure):
                commands, error = self.exercise(failure)
                self.assertIsNotNone(error)
                self.assertFalse(any(command[:2] == ["cryptsetup", "close"] for command in commands))

    def test_wrong_filesystem_never_mounts_and_closes_mapping(self):
        commands, error = self.exercise(observed=SOURCE)
        self.assertIn("filesystem UUID", error)
        self.assertFalse(any(command[0] == "mount" for command in commands))
        self.assertEqual(commands[-1][:2], ["cryptsetup", "close"])

    def test_open_failure_does_not_assume_mapping_was_closed(self):
        commands, error = self.exercise(("cryptsetup", "open"))
        self.assertIn("inspect any mapping", error)
        self.assertFalse(any(command[:2] == ["cryptsetup", "close"] for command in commands))

    def test_duplicate_luks_uuid_is_rejected(self):
        entry = {"path": "/dev/test", "type": "disk", "fstype": "crypto_LUKS", "uuid": LUKS}
        with patch.object(disk_module, "run", return_value=json.dumps({"blockdevices": [entry, entry]})):
            with self.assertRaisesRegex(disk_module.RotationDiskError, "duplicated"):
                disk_module.find_enrolled_disk(LUKS)


class FakeAPI:
    def __init__(self, events):
        self.events = events
        self.state = "Running"
        self.fail_pause = False

    def status(self):
        self.events.append("status")
        return self.state, True

    def pause_idle(self):
        self.events.append("pause")
        if self.fail_pause:
            raise api_module.RotationAPIError("uncertain pause")
        self.state = "Paused"

    def verify_paused_idle(self):
        self.events.append("verify paused")

    def resume(self):
        self.events.append("resume")
        self.state = "Running"


class FakeContainer:
    def __init__(self, events):
        self.events = events
        self.running = True

    def guards_inactive(self):
        self.events.append("guard check")

    def inspect(self, _, running):
        self.events.append("running" if running else "stopped")
        if self.running != running:
            raise source_module.RotationSourceError("unexpected container state")
        return CONTAINER


class RotationSourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root_patch = patch.object(api_module, "ROOT_UID", os.getuid())
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.root = Path(self.temporary.name)
        self.parent = self.root / "source"
        self.parent.mkdir()
        (self.parent / "poc").mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.events = []
        self.api = FakeAPI(self.events)
        config = {"source_parent": str(self.parent), "repository": "poc",
                  "source_subvolume_uuid": SOURCE, "container": "duplicati", "project": "test"}
        self.source = source_module.SourceSnapshot(config, self.api, self.state)
        self.source.verify_storage = lambda: self.events.append("storage check")
        self.source.container = FakeContainer(self.events)
        self.source._ready = lambda: self.events.append("ready")
        self.failure = None

    def run_command(self, command):
        operation = tuple(command[:3])
        self.events.append(operation)
        if operation == self.failure:
            raise source_module.ExternalCopyError("simulated failure")
        if operation == ("docker", "stop", "--time"):
            self.source.container.running = False
        elif operation == ("docker", "start", CONTAINER):
            self.source.container.running = True
        elif operation == ("btrfs", "subvolume", "snapshot"):
            Path(command[-1]).mkdir()
        elif operation == ("btrfs", "subvolume", "delete"):
            Path(command[-1]).rmdir()
        return ""

    def snapshot_info(self, _):
        return SNAPSHOT, SOURCE, True

    @contextmanager
    def mocked_commands(self):
        with patch.object(source_module, "run", side_effect=self.run_command), \
                patch.object(source_module, "_subvolume", side_effect=self.snapshot_info):
            yield

    def test_snapshot_is_taken_while_stopped_and_container_restarted_before_copy(self):
        with self.mocked_commands():
            with self.source.capture() as repository:
                self.events.append("copy")
                self.assertTrue(self.source.container.running)
                self.assertEqual(repository.name, "poc")
        self.assertLess(self.events.index(("docker", "stop", "--time")),
                        self.events.index(("btrfs", "subvolume", "snapshot")))
        self.assertLess(self.events.index(("docker", "start", CONTAINER)), self.events.index("copy"))
        self.assertLess(self.events.index("copy"), self.events.index(("btrfs", "subvolume", "delete")))
        self.assertIn("resume", self.events)
        self.assertFalse((self.state / "source-operation.json").exists())

    def test_managed_snapshot_requests_lifecycle_instead_of_direct_docker_commands(self):
        lifecycle = MagicMock()
        lifecycle.stop.side_effect = lambda _: setattr(self.source.container, "running", False)
        lifecycle.restart.side_effect = lambda _: setattr(self.source.container, "running", True)
        self.source.lifecycle = lifecycle
        with self.mocked_commands():
            with self.source.capture():
                self.assertTrue(self.source.container.running)
        lifecycle.stop.assert_called_once_with(CONTAINER)
        lifecycle.restart.assert_called_once_with(CONTAINER)
        self.assertNotIn("guard check", self.events)
        self.assertFalse(any(isinstance(event, tuple) and event[0] == "docker" for event in self.events))
        lifecycle.checkpoint.assert_any_call("copying")

    def test_managed_fault_before_restart_preserves_marker_and_stopped_container(self):
        lifecycle = MagicMock()
        lifecycle.stop.side_effect = lambda _: setattr(self.source.container, "running", False)
        def checkpoint(phase):
            if phase == "restarting":
                raise source_module.RotationSourceError("controller faulted")
        lifecycle.checkpoint.side_effect = checkpoint
        self.source.lifecycle = lifecycle
        with self.mocked_commands(), self.assertRaisesRegex(source_module.RotationSourceError, "controller faulted"):
            with self.source.capture():
                self.fail("unexpected copy")
        lifecycle.restart.assert_not_called()
        self.assertFalse(self.source.container.running)
        self.assertTrue((self.state / "source-operation.json").exists())

    def test_root_source_snapshots_and_copies_subvolume_root(self):
        self.source.config["repository"] = "*"
        self.source.root_source = True
        self.source.repository = self.parent
        with self.mocked_commands(), patch.object(source_module, "_reject_nested") as reject:
            with self.source.capture() as repository:
                self.assertEqual(repository.parent, self.parent)
                self.assertTrue(repository.name.startswith(".rotation-source-"))
        reject.assert_any_call(self.parent, root_subvolume=True)
        reject.assert_any_call(repository, root_subvolume=True, snapshot_stub=repository.name)

    def test_regex_selects_only_matching_top_level_directories(self):
        (self.parent / "hosteurope-vps").mkdir()
        (self.parent / "myhost-vps").mkdir()
        (self.parent / "host-vps-file").write_text("not a directory")
        (self.parent / "linked-vps").symlink_to(self.parent / "hosteurope-vps")
        (self.parent / ".rotation-source-test-vps").mkdir()
        selected = source_module.select_directories(self.parent, ".*vps", ".rotation-source-test-vps")
        self.assertEqual(selected, ["hosteurope-vps", "myhost-vps"])
        self.assertEqual(source_module.select_directories(self.parent, ".*host.*vps", None),
                         ["hosteurope-vps", "myhost-vps"])
        with self.assertRaisesRegex(source_module.RotationSourceError, "matched no"):
            source_module.select_directories(self.parent, "missing.*", None)

    def test_snapshot_failure_restarts_container_and_clears_marker(self):
        self.failure = ("btrfs", "subvolume", "snapshot")
        with self.mocked_commands(), self.assertRaisesRegex(source_module.ExternalCopyError, "simulated"):
            with self.source.capture():
                self.fail("unexpected yield")
        self.assertTrue(self.source.container.running)
        self.assertIn(("docker", "start", CONTAINER), self.events)
        self.assertFalse((self.state / "source-operation.json").exists())

    def test_uncertain_pause_or_stop_leaves_marker_and_does_not_restart(self):
        for action in ("pause", "stop"):
            with self.subTest(action=action):
                if action == "pause":
                    self.api.fail_pause = True
                else:
                    self.api.fail_pause = False
                    self.failure = ("docker", "stop", "--time")
                with self.mocked_commands(), self.assertRaises((api_module.RotationAPIError,
                                                                 source_module.ExternalCopyError)):
                    with self.source.capture():
                        self.fail("unexpected yield")
                self.assertTrue((self.state / "source-operation.json").exists())
                self.assertNotIn(("docker", "start", CONTAINER), self.events)
                (self.state / "source-operation.json").unlink()
                self.api.state = "Running"
                self.events.clear()

    def test_restart_failure_keeps_marker_and_snapshot(self):
        self.failure = ("docker", "start", CONTAINER)
        with self.mocked_commands(), self.assertRaisesRegex(source_module.RotationSourceError, "restart failed"):
            with self.source.capture():
                self.fail("unexpected yield")
        marker = json.loads((self.state / "source-operation.json").read_text())
        self.assertEqual(marker["phase"], "restart-intent")
        self.assertTrue(Path(marker["snapshot"]).is_dir())
        Path(marker["snapshot"]).rmdir()

    def test_copy_failure_removes_verified_snapshot_after_restart(self):
        with self.mocked_commands(), self.assertRaisesRegex(source_module.ExternalCopyError, "copy failed"):
            with self.source.capture():
                raise source_module.ExternalCopyError("copy failed")
        self.assertTrue(self.source.container.running)
        self.assertIn(("btrfs", "subvolume", "delete"), self.events)
        self.assertFalse((self.state / "source-operation.json").exists())

    def test_unexpected_snapshot_is_not_deleted_and_error_is_preserved(self):
        self.snapshot_info = lambda _: (SNAPSHOT, LUKS, True)
        with self.mocked_commands(), self.assertRaisesRegex(source_module.RotationSourceError,
                                                            "unexpected.*source cleanup failed"):
            with self.source.capture():
                self.fail("unexpected yield")
        marker = json.loads((self.state / "source-operation.json").read_text())
        self.assertTrue(Path(marker["snapshot"]).is_dir())
        self.assertNotIn(("btrfs", "subvolume", "delete"), self.events)
        Path(marker["snapshot"]).rmdir()

    def test_nested_subvolume_and_snapshot_stub_are_rejected(self):
        child = self.parent / "poc" / "nested"
        child.mkdir()
        original = Path.lstat
        for inode in (2, 256):
            def fake_lstat(path):
                result = original(path)
                if path == child:
                    return SimpleNamespace(st_mode=result.st_mode, st_dev=result.st_dev, st_ino=inode)
                return result
            with self.subTest(inode=inode), patch.object(Path, "lstat", autospec=True, side_effect=fake_lstat):
                with self.assertRaisesRegex(source_module.RotationSourceError, "Nested"):
                    source_module._reject_nested(self.parent / "poc")

    def test_root_snapshot_allows_only_its_own_valid_stub(self):
        snapshot = self.parent / "poc"
        stub = snapshot / ".rotation-source-123"
        nested = snapshot / "nested"
        stub.mkdir()
        nested.mkdir()
        original = Path.lstat

        def fake_lstat(path):
            result = original(path)
            inode = 256 if path in (snapshot, nested) else 2 if path == stub else result.st_ino
            return SimpleNamespace(st_mode=result.st_mode, st_dev=result.st_dev, st_ino=inode)

        with patch.object(Path, "lstat", autospec=True, side_effect=fake_lstat):
            with self.assertRaisesRegex(source_module.RotationSourceError, "Nested"):
                source_module._reject_nested(snapshot, root_subvolume=True, snapshot_stub=stub.name)
            nested.rmdir()
            source_module._reject_nested(snapshot, root_subvolume=True, snapshot_stub=stub.name)

    def test_existing_marker_blocks_before_pausing(self):
        (self.state / "source-operation.json").write_text("{}")
        with self.mocked_commands(), self.assertRaisesRegex(source_module.RotationSourceError, "marker exists"):
            with self.source.capture():
                self.fail("unexpected yield")
        self.assertNotIn("pause", self.events)


class ContainerValidationTests(unittest.TestCase):
    def test_rejects_overlapping_or_wrong_bind_and_restart_policy(self):
        config = {"container": "duplicati", "project": "test", "data_path": "/data/state"}
        container = source_module.DuplicatiContainer(config, "/data/repo")
        mounts = [
            {"Destination": "/data", "Source": "/data/state", "Type": "bind", "RW": True},
            {"Destination": "/backup-repositories", "Source": "/data/repo", "Type": "bind", "RW": True},
        ]
        values = {".Id": CONTAINER, ".State.Running": True, ".HostConfig.RestartPolicy.Name": "no",
                  ".Config.Labels": {"com.docker.compose.project": "test",
                                     "com.docker.compose.service": "duplicati"}, ".Mounts": mounts}
        with patch.object(container, "_inspect", side_effect=lambda _, key: values[key]), \
                patch.object(source_module, "run", return_value=CONTAINER):
            self.assertEqual(container.inspect("duplicati", True), CONTAINER)
            mounts[1]["Source"] = "/wrong"
            with self.assertRaisesRegex(source_module.RotationSourceError, "bind"):
                container.inspect("duplicati", True)
            mounts[1]["Source"] = "/data/repo"
            mounts.append({"Destination": "/backup-repositories/nested"})
            with self.assertRaisesRegex(source_module.RotationSourceError, "overlapping"):
                container.inspect("duplicati", True)
            mounts.pop()
            values[".HostConfig.RestartPolicy.Name"] = "always"
            with self.assertRaisesRegex(source_module.RotationSourceError, "restart policy"):
                container.inspect("duplicati", True)

    def test_active_or_enabled_guard_is_rejected(self):
        container = source_module.DuplicatiContainer({"container": "duplicati", "project": "test"},
                                                      "/data/repo")
        for state in ("LoadState=loaded\nActiveState=active\nUnitFileState=disabled\n",
                      "LoadState=loaded\nActiveState=inactive\nUnitFileState=enabled\n"):
            with self.subTest(state=state), patch.object(source_module, "run", return_value=state):
                with self.assertRaisesRegex(source_module.RotationSourceError, "guard"):
                    container.guards_inactive()


class RotationManualTests(unittest.TestCase):
    def example(self):
        config = json.loads((TOOLS.parent / "configs/rotation.json.example").read_text())
        config["source"]["repository"] = "poc"
        config["disks"] = [{"luks_uuid": LUKS, "filesystem_uuid": FILESYSTEM,
                            "subvolume_uuid": SOURCE, "journal_subvolume_uuid": SNAPSHOT,
                            "key_file": "/private/key"}]
        return config

    def test_configuration_rejects_duplicate_enrollment(self):
        example = self.example()
        example["disks"].append(example["disks"][0].copy())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(example))
            with patch.object(manual, "_private_file"):
                with self.assertRaisesRegex(manual.ManualRotationError, "Duplicate"):
                    manual.load_config(path)

    def test_repository_selectors_are_validated_without_reinterpreting_literal_names(self):
        example = self.example()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for value, accepted in (("*", True), ("regex:.*vps", True), ("host[1]", True),
                                    ("/", False), ("regex:", False), ("regex:[", False),
                                    ("nested/path", False)):
                with self.subTest(value=value), patch.object(manual, "_private_file"):
                    example["source"]["repository"] = value
                    path.write_text(json.dumps(example))
                    if accepted:
                        self.assertEqual(manual.load_config(path)["source"]["repository"], value)
                    else:
                        with self.assertRaises(manual.ManualRotationError):
                            manual.load_config(path)

    def test_root_configuration_requires_explicit_confirmation_before_mount(self):
        config = self.example()
        config["source"]["repository"] = "*"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config))
            with patch.object(manual, "_private_file"):
                self.assertEqual(manual.load_config(path)["source"]["repository"], "*")
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        with patch.object(manual, "operation_lock", return_value=nullcontext()), \
                patch.object(manual, "RotationJournal", return_value=state), \
                patch.object(manual, "mounted_disk") as mounted:
            with self.assertRaisesRegex(manual.ManualRotationError, "confirm-root-mirror"):
                manual.execute(config, "run", LUKS)
            mounted.assert_not_called()

    def test_confirmed_root_run_excludes_its_snapshot_from_copy(self):
        config = self.example()
        config["source"]["repository"] = "*"
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        snapshot = Path("/source/.rotation-source-" + "a" * 32)
        source = MagicMock()
        source.capture.return_value = nullcontext(snapshot)
        copier = MagicMock()
        disk = MagicMock()
        disk.inspect.return_value = SimpleNamespace(uuid=SOURCE, readonly=False)
        disk_journal = MagicMock()
        disk_journal.read.return_value = {"current": SOURCE, "status": "never-run"}
        with patch.object(manual, "operation_lock", return_value=nullcontext()), \
                patch.object(manual, "RotationJournal", return_value=state), \
                patch.object(manual, "mounted_disk", return_value=nullcontext(disk)), \
                patch.object(manual, "DiskJournal", return_value=disk_journal), \
                patch.object(manual, "finish_disk_journal"), \
                patch.object(manual, "DuplicatiAPI"), \
                patch.object(manual, "SourceSnapshot", return_value=source), \
                patch.object(manual, "ExternalCopy", return_value=copier), \
                patch.object(manual.os.path, "lexists", return_value=False), \
                patch("sys.stdout", new_callable=io.StringIO):
            manual.execute(config, "run", LUKS, confirm_root_mirror=True)
        copier.copy.assert_called_once_with(LUKS, FILESYSTEM, SOURCE, snapshot, exclude=snapshot.name)

    def test_regex_run_requires_confirmation_and_passes_selected_snapshot_directories(self):
        config = self.example()
        config["source"]["repository"] = "regex:.*vps"
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        disk = MagicMock()
        disk.inspect.return_value = SimpleNamespace(uuid=SOURCE, readonly=False)
        disk_journal = MagicMock()
        disk_journal.read.return_value = {"current": SOURCE, "status": "never-run"}
        copier = MagicMock()
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory)
            (snapshot / "hosteurope-vps").mkdir()
            (snapshot / "unrelated").mkdir()
            source = MagicMock()
            source.capture.return_value = nullcontext(snapshot)
            with patch.object(manual, "operation_lock", return_value=nullcontext()), \
                    patch.object(manual, "RotationJournal", return_value=state), \
                    patch.object(manual, "mounted_disk", return_value=nullcontext(disk)), \
                    patch.object(manual, "DiskJournal", return_value=disk_journal), \
                    patch.object(manual, "finish_disk_journal"), \
                    patch.object(manual, "DuplicatiAPI"), \
                    patch.object(manual, "SourceSnapshot", return_value=source), \
                    patch.object(manual, "ExternalCopy", return_value=copier), \
                    patch.object(manual.os.path, "lexists", return_value=False), \
                    patch("sys.stdout", new_callable=io.StringIO):
                with self.assertRaisesRegex(manual.ManualRotationError, "confirm-root-mirror"):
                    manual.execute(config, "run", LUKS)
                manual.execute(config, "run", LUKS, confirm_root_mirror=True)
                copier.copy.assert_called_once_with(LUKS, FILESYSTEM, SOURCE, snapshot,
                                                    selected=["hosteurope-vps"])
                config["source"]["repository"] = "regex:missing.*"
                disk_journal.start.reset_mock()
                with self.assertRaisesRegex(manual.RotationSourceError, "matched no"):
                    manual.execute(config, "run", LUKS, confirm_root_mirror=True)
                disk_journal.start.assert_not_called()

    def test_cli_requires_explicit_disposable_confirmation(self):
        result = subprocess.run(
            [sys.executable, str(TOOLS / "rotation_manual.py"), "run",
             "--config", "/not-read", "--disk", LUKS],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--disposable is required", result.stderr)

    def test_no_arguments_prints_same_help_as_help_option(self):
        script = str(TOOLS / "rotation_manual.py")
        help_result = subprocess.run([sys.executable, script, "--help"], text=True, capture_output=True)
        no_args = subprocess.run([sys.executable, script], text=True, capture_output=True)
        self.assertEqual(help_result.returncode, 0)
        self.assertEqual(no_args.returncode, 2)
        self.assertEqual(no_args.stderr, help_result.stdout)

    def test_list_does_not_require_config_or_root(self):
        with patch.object(sys, "argv", ["tool", "list"]), \
                patch.object(manual, "list_devices", return_value="devices\n") as listing, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            manual.main()
            listing.assert_called_once_with()
            self.assertEqual(output.getvalue(), "devices\n")

    def test_configuration_rejects_overlapping_paths(self):
        example = self.example()
        example["state_directory"] = example["source"]["source_parent"] + "/state"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(example))
            with patch.object(manual, "_private_file"):
                with self.assertRaisesRegex(manual.ManualRotationError, "must not overlap"):
                    manual.load_config(path)

    def test_manual_run_orders_mount_snapshot_copy_and_cleanup(self):
        config = self.example()
        events = []
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        disk = MagicMock()
        disk.inspect.return_value = SimpleNamespace(uuid=SOURCE, readonly=False)
        disk_journal = MagicMock()
        disk_journal.read.return_value = {"current": SOURCE, "status": "never-run"}

        @contextmanager
        def lock(_):
            events.append("lock")
            yield

        @contextmanager
        def mounted(*_):
            events.append("mount")
            yield disk
            events.append("unmount")

        @contextmanager
        def capture():
            events.append("snapshot")
            yield Path("/snapshot/poc")
            events.append("snapshot cleanup")

        copier = MagicMock()
        copier.copy.side_effect = lambda *_, **_kwargs: events.append("copy")
        source = MagicMock()
        source.capture.side_effect = capture
        with patch.object(manual, "operation_lock", lock), \
                patch.object(manual, "RotationJournal", return_value=state), \
                patch.object(manual, "mounted_disk", mounted), \
                patch.object(manual, "DiskJournal", return_value=disk_journal), \
                patch.object(manual, "finish_disk_journal"), \
                patch.object(manual, "DuplicatiAPI"), \
                patch.object(manual, "SourceSnapshot", return_value=source), \
                patch.object(manual, "ExternalCopy", return_value=copier), \
                patch.object(manual.os.path, "lexists", return_value=False), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            manual.execute(config, "run", LUKS)
        self.assertEqual(events, ["lock", "mount", "snapshot", "copy", "snapshot cleanup", "unmount"])
        self.assertIn("unmounted and locked", output.getvalue())

    def test_copy_failure_records_failure_only_after_resolved_cleanup(self):
        config = self.example()
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        disk = MagicMock()
        disk.inspect.return_value = SimpleNamespace(uuid=SOURCE, readonly=False)
        disk_journal = MagicMock()
        disk_journal.read.return_value = {"current": SOURCE, "status": "never-run"}
        source = MagicMock()
        source.capture.return_value = nullcontext(Path("/snapshot/poc"))
        for committed in (False, True):
            with self.subTest(committed=committed):
                def factory(tracked, _disk):
                    copier = MagicMock()
                    def fail(*_args, **_kwargs):
                        tracked.committed = committed
                        raise manual.ExternalCopyError("copy failed")
                    copier.copy.side_effect = fail
                    return copier

                with patch.object(manual, "operation_lock", return_value=nullcontext()), \
                        patch.object(manual, "RotationJournal", return_value=state), \
                        patch.object(manual, "mounted_disk", return_value=nullcontext(disk)), \
                        patch.object(manual, "DiskJournal", return_value=disk_journal), \
                        patch.object(manual, "finish_disk_journal") as finish, \
                        patch.object(manual, "DuplicatiAPI"), \
                        patch.object(manual, "SourceSnapshot", return_value=source), \
                        patch.object(manual, "ExternalCopy", side_effect=factory), \
                        patch.object(manual.os.path, "lexists", return_value=False):
                    with self.assertRaisesRegex(manual.ExternalCopyError, "copy failed"):
                        manual.execute(config, "run", LUKS)
                    self.assertEqual(finish.call_args.args[-1], "succeeded" if committed else "failed")

    def test_old_disk_cannot_start_new_rotation_without_journal(self):
        config = self.example()
        del config["disks"][0]["journal_subvolume_uuid"]
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        with patch.object(manual, "operation_lock", return_value=nullcontext()), \
                patch.object(manual, "RotationJournal", return_value=state), \
                patch.object(manual, "mounted_disk") as mounted:
            with self.assertRaisesRegex(manual.ManualRotationError, "no enrolled journal"):
                manual.execute(config, "run", LUKS)
            mounted.assert_not_called()

    def test_external_recovery_rejects_wrong_disk_before_mounting(self):
        config = self.example()
        state = MagicMock()
        state.status.return_value = {"transaction": {"disk": SOURCE}, "holds": []}

        @contextmanager
        def lock(_):
            yield

        with patch.object(manual, "operation_lock", lock), \
                patch.object(manual, "RotationJournal", return_value=state), \
                patch.object(manual, "mounted_disk") as mounted:
            with self.assertRaisesRegex(manual.ManualRotationError, "no external transaction"):
                manual.execute(config, "recover-external", LUKS)
            mounted.assert_not_called()

    def test_external_recovery_finalizes_disk_record_for_each_outcome(self):
        config = self.example()
        disk = MagicMock()
        disk_journal = MagicMock()
        disk_journal.read.return_value = {"status": "in-progress"}
        for phase, outcome in (("committed", "succeeded"), ("rollback-intent", "failed")):
            with self.subTest(phase=phase):
                state = MagicMock()
                state.status.return_value = {"transaction": {"disk": LUKS, "phase": phase}, "holds": []}
                copier = MagicMock()
                with patch.object(manual, "operation_lock", return_value=nullcontext()), \
                        patch.object(manual, "RotationJournal", return_value=state), \
                        patch.object(manual, "mounted_disk", return_value=nullcontext(disk)), \
                        patch.object(manual, "DiskJournal", return_value=disk_journal), \
                        patch.object(manual, "ExternalCopy", return_value=copier), \
                        patch.object(manual, "finish_disk_journal") as finish, \
                        patch("sys.stdout", new_callable=io.StringIO):
                    manual.execute(config, "recover-external", LUKS)
                    copier.recover.assert_called_once_with(LUKS)
                    self.assertEqual(finish.call_args.args[-1], outcome)

    def test_operation_lock_rejects_a_second_runner(self):
        metadata = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0)
        lock_metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_nlink=1)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(Path, "stat", return_value=metadata), \
                    patch.object(manual.os, "fstat", return_value=lock_metadata):
                with manual.operation_lock(directory):
                    with self.assertRaisesRegex(manual.ManualRotationError, "Another rotation operation"):
                        with manual.operation_lock(directory):
                            self.fail("unexpected lock acquisition")

    def test_operation_lock_does_not_relabel_errors_from_its_body(self):
        metadata = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0)
        lock_metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_nlink=1)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "stat", return_value=metadata), \
                patch.object(manual.os, "fstat", return_value=lock_metadata):
            with self.assertRaisesRegex(FileNotFoundError, "source missing"):
                with manual.operation_lock(directory):
                    raise FileNotFoundError("source missing")

    def test_unmount_failure_never_reports_success(self):
        config = self.example()
        state = MagicMock()
        state.status.return_value = {"transaction": None, "holds": []}
        disk = MagicMock()
        disk.inspect.return_value = SimpleNamespace(uuid=SOURCE, readonly=False)
        disk_journal = MagicMock()
        disk_journal.read.return_value = {"current": SOURCE, "status": "never-run"}

        @contextmanager
        def lock(_):
            yield

        @contextmanager
        def mounted(*_):
            yield disk
            raise disk_module.RotationDiskError("unmount failed")

        @contextmanager
        def capture():
            yield Path("/snapshot/poc")

        source = MagicMock()
        source.capture.side_effect = capture
        with patch.object(manual, "operation_lock", lock), \
                patch.object(manual, "RotationJournal", return_value=state), \
                patch.object(manual, "mounted_disk", mounted), \
                patch.object(manual, "DiskJournal", return_value=disk_journal), \
                patch.object(manual, "finish_disk_journal"), \
                patch.object(manual, "DuplicatiAPI"), \
                patch.object(manual, "SourceSnapshot", return_value=source), \
                patch.object(manual, "ExternalCopy"), \
                patch.object(manual.os.path, "lexists", return_value=False), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaisesRegex(disk_module.RotationDiskError, "unmount failed"):
                manual.execute(config, "run", LUKS)
        self.assertNotIn("unmounted and locked", output.getvalue())


if __name__ == "__main__":
    unittest.main()
