import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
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
                patch.object(inspection, "run", return_value="devices\n") as run:
            self.assertEqual(inspection.main(), 0)
            run.assert_called_once_with(["lsblk", "-o", "NAME,SERIAL,FSTYPE,UUID,MOUNTPOINTS"])


if __name__ == "__main__":
    unittest.main()
