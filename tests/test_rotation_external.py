import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid


TOOLS = Path(__file__).resolve().parents[1] / "tools"
SPEC = importlib.util.spec_from_file_location("rotation_external", TOOLS / "rotation_external.py")
external = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(TOOLS), *sys.path]):
    SPEC.loader.exec_module(external)
journal = sys.modules["rotation_journal"]

DISK = "00000000-0000-0000-0000-000000000001"
FILESYSTEM = "00000000-0000-0000-0000-000000000002"
CURRENT = "00000000-0000-0000-0000-000000000003"


class Crash(BaseException):
    pass


class Events:
    def __init__(self, crash=None):
        self.events = []
        self.crash = crash

    def event(self, label):
        self.events.append(label)
        if self.crash == len(self.events):
            raise Crash(label)


class JournalEvents:
    def __init__(self, wrapped, events):
        self.wrapped = wrapped
        self.events = events

    def __getattr__(self, name):
        method = getattr(self.wrapped, name)
        if name == "status":
            return method

        def call(*args):
            self.events.event("before journal " + name)
            result = method(*args)
            self.events.event("after journal " + name)
            return result
        return call


class FakeDisk:
    def __init__(self, events, fail_copy=False):
        self.events = events
        self.fail_copy = fail_copy
        self.filesystem_uuid = FILESYSTEM
        self.items = {external.CURRENT: (external.Subvolume(CURRENT, None, False), "old")}

    def inspect(self, name):
        value = self.items.get(name)
        return value[0] if value else None

    def snapshot(self, source, destination, expected, readonly):
        self.events.event("before snapshot " + destination)
        info, content = self.items[source]
        if info.uuid != expected or destination in self.items:
            raise external.ExternalCopyError("snapshot changed")
        self.items[destination] = (external.Subvolume(str(uuid.uuid4()), info.uuid, readonly), content)
        self.events.event("after snapshot " + destination)

    def rename(self, source, destination, expected):
        self.events.event("before rename " + source)
        if self.items[source][0].uuid != expected or destination in self.items:
            raise external.ExternalCopyError("rename changed")
        self.items[destination] = self.items.pop(source)
        self.events.event("after rename " + source)

    def delete(self, name, expected):
        self.events.event("before delete " + name)
        if self.items[name][0].uuid != expected:
            raise external.ExternalCopyError("delete changed")
        del self.items[name]
        self.events.event("after delete " + name)

    def sync(self):
        self.events.event("before sync")
        self.events.event("after sync")

    def copy(self, _, expected):
        self.events.event("before copy")
        info, _ = self.items[external.CURRENT]
        if info.uuid != expected:
            raise external.ExternalCopyError("copy changed")
        self.items[external.CURRENT] = (info, "new" if not self.fail_copy else "partial")
        self.events.event("after copy")
        if self.fail_copy:
            raise external.ExternalCopyError("simulated rsync failure")


