import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import patch


TOOLS = Path(__file__).resolve().parents[1] / "tools"
SPEC = importlib.util.spec_from_file_location("inspect_rotation_disk", TOOLS / "inspect_rotation_disk.py")
inspection = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(TOOLS), *sys.path]):
    SPEC.loader.exec_module(inspection)

LUKS = "00000000-0000-0000-0000-000000000001"
FS = "00000000-0000-0000-0000-000000000002"
TARGET = Path("/inspection")


class EnrollmentTests(unittest.TestCase):
    def test_selects_enrolled_key_and_filesystem(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config"
            record = {"luks_uuid": LUKS, "filesystem_uuid": FS, "key_file": "/etc/private/key"}
            path.write_text(json.dumps({"disks": [record]}))
            with patch.object(inspection, "_private_file"):
                self.assertEqual(inspection.enrollment(path, LUKS), (FS, Path("/etc/private/key")))
                path.write_text(json.dumps({"disks": [record, record]}))
                with self.assertRaisesRegex(inspection.InspectionError, "exactly once"):
                    inspection.enrollment(path, LUKS)


class MountTests(unittest.TestCase):
    def test_unknown_filesystem_confirmation_and_decline_cleanup(self):
        for answer in ("y", "n"):
            with self.subTest(answer=answer), \
                    patch.object(inspection, "_unmounted_empty"), \
                    patch.object(inspection, "find_enrolled_disk", return_value=("/dev/sdz", {})), \
                    patch.object(inspection.os.path, "lexists", return_value=False), \
                    patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                    patch.object(inspection.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                    patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                    patch.object(inspection, "verify_mount") as verify_mount, \
                    patch.object(inspection, "run") as run, \
                    patch("builtins.input", return_value=answer):
                if answer == "y":
                    inspection.mount_disk(LUKS, TARGET, None, None)
                    verify_mount.assert_called_once_with(TARGET, 42, FS)
                    self.assertEqual(run.call_args.args[0][0], "mount")
                else:
                    with self.assertRaisesRegex(inspection.InspectionError, "declined"):
                        inspection.mount_disk(LUKS, TARGET, None, None)
                    verify_mount.assert_not_called()
                    self.assertEqual(run.call_args.args[0][:2], ["cryptsetup", "close"])

    def test_unmount_without_known_uuid_decline_leaves_mount_untouched(self):
        with patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                patch.object(inspection, "verify_mount"), \
                patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="n"), patch.object(inspection, "run") as run:
            with self.assertRaisesRegex(inspection.InspectionError, "declined"):
                inspection.unmount_disk(LUKS, TARGET, None)
            run.assert_not_called()

    def test_unmount_without_known_uuid_confirms_before_unmounting(self):
        events = []
        with patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                patch.object(inspection, "verify_mount"), patch.object(inspection, "_unmounted_empty"), \
                patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=lambda _: events.append("confirm") or "Y"), \
                patch.object(inspection, "run", side_effect=lambda command: events.append(command[0])):
            inspection.unmount_disk(LUKS, TARGET, None)
        self.assertEqual(events, ["confirm", "umount", "cryptsetup"])

    def test_declined_mount_does_not_close_if_target_is_ambiguous(self):
        with patch.object(inspection, "_unmounted_empty",
                          side_effect=[None, inspection.RotationDiskError("target changed")]), \
                patch.object(inspection, "find_enrolled_disk", return_value=("/dev/sdz", {})), \
                patch.object(inspection.os.path, "lexists", return_value=False), \
                patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch.object(inspection.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                patch("builtins.input", return_value="n"), patch.object(inspection, "run") as run:
            with self.assertRaisesRegex(inspection.InspectionError, "target changed"):
                inspection.mount_disk(LUKS, TARGET, None, None)
            run.assert_not_called()

    def test_changed_mapping_during_confirmation_is_not_mounted(self):
        with patch.object(inspection, "_unmounted_empty"), \
                patch.object(inspection, "find_enrolled_disk", return_value=("/dev/sdz", {})), \
                patch.object(inspection.os.path, "lexists", return_value=False), \
                patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch.object(inspection.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                patch.object(inspection, "verify_mapping", side_effect=[(42, FS), (43, FS)]), \
                patch("builtins.input", return_value="y"), patch.object(inspection, "run") as run:
            with self.assertRaisesRegex(inspection.InspectionError, "changed during confirmation"):
                inspection.mount_disk(LUKS, TARGET, None, None)
            run.assert_not_called()

    def test_confirmation_rejects_noninteractive_input_and_eof(self):
        with patch.object(inspection.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(inspection.InspectionError, "interactive terminal"):
                inspection.confirm_filesystem(FS)
        with patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=EOFError):
            with self.assertRaisesRegex(inspection.InspectionError, "declined"):
                inspection.confirm_filesystem(FS)

    def test_key_and_rescue_mounts_are_read_only(self):
        for key in (Path("/etc/private/key"), None):
            with self.subTest(key=key):
                with patch.object(inspection, "_unmounted_empty"), \
                        patch.object(inspection, "find_enrolled_disk",
                                     return_value=("/dev/sdz", {"uuid": LUKS})), \
                        patch.object(inspection, "_private_file"), \
                        patch.object(inspection.os.path, "lexists", return_value=False), \
                        patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                        patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                        patch.object(inspection, "verify_mount") as verify, \
                        patch.object(inspection, "run") as run, \
                        patch.object(inspection.subprocess, "run",
                                     return_value=SimpleNamespace(returncode=0)) as interactive:
                    inspection.mount_disk(LUKS, TARGET, FS, key)
                mount = run.call_args.args[0]
                self.assertIn("ro,rescue=nologreplay,subvolid=5,nosuid,nodev", mount)
                verify.assert_called_once_with(TARGET, 42, FS)
                if key is None:
                    args = interactive.call_args.args[0]
                    self.assertIn("--readonly", args)
                    self.assertNotIn("--key-file", args)
                else:
                    args = run.call_args_list[0].args[0]
                    self.assertIn("--readonly", args)
                    self.assertEqual(args[args.index("--key-file") + 1], str(key))

    def test_failed_mount_leaves_mapping_for_investigation(self):
        with patch.object(inspection, "_unmounted_empty"), \
                patch.object(inspection, "find_enrolled_disk", return_value=("/dev/sdz", {})), \
                patch.object(inspection, "_private_file"), \
                patch.object(inspection.os.path, "lexists", return_value=False), \
                patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                patch.object(inspection, "run", side_effect=["", inspection.ExternalCopyError("mount failed")]) as run:
            with self.assertRaisesRegex(inspection.InspectionError, "inspect the mapping"):
                inspection.mount_disk(LUKS, TARGET, FS, Path("/key"))
            self.assertFalse(any("close" in call.args[0] for call in run.call_args_list))

    def test_changed_disk_or_existing_mapping_is_rejected(self):
        with patch.object(inspection, "_unmounted_empty"), \
                patch.object(inspection.os.path, "lexists", return_value=True), \
                patch.object(inspection, "run") as run:
            with self.assertRaisesRegex(inspection.InspectionError, "already exists"):
                inspection.mount_disk(LUKS, TARGET, FS, Path("/key"))
            run.assert_not_called()
        with patch.object(inspection, "_unmounted_empty"), \
                patch.object(inspection.os.path, "lexists", return_value=False), \
                patch.object(inspection, "_private_file"), \
                patch.object(inspection, "find_enrolled_disk", side_effect=[("/dev/a", {}), ("/dev/b", {})]):
            with self.assertRaisesRegex(inspection.InspectionError, "changed"):
                inspection.mount_disk(LUKS, TARGET, FS, Path("/key"))

    def test_verify_mount_rejects_wrong_device_or_nested_mount(self):
        item = {"target": str(TARGET), "fstype": "btrfs", "uuid": FS, "fsroot": "/",
                "options": "ro,nosuid", "source": "/dev/mapper/example"}
        block = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=42)
        with patch.object(Path, "resolve", return_value=TARGET), \
                patch.object(inspection.os, "stat", return_value=block):
            for changes, valid in (({}, True), ({"options": "rw"}, False),
                                   ({"uuid": LUKS}, False), ({"children": [{}]}, False)):
                data = json.dumps({"filesystems": [{**item, **changes}]})
                with self.subTest(changes=changes), patch.object(inspection, "run", return_value=data):
                    if valid:
                        inspection.verify_mount(TARGET, 42, FS)
                        with self.assertRaises(inspection.InspectionError):
                            inspection.verify_mount(TARGET, 43, FS)
                    else:
                        with self.assertRaises(inspection.InspectionError):
                            inspection.verify_mount(TARGET, 42, FS)

    def test_unmount_verifies_then_closes_only_on_success(self):
        with patch.object(inspection, "verify_mapping", return_value=(42, FS)) as mapper, \
                patch.object(inspection, "verify_mount") as mount, \
                patch.object(inspection, "_unmounted_empty"), patch.object(inspection, "run") as run:
            inspection.unmount_disk(LUKS, TARGET, FS)
            self.assertEqual(mapper.call_count, 2)
            mount.assert_called_once_with(TARGET, 42, FS)
            self.assertEqual(run.call_args_list[0].args[0], ["umount", str(TARGET)])
            self.assertEqual(run.call_args_list[1].args[0], ["cryptsetup", "close", "duplicati-inspect-" + LUKS])
        with patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                patch.object(inspection, "verify_mount"), \
                patch.object(inspection, "run", side_effect=inspection.ExternalCopyError("busy")) as run:
            with self.assertRaisesRegex(inspection.InspectionError, "inspect mount"):
                inspection.unmount_disk(LUKS, TARGET, FS)
            self.assertEqual(run.call_count, 1)

    def test_mapping_rejects_wrong_backing_uuid_readwrite_and_filesystem(self):
        mapper = Path("/dev/mapper/inspection")
        mapped = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(253, 10))
        backing = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 1))

        def fake_stat(path):
            return mapped if path == mapper else backing

        for outputs, valid in (([LUKS, "1", FS, "btrfs"], True), ([FS], False),
                               ([LUKS, "0"], False), ([LUKS, "1", LUKS], False),
                               ([LUKS, "1", FS, "ext4"], False)):
            with self.subTest(outputs=outputs), \
                    patch.object(Path, "stat", autospec=True, side_effect=fake_stat), \
                    patch.object(Path, "iterdir", return_value=iter([Path("/sys/slaves/sdz")])), \
                    patch.object(inspection, "run", side_effect=outputs):
                if valid:
                    self.assertEqual(inspection.verify_mapping(mapper, LUKS, FS), (mapped.st_rdev, FS))
                else:
                    with self.assertRaises(inspection.InspectionError):
                        inspection.verify_mapping(mapper, LUKS, FS)


