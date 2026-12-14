import copy
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
with patch.object(sys, "path", [str(TOOLS), *sys.path]):
    disk_state = importlib.import_module("rotation_disk_journal")
    host_state = importlib.import_module("rotation_journal")
    manual = importlib.import_module("rotation_manual")

from test_rotation_external import Crash, Events, FakeDisk, external


DISK = "00000000-0000-0000-0000-000000000001"
FILESYSTEM = "00000000-0000-0000-0000-000000000002"
CURRENT = "00000000-0000-0000-0000-000000000003"
JOURNAL = "00000000-0000-0000-0000-000000000004"


class RotationDiskJournalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.patches = [
            patch.object(disk_state, "ROOT_UID", os.getuid()),
            patch.object(host_state, "ROOT_UID", os.getuid()),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def setup_disk(self, *, crash=None, fail_copy=False):
        mount = self.root / str(len(list(self.root.iterdir())))
        mount.mkdir()
        directory = mount / "journal"
        directory.mkdir(mode=0o700)
        disk_state.initialize(directory, DISK, FILESYSTEM, JOURNAL, CURRENT)
        state_dir = mount / "host-state"
        state_dir.mkdir(mode=0o700)
        host = host_state.RotationJournal(state_dir)
        host.initialize()
        events = Events(crash)
        disk = FakeDisk(events, fail_copy)
        disk.mount = mount
        inspect = disk.inspect
        disk.inspect = lambda name: (external.Subvolume(JOURNAL, None, False)
                                    if name == "journal" else inspect(name))
        enrollment = {"luks_uuid": DISK, "filesystem_uuid": FILESYSTEM,
                      "subvolume_uuid": CURRENT, "journal_subvolume_uuid": JOURNAL}
        on_disk = disk_state.DiskJournal(disk, enrollment)
        return host, disk, on_disk, events

    def test_success_and_rollback_update_snapshots_and_timestamps(self):
        host, disk, on_disk, _ = self.setup_disk()
        record = on_disk.start(host.status(), CURRENT)
        self.assertEqual(on_disk.read()["status"], "in-progress")
        copy_runner = external.ExternalCopy(disk_state.TrackedJournal(host, on_disk, record), disk)
        copy_runner.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        manual.finish_disk_journal(host, on_disk, record, "succeeded")
        saved = on_disk.read()
        self.assertEqual(saved["status"], "succeeded")
        self.assertEqual(saved["host_journal"], host.status())
        self.assertIsNotNone(saved["started_at"])
        self.assertEqual(saved["last_success_at"], saved["finished_at"])
        last_success = saved["last_success_at"]

        disk.fail_copy = True
        record = on_disk.start(host.status(), disk.inspect(external.CURRENT).uuid)
        copy_runner = external.ExternalCopy(disk_state.TrackedJournal(host, on_disk, record), disk)
        with self.assertRaisesRegex(external.ExternalCopyError, "simulated rsync failure"):
            copy_runner.copy(DISK, FILESYSTEM, CURRENT, "/verified/source")
        manual.finish_disk_journal(host, on_disk, record, "failed")
        saved = on_disk.read()
        self.assertEqual(saved["status"], "failed")
        self.assertIsNotNone(saved["failed_at"])
        self.assertEqual(saved["recovery"], "resolved")
        self.assertEqual(saved["last_success_at"], last_success)
        self.assertEqual(saved["current"], disk.inspect(external.CURRENT).uuid)
        self.assertEqual(saved["host_journal"], host.status())

    def test_all_copy_interruption_points_leave_in_progress(self):
        host, disk, on_disk, events = self.setup_disk()
        record = on_disk.start(host.status(), CURRENT)
        events.events.clear()
        external.ExternalCopy(disk_state.TrackedJournal(host, on_disk, record), disk).copy(
            DISK, FILESYSTEM, CURRENT, "/verified/source")
        count = len(events.events)
        for step in range(1, count + 1):
            with self.subTest(step=step):
                host, disk, on_disk, events = self.setup_disk()
                record = on_disk.start(host.status(), CURRENT)
                events.events.clear()
                events.crash = step
                with self.assertRaises(Crash):
                    external.ExternalCopy(disk_state.TrackedJournal(host, on_disk, record), disk).copy(
                        DISK, FILESYSTEM, CURRENT, "/verified/source")
                self.assertEqual(on_disk.read()["status"], "in-progress")

    def test_all_rollback_interruption_points_leave_in_progress(self):
        host, disk, on_disk, events = self.setup_disk(fail_copy=True)
        record = on_disk.start(host.status(), CURRENT)
        events.events.clear()
        with self.assertRaises(external.ExternalCopyError):
            external.ExternalCopy(disk_state.TrackedJournal(host, on_disk, record), disk).copy(
                DISK, FILESYSTEM, CURRENT, "/verified/source")
        for step in range(1, len(events.events) + 1):
            with self.subTest(step=step):
                host, disk, on_disk, events = self.setup_disk(fail_copy=True)
                record = on_disk.start(host.status(), CURRENT)
                events.events.clear()
                events.crash = step
                with self.assertRaises(Crash):
                    external.ExternalCopy(disk_state.TrackedJournal(host, on_disk, record), disk).copy(
                        DISK, FILESYSTEM, CURRENT, "/verified/source")
                self.assertEqual(on_disk.read()["status"], "in-progress")

    def test_write_failure_or_unresolved_record_cannot_start_a_copy(self):
        host, disk, on_disk, _ = self.setup_disk()
        with patch.object(disk, "sync", side_effect=external.ExternalCopyError("sync failed")):
            with self.assertRaisesRegex(external.ExternalCopyError, "sync failed"):
                on_disk.start(host.status(), CURRENT)
        self.assertEqual(on_disk.read()["status"], "in-progress")
        with self.assertRaisesRegex(disk_state.DiskJournalError, "unresolved"):
            on_disk.start(host.status(), CURRENT)
        self.assertEqual(disk.items[external.CURRENT][1], "old")

    def test_wrong_subvolume_or_corrupt_record_fails_closed(self):
        _, disk, on_disk, _ = self.setup_disk()
        disk.inspect = lambda _: external.Subvolume(CURRENT, None, False)
        with self.assertRaisesRegex(disk_state.DiskJournalError, "identity"):
            on_disk.read()
        disk.inspect = lambda _: external.Subvolume(JOURNAL, None, False)
        (disk.mount / "journal" / "status.json").write_text("{")
        with self.assertRaisesRegex(disk_state.DiskJournalError, "read"):
            on_disk.read()

    def test_failed_or_interrupted_copy_cannot_be_published_as_success(self):
        host, _, on_disk, _ = self.setup_disk()
        record = on_disk.start(host.status(), CURRENT)
        host.begin(DISK, FILESYSTEM, CURRENT, CURRENT)
        with self.assertRaisesRegex(disk_state.DiskJournalError, "unresolved"):
            manual.finish_disk_journal(host, on_disk, record, "succeeded")
        self.assertEqual(on_disk.read()["status"], "in-progress")
        on_disk.note_failure(record, host.status())
        saved = on_disk.read()
        self.assertIsNotNone(saved["failed_at"])
        self.assertEqual(saved["recovery"], "unresolved")
        self.assertEqual(saved["host_journal"]["transaction"]["phase"], "snapshot-intent")

    def test_untrusted_or_changed_record_is_rejected(self):
        _, disk, on_disk, _ = self.setup_disk()
        path = disk.mount / "journal" / "status.json"
        record = copy.deepcopy(on_disk.read())
        record["disk"] = CURRENT
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(disk_state.DiskJournalError, "identity"):
            on_disk.read()
        path.chmod(0o644)
        with self.assertRaisesRegex(disk_state.DiskJournalError, "private"):
            disk_state.read_record(path.parent)


if __name__ == "__main__":
    unittest.main()
