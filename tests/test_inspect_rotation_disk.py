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
    def test_key_and_rescue_mounts_are_read_only(self):
        for key in (Path("/etc/private/key"), None):
            with self.subTest(key=key):
                with patch.object(inspection, "_unmounted_empty"), \
                        patch.object(inspection, "find_enrolled_disk",
                                     return_value=("/dev/sdz", {"uuid": LUKS})), \
                        patch.object(inspection, "_private_file"), \
                        patch.object(inspection.os.path, "lexists", return_value=False), \
                        patch.object(inspection.sys.stdin, "isatty", return_value=True), \
                        patch.object(inspection, "verify_mapping", return_value=42), \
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
                patch.object(inspection, "verify_mapping", return_value=42), \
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
        with patch.object(inspection, "verify_mapping", return_value=42) as mapper, \
                patch.object(inspection, "verify_mount") as mount, \
                patch.object(inspection, "_unmounted_empty"), patch.object(inspection, "run") as run:
            inspection.unmount_disk(LUKS, TARGET, FS)
            self.assertEqual(mapper.call_count, 2)
            mount.assert_called_once_with(TARGET, 42, FS)
            self.assertEqual(run.call_args_list[0].args[0], ["umount", str(TARGET)])
            self.assertEqual(run.call_args_list[1].args[0], ["cryptsetup", "close", "duplicati-inspect-" + LUKS])
        with patch.object(inspection, "verify_mapping", return_value=42), \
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

        for outputs, valid in (([LUKS, "1", FS], True), ([FS], False),
                               ([LUKS, "0"], False), ([LUKS, "1", LUKS], False)):
            with self.subTest(outputs=outputs), \
                    patch.object(Path, "stat", autospec=True, side_effect=fake_stat), \
                    patch.object(Path, "iterdir", return_value=iter([Path("/sys/slaves/sdz")])), \
                    patch.object(inspection, "run", side_effect=outputs):
                if valid:
                    self.assertEqual(inspection.verify_mapping(mapper, LUKS, FS), mapped.st_rdev)
                else:
                    with self.assertRaises(inspection.InspectionError):
                        inspection.verify_mapping(mapper, LUKS, FS)


class CliTests(unittest.TestCase):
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