class CliTests(unittest.TestCase):
    def test_missing_config_rescue_uses_interactive_uuid_but_other_errors_do_not(self):
        argv = ["tool", "mount", LUKS, str(TARGET), "--rescue-passphrase"]
        with patch.object(inspection.os, "geteuid", return_value=0), \
                patch.object(sys, "argv", argv), \
                patch.object(inspection.os, "lstat", side_effect=FileNotFoundError), \
                patch.object(inspection, "mount_disk") as mount:
            self.assertEqual(inspection.main(), 0)
            mount.assert_called_once_with(LUKS, TARGET, None, None)
        with patch.object(inspection.os, "geteuid", return_value=0), \
                patch.object(sys, "argv", argv), \
                patch.object(inspection.os, "lstat", side_effect=PermissionError("denied")), \
                patch.object(inspection, "mount_disk") as mount:
            self.assertEqual(inspection.main(), 1)
            mount.assert_not_called()
        with patch.object(inspection.os, "geteuid", return_value=0), \
                patch.object(sys, "argv", argv), \
                patch.object(inspection.os, "lstat", return_value=object()), \
                patch.object(inspection, "enrollment", side_effect=inspection.InspectionError("invalid config")), \
                patch.object(inspection, "mount_disk") as mount:
            self.assertEqual(inspection.main(), 1)
            mount.assert_not_called()

    def test_help_and_recovery_requires_explicit_passphrase(self):
        result = subprocess.run([sys.executable, str(TOOLS / "inspect_rotation_disk.py"), "--help"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn("unmount", result.stdout)
        with patch.object(inspection.os, "geteuid", return_value=0), \
                patch.object(sys, "argv", ["tool", "mount", LUKS, str(TARGET), "--filesystem-uuid", FS]), \
                patch.object(inspection, "mount_disk") as mount:
            self.assertEqual(inspection.main(), 1)
            mount.assert_not_called()

    def test_rescue_without_configuration_and_unmount_use_supplied_filesystem(self):
        for action in ("mount", "unmount"):
            argv = ["tool", action, LUKS, str(TARGET), "--filesystem-uuid", FS]
            if action == "mount":
                argv.append("--rescue-passphrase")
            with self.subTest(action=action), patch.object(inspection.os, "geteuid", return_value=0), \
                    patch.object(sys, "argv", argv), \
                    patch.object(inspection, "enrollment") as enroll, \
                    patch.object(inspection, "mount_disk") as mount, \
                    patch.object(inspection, "unmount_disk") as unmount:
                self.assertEqual(inspection.main(), 0)
                enroll.assert_not_called()
                if action == "mount":
                    mount.assert_called_once_with(LUKS, TARGET, FS, None)
                else:
                    unmount.assert_called_once_with(LUKS, TARGET, FS)

    def test_list_uses_lsblk_without_requiring_root(self):
        with patch.object(sys, "argv", ["tool", "list"]), \
                patch.object(inspection, "list_devices", return_value="devices\n") as run:
            self.assertEqual(inspection.main(), 0)
            run.assert_called_once_with()


class RestoreTests(unittest.TestCase):
    def test_disk_journal_blocks_unfinished_or_unrecognized_copies(self):
        enrollment = {"luks_uuid": LUKS, "filesystem_uuid": FS, "journal_subvolume_uuid": LUKS}
        host = {"transaction": None, "disks": {LUKS: {"filesystem": FS, "current": FS}}}
        record = {"disk": LUKS, "filesystem": FS, "journal_subvolume": LUKS, "current": FS,
                  "status": "succeeded", "last_success_at": "2026-01-01T00:00:00+00:00",
                  "host_journal": host}
        with patch.object(inspection, "_subvolume", return_value=(LUKS, "-", False)), \
                patch.object(inspection, "read_record", return_value=record):
            inspection.verify_disk_journal(TARGET, enrollment, FS)
            for status in ("in-progress", "never-run"):
                with self.subTest(status=status):
                    record["status"] = status
                    with self.assertRaisesRegex(inspection.InspectionError, "completed copy"):
                        inspection.verify_disk_journal(TARGET, enrollment, FS)
            record["status"] = "failed"
            record["last_success_at"] = None
            with self.assertRaisesRegex(inspection.InspectionError, "completed copy"):
                inspection.verify_disk_journal(TARGET, enrollment, FS)
            record["last_success_at"] = "2026-01-01T00:00:00+00:00"
            host["disks"] = {}
            with self.assertRaisesRegex(inspection.InspectionError, "snapshot"):
                inspection.verify_disk_journal(TARGET, enrollment, FS)

    def test_existing_top_level_directories_are_skipped_not_merged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "existing").mkdir()
            (source / "existing" / "new-job").mkdir()
            (source / "new").mkdir()
            (destination / "existing").mkdir()
            with patch.object(inspection, "_reject_nested"):
                copied, skipped = inspection.plan_restore(source, destination)
            self.assertEqual(copied, ["new"])
            self.assertEqual(skipped, ["existing"])
            self.assertFalse((destination / "existing" / "new-job").exists())

    def test_root_files_are_skipped_together_if_destination_has_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "block-a").write_text("a")
            (source / "block-b").write_text("b")
            (destination / "another-block").write_text("existing")
            with patch.object(inspection, "_reject_nested"):
                copied, skipped = inspection.plan_restore(source, destination)
            self.assertEqual(copied, [])
            self.assertEqual(skipped, ["block-a", "block-b"])

    def test_source_links_and_unresolved_staging_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "item").symlink_to("/etc")
            with patch.object(inspection, "_reject_nested"):
                with self.assertRaisesRegex(inspection.InspectionError, "symlink or special"):
                    inspection.plan_restore(source, destination)
                (source / "item").unlink()
                (source / "job").mkdir()
                (destination / ".duplicati-restore-pending").mkdir()
                with self.assertRaisesRegex(inspection.InspectionError, "Unresolved restore staging"):
                    inspection.plan_restore(source, destination)

    def test_confirmation_requires_explicit_approval(self):
        with patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="no"):
            with self.assertRaisesRegex(inspection.InspectionError, "declined"):
                inspection.confirm_restore(Path("/source"), Path("/backup"), Path("/backup"), ["new"], [])

    def test_real_copy_preserves_existing_and_publishes_new_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "new").mkdir()
            (source / "new" / "file").write_text("backup data")
            (destination / "existing").mkdir()
            (destination / "existing" / "file").write_text("unchanged")
            actual_run = inspection.run

            def run(command):
                if command[0] == "btrfs":
                    return ""
                return actual_run(command)

            with patch.object(inspection, "run", side_effect=run):
                inspection.copy_entries(source, destination, ["new"], lambda: None)
            self.assertEqual((destination / "new" / "file").read_text(), "backup data")
            self.assertEqual((destination / "existing" / "file").read_text(), "unchanged")
            self.assertFalse(any(path.name.startswith(inspection.STAGING_PREFIX) for path in destination.iterdir()))

    def test_multiple_restore_entries_report_one_overall_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "first").write_bytes(b"a" * 1000)
            (source / "second").write_bytes(b"b" * 2000)
            actual_run = inspection.run

            def run(command):
                return "" if command[0] == "btrfs" else actual_run(command)

            output = io.StringIO()
            with patch.object(sys, "stderr", output), patch.object(inspection, "run", side_effect=run):
                inspection.copy_entries(source, destination, ["first", "second"], lambda: None)
            self.assertEqual((destination / "first").stat().st_size, 1000)
            self.assertEqual((destination / "second").stat().st_size, 2000)
            self.assertEqual(output.getvalue().count("100%"), 1)
            self.assertIn("MB/s", output.getvalue())

    def test_copy_race_never_replaces_existing_and_leaves_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "job").mkdir()
            (source / "job" / "file").write_text("source")
            actual_copy = inspection.RsyncProgress.copy

            def copy(progress, command):
                result = actual_copy(progress, command)
                (destination / "job").mkdir()
                (destination / "job" / "file").write_text("concurrent")
                return result

            with patch.object(inspection.RsyncProgress, "copy", copy):
                with self.assertRaisesRegex(inspection.InspectionError, "retained staging"):
                    inspection.copy_entries(source, destination, ["job"], lambda: None)
            self.assertEqual((destination / "job" / "file").read_text(), "concurrent")
            with patch.object(inspection, "_reject_nested"):
                with self.assertRaisesRegex(inspection.InspectionError, "Unresolved restore staging"):
                    inspection.plan_restore(source, destination)

    def test_partial_copy_keeps_staging_and_reports_published_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "source", root / "destination"
            source.mkdir()
            destination.mkdir()
            for name in ("first", "second"):
                (source / name).write_text(name)
            verify = unittest.mock.Mock(side_effect=[None, None, None, inspection.JournalError("changed")])
            with self.assertRaisesRegex(inspection.InspectionError, "some entries may already be published"):
                inspection.copy_entries(source, destination, ["first", "second"], verify)
            self.assertEqual((destination / "first").read_text(), "first")
            self.assertFalse((destination / "second").exists())
            self.assertTrue(any(path.name.startswith(inspection.STAGING_PREFIX) for path in destination.iterdir()))

    def test_unfinished_transaction_refuses_before_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "rotation.json").write_text("{}")
            config = {"disks": [{"luks_uuid": LUKS, "filesystem_uuid": FS}], "state_directory": str(state)}
            journal = {"transaction": {"disk": LUKS}, "disks": {}}
            with patch.object(inspection, "load_config", return_value=config), \
                    patch.object(inspection, "operation_lock", return_value=nullcontext()), \
                    patch.object(inspection, "RotationJournal") as rotation, \
                    patch.object(inspection, "copy_entries") as copy:
                rotation.return_value.status.return_value = journal
                with self.assertRaisesRegex(inspection.InspectionError, "Unresolved rotation"):
                    inspection.restore_disk(LUKS, TARGET, Path("/config"), None, True)
                copy.assert_not_called()

    def test_unrecognized_or_missing_journal_requires_explicit_override(self):
        for state_kind in ("missing", "unrecognized", "different_current"):
            with self.subTest(state_kind=state_kind), tempfile.TemporaryDirectory() as directory:
                state = Path(directory)
                if state_kind != "missing":
                    (state / "rotation.json").write_text("{}")
                config = {"disks": [{"luks_uuid": LUKS, "filesystem_uuid": FS}], "state_directory": str(state)}
                mounts = {"/backup-repositories": ("/backup", FS, "/backup"), "/data": ("/data", FS, "/data")}
                with patch.object(inspection, "load_config", return_value=config), \
                        patch.object(inspection, "operation_lock", return_value=nullcontext()), \
                        patch.object(inspection, "RotationJournal") as rotation, \
                        patch.object(inspection.guard, "load_manager_configuration"), \
                        patch.object(inspection.guard, "check_configuration", return_value=mounts), \
                        patch.object(inspection.guard, "check_mounts"), \
                        patch.object(inspection.guard, "running_containers", return_value=[]), \
                        patch.object(inspection.guard, "check_containers"), \
                        patch.object(inspection, "trusted_directory"), \
                        patch.object(inspection, "reject_nested_mounts"), \
                        patch.object(inspection, "verify_mapping", return_value=(42, FS)), \
                        patch.object(inspection, "verify_mount"), \
                        patch.object(inspection, "_subvolume", return_value=(FS, "-", False)), \
                        patch.object(inspection, "confirm_unverified_state") as confirm_unverified, \
                        patch.object(inspection, "plan_restore", return_value=(["job"], [])), \
                        patch.object(inspection, "confirm_restore"), \
                        patch.object(inspection, "copy_entries") as copy:
                    disks = ({LUKS: {"filesystem": FS, "current": LUKS}}
                             if state_kind == "different_current" else {})
                    rotation.return_value.status.return_value = {"transaction": None, "disks": disks}
                    with self.assertRaisesRegex(inspection.InspectionError, "inside the configured repository bind"):
                        inspection.restore_disk(LUKS, TARGET, Path("/config"), Path("/backup-other"), True)
                    with self.assertRaisesRegex(inspection.InspectionError, "does not authorize"):
                        inspection.restore_disk(LUKS, TARGET, Path("/config"), None)
                    copy.assert_not_called()
                    inspection.restore_disk(LUKS, TARGET, Path("/config"), None, True)
                    confirm_unverified.assert_called_once()
                    copy.assert_called_once()

    def test_unverified_state_requires_exact_confirmation(self):
        with patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="yes"):
            with self.assertRaisesRegex(inspection.InspectionError, "not accepted"):
                inspection.confirm_unverified_state(LUKS, FS, FS, "missing")
        with patch.object(inspection.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(inspection.InspectionError, "interactive terminal"):
                inspection.confirm_unverified_state(LUKS, FS, FS, "missing")

    def test_source_marker_blocks_override_before_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "source-operation.json").write_text("{}")
            config = {"disks": [{"luks_uuid": LUKS, "filesystem_uuid": FS}], "state_directory": str(state)}
            with patch.object(inspection, "load_config", return_value=config), \
                    patch.object(inspection, "operation_lock", return_value=nullcontext()), \
                    patch.object(inspection, "copy_entries") as copy:
                with self.assertRaisesRegex(inspection.InspectionError, "Unresolved rotation"):
                    inspection.restore_disk(LUKS, TARGET, Path("/config"), None, True)
                copy.assert_not_called()

    def test_corrupt_journal_blocks_override(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "rotation.json").write_text("invalid")
            config = {"disks": [{"luks_uuid": LUKS, "filesystem_uuid": FS}], "state_directory": str(state)}
            with patch.object(inspection, "load_config", return_value=config), \
                    patch.object(inspection, "operation_lock", return_value=nullcontext()), \
                    patch.object(inspection, "RotationJournal") as rotation, \
                    patch.object(inspection, "copy_entries") as copy:
                rotation.return_value.status.side_effect = inspection.JournalError("invalid journal")
                with self.assertRaisesRegex(inspection.JournalError, "invalid journal"):
                    inspection.restore_disk(LUKS, TARGET, Path("/config"), None, True)
                copy.assert_not_called()

    def test_cli_routes_restore_without_mounting(self):
        argv = ["tool", "restore", LUKS, str(TARGET), "--destination", "/backup/new"]
        with patch.object(inspection.os, "geteuid", return_value=0), \
                patch.object(sys, "argv", argv), \
                patch.object(inspection, "restore_disk") as restore, \
                patch.object(inspection, "mount_disk") as mount:
            self.assertEqual(inspection.main(), 0)
            restore.assert_called_once_with(LUKS, TARGET, inspection.DEFAULT_CONFIG, Path("/backup/new"), False)
            mount.assert_not_called()


if __name__ == "__main__":
    unittest.main()
