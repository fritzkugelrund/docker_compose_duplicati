import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace


SPEC = importlib.util.spec_from_file_location(
    "prepare_rotation_disk",
    Path(__file__).resolve().parents[1] / "tools/prepare_rotation_disk.py",
)
prepare_disk = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(Path(SPEC.origin).parent), *sys.path]):
    SPEC.loader.exec_module(prepare_disk)


class PrepareDiskTests(unittest.TestCase):
    def test_help_describes_whole_disk_and_btrfs_layout(self):
        result = subprocess.run(
            [sys.executable, str(SPEC.origin), "--help"],
            check=True, text=True, capture_output=True,
        )
        self.assertIn("entire dedicated disk", result.stdout)
        self.assertIn("LUKS2 encrypted container", result.stdout)
        self.assertIn("top-level subvolume (ID 5)", result.stdout)
        self.assertIn("current/  Btrfs subvolume", result.stdout)
        self.assertIn("all existing data and its partition table are destroyed", result.stdout)
        self.assertIn("Scheduled rotation is not implemented", result.stdout)

    def test_refuses_unconfirmed_disk_without_formatting(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "rotation.json"
            config.write_text('{"disks": []}', encoding="utf-8")
            with patch.object(prepare_disk.os, "geteuid", return_value=0), \
                    patch.object(prepare_disk.sys.stdin, "isatty", return_value=True), \
                    patch.object(prepare_disk, "get_disk", return_value=("/dev/test1", {"type": "disk"})), \
                    patch("builtins.input", return_value="no"), \
                    patch.object(prepare_disk, "run") as run:
                with self.assertRaises(prepare_disk.PreparationError):
                    prepare_disk.prepare("/dev/test1", config, Path(directory))
                run.assert_not_called()
                self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["disks"], [])

    def test_refuses_changed_disk_before_formatting(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "rotation.json"
            config.write_text('{"disks": []}', encoding="utf-8")
            identities = [
                ("/dev/test1", {"type": "disk", "uuid": "first"}),
                ("/dev/test1", {"type": "disk", "uuid": "other"}),
            ]
            with patch.object(prepare_disk.os, "geteuid", return_value=0), \
                    patch.object(prepare_disk.sys.stdin, "isatty", return_value=True), \
                    patch.object(prepare_disk, "get_disk", side_effect=identities), \
                    patch("builtins.input", return_value="/dev/test1"), \
                    patch.object(prepare_disk, "run") as run:
                with self.assertRaises(prepare_disk.PreparationError):
                    prepare_disk.prepare("/dev/test1", config, Path(directory))
                run.assert_not_called()

    def test_refuses_noninteractive_preparation(self):
        with patch.object(prepare_disk.os, "geteuid", return_value=0), \
                patch.object(prepare_disk.sys.stdin, "isatty", return_value=False), \
                patch.object(prepare_disk, "run") as run:
            with self.assertRaises(prepare_disk.PreparationError):
                prepare_disk.prepare("/dev/test1", Path("/not-used"), Path("/not-used"))
            run.assert_not_called()

    def test_prepares_and_enrolls_only_after_unmount(self):
        luks = "00000000-0000-0000-0000-000000000001"
        filesystem = "00000000-0000-0000-0000-000000000002"
        subvolume = "00000000-0000-0000-0000-000000000003"
        journal_uuid = "00000000-0000-0000-0000-000000000004"
        commands = []

        def fake_run(args, **kwargs):
            commands.append(args)
            if args[:2] == ["cryptsetup", "luksUUID"]:
                return luks
            if args[0] == "blkid":
                return filesystem
            if args[:3] == ["btrfs", "subvolume", "show"]:
                return f"UUID: {subvolume}\n"
            return ""

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "rotation.json"
            config.write_text('{"disks": []}', encoding="utf-8")
            keys = Path(directory) / "keys"
            keys.mkdir(mode=0o700)
            metadata = SimpleNamespace(st_uid=0, st_mode=0o40700)
            with patch.object(prepare_disk.os, "geteuid", return_value=0), \
                    patch.object(prepare_disk.sys.stdin, "isatty", return_value=True), \
                    patch.object(prepare_disk, "get_disk", return_value=("/dev/test1", {"type": "disk"})), \
                    patch.object(Path, "is_dir", return_value=True), \
                    patch.object(Path, "stat", return_value=metadata), \
                    patch.object(Path, "chmod"), \
                    patch.object(prepare_disk, "subvolume_uuid", side_effect=[subvolume, journal_uuid]), \
                    patch.object(prepare_disk, "initialize") as initialize, \
                    patch("builtins.input", return_value="/dev/test1"), \
                    patch.object(prepare_disk, "run", side_effect=fake_run):
                prepare_disk.prepare("/dev/test1", config, keys)
            enrolled = json.loads(config.read_text(encoding="utf-8"))["disks"]
            self.assertEqual(len(enrolled), 1)
            self.assertEqual(
                (enrolled[0]["luks_uuid"], enrolled[0]["filesystem_uuid"], enrolled[0]["subvolume_uuid"]),
                (luks, filesystem, subvolume),
            )
            self.assertEqual(os.stat(enrolled[0]["key_file"]).st_mode & 0o777, 0o600)
            self.assertEqual(enrolled[0]["journal_subvolume_uuid"], journal_uuid)
            self.assertEqual(initialize.call_args.args[1:], (luks, filesystem, journal_uuid, subvolume))
            self.assertEqual(len([c for c in commands if c[:3] == ["btrfs", "subvolume", "create"]]), 2)
            unmount_index = next(i for i, command in enumerate(commands) if command[0] == "umount")
            close_index = next(i for i, command in enumerate(commands) if command[:2] == ["cryptsetup", "close"])
            self.assertLess(unmount_index, close_index)

    def test_unmount_failure_keeps_mapping_and_does_not_enroll(self):
        commands = []

        def fake_run(args, **kwargs):
            commands.append(args)
            if args[:2] == ["cryptsetup", "luksUUID"] or args[0] == "blkid":
                return "00000000-0000-0000-0000-000000000001"
            if args[:3] == ["btrfs", "subvolume", "show"]:
                return "UUID: 00000000-0000-0000-0000-000000000002\n"
            if args[0] == "umount":
                raise prepare_disk.PreparationError("unmount failed")
            return ""

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "rotation.json"
            config.write_text('{"disks": []}', encoding="utf-8")
            keys = Path(directory) / "keys"
            keys.mkdir(mode=0o700)
            mount = Path(directory) / "mount"
            mount.mkdir()
            metadata = SimpleNamespace(st_uid=0, st_mode=0o40700)
            with patch.object(prepare_disk.os, "geteuid", return_value=0), \
                    patch.object(prepare_disk.sys.stdin, "isatty", return_value=True), \
                    patch.object(prepare_disk, "get_disk", return_value=("/dev/test1", {"type": "disk"})), \
                    patch.object(Path, "is_dir", return_value=True), \
                    patch.object(Path, "stat", return_value=metadata), \
                    patch.object(Path, "chmod"), \
                    patch.object(prepare_disk, "initialize"), \
                    patch.object(prepare_disk.tempfile, "mkdtemp", return_value=str(mount)), \
                    patch("builtins.input", return_value="/dev/test1"), \
                    patch.object(prepare_disk, "run", side_effect=fake_run):
                with self.assertRaisesRegex(prepare_disk.PreparationError, "unmount failed"):
                    prepare_disk.prepare("/dev/test1", config, keys)
            self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["disks"], [])
            self.assertTrue(mount.exists())
            self.assertFalse(any(command[:2] == ["cryptsetup", "close"] for command in commands))
            self.assertEqual(len(list(keys.iterdir())), 1)

    def test_atomic_config_write_preserves_other_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rotation.json"
            expected = {"external_mount": "/data/external", "disks": [{"luks_uuid": "test"}]}
            prepare_disk.write_config(path, expected)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_parses_only_subvolume_uuid_not_parent(self):
        output = "  UUID: 00000000-0000-0000-0000-000000000001\n  Parent UUID: 00000000-0000-0000-0000-000000000002\n"
        with patch.object(prepare_disk, "run", return_value=output):
            self.assertEqual(
                prepare_disk.subvolume_uuid("/snapshot"),
                "00000000-0000-0000-0000-000000000001",
            )

    def test_validates_whole_disk_and_refuses_mounted_or_dependent_devices(self):
        for kind, extra, accepted in (
            ("disk", {"mountpoints": [None]}, True),
            ("part", {"mountpoints": [None]}, False),
            ("disk", {"mountpoints": ["/data"]}, False),
            ("disk", {"mountpoints": ["[SWAP]"]}, False),
            ("disk", {"mountpoints": [None], "children": [{"path": "/dev/test1"}]}, False),
            ("disk", {"mountpoints": None}, False),
        ):
            device = {"path": "/dev/test1", "type": kind, "maj:min": "8:16", "serial": "test", **extra}
            with self.subTest(extra=extra), \
                    patch.object(prepare_disk.os.path, "realpath", return_value="/dev/test1"), \
                    patch.object(prepare_disk.os, "stat") as device_stat, \
                    patch.object(prepare_disk.stat, "S_ISBLK", return_value=True), \
                    patch.object(prepare_disk, "run", return_value=json.dumps({"blockdevices": [device]})):
                device_stat.return_value.st_mode = 0
                device_stat.return_value.st_rdev = os.makedev(8, 16)
                if accepted:
                    self.assertEqual(prepare_disk.get_disk("/dev/test1")[1], device)
                else:
                    with self.assertRaises(prepare_disk.PreparationError):
                        prepare_disk.get_disk("/dev/test1")

    def test_refuses_ambiguous_or_inconsistent_device_identity(self):
        for extra in ({"maj:min": "8:16"}, {"maj:min": "8:17", "serial": "test"}):
            device = {"path": "/dev/test1", "type": "disk", "mountpoints": [], **extra}
            with self.subTest(extra=extra), \
                    patch.object(prepare_disk.os.path, "realpath", return_value="/dev/test1"), \
                    patch.object(prepare_disk.os, "stat") as device_stat, \
                    patch.object(prepare_disk.stat, "S_ISBLK", return_value=True), \
                    patch.object(prepare_disk, "run", return_value=json.dumps({"blockdevices": [device]})):
                device_stat.return_value.st_rdev = os.makedev(8, 16)
                with self.assertRaises(prepare_disk.PreparationError):
                    prepare_disk.get_disk("/dev/test1")


if __name__ == "__main__":
    unittest.main()