class RsyncProgressTests(unittest.TestCase):
    def test_overall_progress_excludes_unchanged_files_and_counts_hardlinks_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "first", root / "second"
            target1, target2 = root / "target1", root / "target2"
            for path in (first, second, target1, target2):
                path.mkdir()
            (first / "new").write_bytes(b"a" * 20000)
            os.link(first / "new", first / "hardlink")
            (first / "same").write_bytes(b"b" * 10000)
            (target1 / "same").write_bytes(b"b" * 10000)
            metadata = (first / "same").stat()
            os.utime(target1 / "same", ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            (second / "new").write_bytes(b"c" * 30000)
            commands = [
                ["rsync", "-aH", "--", str(first) + "/", str(target1) + "/"],
                ["rsync", "-aH", "--", str(second) + "/", str(target2) + "/"],
            ]
            output = io.StringIO()
            with patch.object(sys, "stderr", output), patch.object(external.time, "monotonic", return_value=100) as clock:
                progress = external.RsyncProgress(commands)
                progress.estimate()
                self.assertEqual(progress.total, 50000)
                progress.copy(commands[0])
                progress._report(0, force=True)
                self.assertIn(" 40% (estimated)", output.getvalue())
                progress.copy(commands[1])
                self.assertNotIn("100%", output.getvalue())
                clock.return_value = 102
                progress.finish()
            self.assertEqual(progress.completed, 50000)
            self.assertIn("100% | average: 0.03 MB/s", output.getvalue())
            self.assertEqual((target1 / "new").stat().st_ino, (target1 / "hardlink").stat().st_ino)

    def test_estimation_and_copy_errors_do_not_report_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "source", root / "target"
            source.mkdir()
            target.mkdir()
            data = source / "data"
            data.write_text("test")
            command = ["rsync", "-a", "--", str(source) + "/", str(target) + "/"]
            output = io.StringIO()
            with patch.object(sys, "stderr", output):
                invalid = external.RsyncProgress([command], runner=lambda _: "unexpected")
                with self.assertRaisesRegex(external.ExternalCopyError, "transfer estimate"):
                    invalid.estimate()
                progress = external.RsyncProgress([command])
                progress.estimate()
                data.unlink()
                source.rmdir()
                with self.assertRaisesRegex(external.ExternalCopyError, "rsync failed"):
                    progress.copy(command)
            self.assertNotIn("100%", output.getvalue())

    def test_real_transfer_reports_intermediate_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "source", root / "target"
            source.mkdir()
            target.mkdir()
            (source / "data").write_bytes(b"x" * (3 * 1024 * 1024))
            command = ["rsync", "-a", "--bwlimit=1024", "--", str(source) + "/", str(target) + "/"]
            output = io.StringIO()
            with patch.object(sys, "stderr", output):
                progress = external.RsyncProgress([command])
                progress.estimate()
                progress.copy(command)
                progress.finish()
            percentages = [int(value) for value in re.findall(r"\]\s+(\d+)%", output.getvalue())]
            self.assertTrue(any(0 < value < 100 for value in percentages), percentages)
            self.assertEqual(percentages[-1], 100)
            self.assertEqual(progress.completed, 3 * 1024 * 1024)
            self.assertRegex(output.getvalue(), r"average: [0-9.]+ MB/s")


class ExternalCopyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root_patch = patch.object(journal, "ROOT_UID", os.getuid())
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def make_copy(self, crash=None, fail_copy=False):
        path = Path(self.temporary.name) / str(uuid.uuid4())
        path.mkdir(mode=0o700)
        state = journal.RotationJournal(path)
        state.initialize()
        events = Events(crash)
        disk = FakeDisk(events, fail_copy)
        return external.ExternalCopy(JournalEvents(state, events), disk), state, disk, events

    def test_success_and_failed_copy_rollback(self):
        copy, state, disk, _ = self.make_copy()
        copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        self.assertEqual(disk.items[external.CURRENT][1], "new")
        self.assertEqual(set(disk.items), {external.CURRENT})
        self.assertIsNone(state.status()["transaction"])

        copy, state, disk, _ = self.make_copy(fail_copy=True)
        with self.assertRaisesRegex(external.ExternalCopyError, "simulated rsync failure"):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        self.assertEqual(disk.items[external.CURRENT][1], "old")
        self.assertNotEqual(disk.items[external.CURRENT][0].uuid, CURRENT)
        self.assertEqual(set(disk.items), {external.CURRENT})
        self.assertIsNone(state.status()["transaction"])
        self.assertEqual(state.status()["disks"][DISK]["current"], disk.items[external.CURRENT][0].uuid)

    def test_recovery_after_every_success_path_interruption(self):
        copy, _, _, trace = self.make_copy()
        copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        for step, label in enumerate(trace.events, 1):
            with self.subTest(step=step, label=label):
                copy, state, disk, events = self.make_copy(crash=step)
                with self.assertRaises(Crash):
                    copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
                transaction = state.status()["transaction"]
                expected = "new" if (
                    (transaction and transaction["phase"] == "committed")
                    or (transaction is None and disk.items[external.CURRENT][1] == "new")
                ) else "old"
                events.crash = None
                copy.recover(DISK)
                self.assertEqual(disk.items[external.CURRENT][1], expected)
                self.assertEqual(set(disk.items), {external.CURRENT})
                self.assertIsNone(state.status()["transaction"])

    def test_recovery_after_every_rollback_path_interruption(self):
        copy, _, _, trace = self.make_copy(fail_copy=True)
        with self.assertRaises(external.ExternalCopyError):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        for step, label in enumerate(trace.events, 1):
            with self.subTest(step=step, label=label):
                copy, state, disk, events = self.make_copy(crash=step, fail_copy=True)
                with self.assertRaises(Crash):
                    copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
                events.crash = None
                copy.recover(DISK)
                self.assertEqual(disk.items[external.CURRENT][1], "old")
                self.assertEqual(set(disk.items), {external.CURRENT})
                self.assertIsNone(state.status()["transaction"])

    def test_unexpected_identity_refuses_recovery_without_deletion(self):
        copy, state, disk, _ = self.make_copy()
        state.begin(DISK, FILESYSTEM, CURRENT, CURRENT)
        disk.snapshot(external.CURRENT, external.PREVIOUS, CURRENT, True)
        prev, content = disk.items[external.PREVIOUS]
        disk.items[external.PREVIOUS] = (prev._replace(parent=DISK), content)
        with self.assertRaisesRegex(external.ExternalCopyError, "identity"):
            copy.recover(DISK)
        self.assertEqual(set(disk.items), {external.CURRENT, external.PREVIOUS})
        self.assertEqual(state.status()["transaction"]["phase"], "snapshot-intent")

    def test_refuses_a_mismatched_mounted_filesystem(self):
        copy, state, disk, _ = self.make_copy()
        disk.filesystem_uuid = DISK
        with self.assertRaisesRegex(external.ExternalCopyError, "enrolled filesystem"):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        self.assertIsNone(state.status()["transaction"])
        state.begin(DISK, FILESYSTEM, CURRENT, CURRENT)
        with self.assertRaisesRegex(external.ExternalCopyError, "different filesystem"):
            copy.recover(DISK)
        self.assertEqual(state.status()["transaction"]["phase"], "snapshot-intent")

    def test_hold_set_before_copy_prevents_writes_and_preserves_hold(self):
        copy, state, disk, events = self.make_copy()
        original = copy.disk.snapshot

        def snapshot(*args):
            original(*args)
            state.hold(DISK)

        copy.disk.snapshot = snapshot
        with self.assertRaisesRegex(external.ExternalCopyError, "exchange hold"):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        self.assertNotIn("before copy", events.events)
        self.assertEqual(disk.items[external.CURRENT][1], "old")
        self.assertEqual(set(disk.items), {external.CURRENT})
        self.assertIn(DISK, state.status()["holds"])

    def test_failed_rollback_retains_snapshot_and_transaction_for_retry(self):
        copy, state, disk, _ = self.make_copy(fail_copy=True)
        snapshot = disk.snapshot

        def fail_replacement(source, destination, expected, readonly):
            if destination == external.REPLACEMENT:
                raise external.ExternalCopyError("device unavailable")
            return snapshot(source, destination, expected, readonly)

        disk.snapshot = fail_replacement
        with self.assertRaisesRegex(external.ExternalCopyError, "recovery failed: device unavailable"):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        self.assertEqual(state.status()["transaction"]["phase"], "rollback-intent")
        self.assertEqual(disk.items[external.PREVIOUS][1], "old")
        disk.snapshot = snapshot
        copy.recover(DISK)
        self.assertEqual(disk.items[external.CURRENT][1], "old")
        self.assertIsNone(state.status()["transaction"])

    def test_cleanup_failure_keeps_committed_transaction(self):
        copy, state, disk, _ = self.make_copy()
        delete = disk.delete

        def fail_delete(*_):
            raise external.ExternalCopyError("disk unavailable")

        disk.delete = fail_delete
        with self.assertRaisesRegex(external.ExternalCopyError, "disk unavailable"):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        self.assertEqual(state.status()["transaction"]["phase"], "committed")
        disk.delete = delete
        copy.recover(DISK)
        self.assertEqual(disk.items[external.CURRENT][1], "new")
        self.assertIsNone(state.status()["transaction"])

    def test_rsync_mirrors_files_and_removes_old_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / external.CURRENT
            source.mkdir()
            target.mkdir()
            (source / "new").write_text("new backup", encoding="utf-8")
            (target / "old").write_text("stale", encoding="utf-8")
            disk = external.BtrfsExternal(root, "/dev/mapper/not-used", FILESYSTEM)
            with patch.object(disk, "inspect", return_value=external.Subvolume(CURRENT, None, False)):
                disk.copy(source, CURRENT)
            self.assertEqual((target / "new").read_text(encoding="utf-8"), "new backup")
            self.assertFalse((target / "old").exists())

    def test_root_snapshot_exclusion_does_not_hide_job_folders_or_protect_old_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "source", root / external.CURRENT
            source.mkdir()
            target.mkdir()
            temporary = ".rotation-source-" + "a" * 32
            (source / temporary).mkdir()
            (source / "job").mkdir()
            (source / "job" / "data").write_text("backup")
            (target / temporary).mkdir()
            (target / "old").write_text("stale")
            disk = external.BtrfsExternal(root, "/dev/mapper/not-used", FILESYSTEM)
            with patch.object(disk, "inspect", return_value=external.Subvolume(CURRENT, None, False)):
                disk.copy(source, CURRENT, exclude=temporary)
            self.assertEqual((target / "job" / "data").read_text(), "backup")
            self.assertFalse((target / temporary).exists())
            self.assertFalse((target / "old").exists())

    def test_selected_directories_mirror_contents_but_preserve_other_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "source", root / external.CURRENT
            source.mkdir()
            target.mkdir()
            for name in ("host-vps", "another-vps", "unselected"):
                (source / name).mkdir()
                (source / name / "new").write_text(name)
            (target / "host-vps").mkdir()
            (target / "host-vps" / "old").write_text("stale")
            (target / "unselected").mkdir()
            (target / "unselected" / "old").write_text("keep")
            (target / "root-file").write_text("keep")
            disk = external.BtrfsExternal(root, "/dev/mapper/not-used", FILESYSTEM)
            with patch.object(disk, "inspect", return_value=external.Subvolume(CURRENT, None, False)):
                disk.copy_selected(source, CURRENT, ["host-vps", "another-vps"])
            self.assertEqual((target / "host-vps" / "new").read_text(), "host-vps")
            self.assertFalse((target / "host-vps" / "old").exists())
            self.assertEqual((target / "another-vps" / "new").read_text(), "another-vps")
            self.assertEqual((target / "unselected" / "old").read_text(), "keep")
            self.assertEqual((target / "root-file").read_text(), "keep")

    def test_selected_copy_refuses_symlink_destination_before_modifying_any_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "source", root / external.CURRENT
            source.mkdir()
            target.mkdir()
            (source / "first").mkdir()
            (source / "first" / "file").write_text("new")
            (source / "second").mkdir()
            (target / "second").symlink_to(root)
            disk = external.BtrfsExternal(root, "/dev/mapper/not-used", FILESYSTEM)
            with patch.object(disk, "inspect", return_value=external.Subvolume(CURRENT, None, False)):
                with self.assertRaisesRegex(external.ExternalCopyError, "not a directory"):
                    disk.copy_selected(source, CURRENT, ["first", "second"])
            self.assertFalse((target / "first").exists())

    def test_selected_copy_failure_rolls_back_whole_batch(self):
        copy, state, disk, _ = self.make_copy()
        def partial_failure(_, expected, selected):
            self.assertEqual(selected, ["first", "second"])
            info, _ = disk.items[external.CURRENT]
            self.assertEqual(info.uuid, expected)
            disk.items[external.CURRENT] = (info, "partial")
            raise external.ExternalCopyError("selected copy failed")
        disk.copy_selected = partial_failure
        with self.assertRaisesRegex(external.ExternalCopyError, "selected copy failed"):
            copy.copy(DISK, FILESYSTEM, CURRENT, "/verified/source", selected=["first", "second"])
        self.assertEqual(disk.items[external.CURRENT][1], "old")
        self.assertIsNone(state.status()["transaction"])

    def test_mount_verification_rejects_wrong_identity_and_nested_mounts(self):
        mount = Path("/verified/mount")
        disk = external.BtrfsExternal(mount, "/dev/mapper/test", FILESYSTEM)
        device = os.makedev(253, 4)
        directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        mapper = SimpleNamespace(st_mode=stat.S_IFBLK | 0o600, st_rdev=device)
        good = {"target": str(mount), "fstype": "btrfs", "uuid": FILESYSTEM, "fsroot": "/",
                "options": "rw,relatime", "source": "/dev/dm-4"}

        def path_stat(path):
            return mapper if str(path) == "/dev/mapper/test" else directory

        with patch.object(Path, "resolve", return_value=mount), \
                patch.object(Path, "stat", autospec=True, side_effect=path_stat), \
                patch.object(external.os, "stat", return_value=mapper):
            for changes, valid in (
                    ({}, True), ({"uuid": DISK}, False), ({"fsroot": "/current"}, False),
                    ({"options": "ro"}, False), ({"children": [{"target": "/nested"}]}, False)):
                with self.subTest(changes=changes), \
                        patch.object(external, "run", return_value=json.dumps({"filesystems": [{**good, **changes}]})):
                    if valid:
                        disk.verify()
                    else:
                        with self.assertRaises(external.ExternalCopyError):
                            disk.verify()

    def test_subvolume_inspection_requires_local_subvolume_and_parses_identity(self):
        disk = external.BtrfsExternal("/verified/mount", "/dev/mapper/test", FILESYSTEM)
        metadata = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_ino=256, st_dev=43)
        mount = SimpleNamespace(st_dev=42)
        show = f"Name: current\nUUID: {CURRENT}\nParent UUID: {DISK}\nReceived UUID: -\n"
        with patch.object(disk, "verify"), \
                patch.object(Path, "lstat", return_value=metadata), \
                patch.object(Path, "stat", return_value=mount), \
                patch.object(external, "run", side_effect=["", show, "ro=false\n"]):
            self.assertEqual(disk.inspect(external.CURRENT), external.Subvolume(CURRENT, DISK, False))
        with patch.object(disk, "verify"), \
                patch.object(Path, "lstat", return_value=metadata), \
                patch.object(Path, "stat", return_value=mount), \
                patch.object(external, "run", return_value="nested subvolume"):
            with self.assertRaisesRegex(external.ExternalCopyError, "Nested subvolumes"):
                disk.inspect(external.CURRENT)

    def test_subvolume_inspection_rejects_symlink_and_regular_directory(self):
        disk = external.BtrfsExternal("/verified/mount", "/dev/mapper/test", FILESYSTEM)
        mount = SimpleNamespace(st_dev=42)
        for metadata in (
                SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_ino=256, st_dev=42),
                SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_ino=257, st_dev=42)):
            with self.subTest(mode=metadata.st_mode, inode=metadata.st_ino), \
                    patch.object(disk, "verify"), \
                    patch.object(Path, "lstat", return_value=metadata), \
                    patch.object(Path, "stat", return_value=mount):
                with self.assertRaisesRegex(external.ExternalCopyError, "Btrfs subvolume"):
                    disk.inspect(external.CURRENT)


if __name__ == "__main__":
    unittest.main()
