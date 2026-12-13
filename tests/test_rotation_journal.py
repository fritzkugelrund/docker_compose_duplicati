import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "rotation_journal", Path(__file__).resolve().parents[1] / "tools/rotation_journal.py",
)
journal = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(journal)

DISK = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
FILESYSTEM = "00000000-0000-0000-0000-000000000003"
CURRENT = "00000000-0000-0000-0000-000000000004"
SNAPSHOT = "00000000-0000-0000-0000-000000000005"
REPLACEMENT = "00000000-0000-0000-0000-000000000006"


class RotationJournalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        patcher = patch.object(journal, "ROOT_UID", os.getuid())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = Path(self.temporary.name)
        self.state = journal.RotationJournal(self.path)
        self.state.initialize()

    def begin(self):
        self.state.begin(DISK, FILESYSTEM, CURRENT, CURRENT)

    def snapshot(self):
        self.state.snapshot_created(SNAPSHOT, CURRENT, True)

    def test_requires_explicit_initialization_and_refuses_reinitialization(self):
        with self.assertRaisesRegex(journal.JournalError, "already exists"):
            self.state.initialize()
        (self.path / "rotation.json").unlink()
        with self.assertRaisesRegex(journal.JournalError, "Cannot open rotation journal"):
            self.state.status()

    def test_success_survives_reopen_and_needs_cleanup_before_another_run(self):
        self.begin()
        self.snapshot()
        self.state.start_copy()
        self.state.commit_copy()
        reopened = journal.RotationJournal(self.path)
        self.assertEqual(reopened.status()["transaction"]["phase"], "committed")
        with self.assertRaisesRegex(journal.JournalError, "already exists"):
            reopened.begin(DISK, FILESYSTEM, CURRENT, CURRENT)
        reopened.finish_cleanup(CURRENT)
        reopened.begin(DISK, FILESYSTEM, CURRENT, CURRENT)

    def test_interrupted_copy_requires_verified_rollback_and_persists_new_uuid(self):
        self.begin()
        self.snapshot()
        self.state.start_copy()
        reopened = journal.RotationJournal(self.path)
        with self.assertRaisesRegex(journal.JournalError, "transition"):
            reopened.finish_cleanup(CURRENT)
        reopened.start_rollback()
        with self.assertRaisesRegex(journal.JournalError, "identity"):
            reopened.replacement_created(REPLACEMENT, OTHER, False)
        reopened.replacement_created(REPLACEMENT, SNAPSHOT, False)
        with self.assertRaisesRegex(journal.JournalError, "verified replacement"):
            reopened.rollback_installed(CURRENT)
        reopened.rollback_installed(REPLACEMENT)
        reopened.finish_cleanup(REPLACEMENT)
        with self.assertRaisesRegex(journal.JournalError, "authorized UUID"):
            reopened.begin(DISK, FILESYSTEM, CURRENT, CURRENT)
        reopened.begin(DISK, FILESYSTEM, CURRENT, REPLACEMENT)

    def test_rejects_unverified_snapshot_and_replacement_properties(self):
        self.begin()
        for snapshot, parent, readonly in (
                (SNAPSHOT, OTHER, True), (CURRENT, CURRENT, True),
                (SNAPSHOT, CURRENT, False), (SNAPSHOT, CURRENT, 1)):
            with self.subTest(snapshot=snapshot, parent=parent, readonly=readonly):
                with self.assertRaises(journal.JournalError):
                    self.state.snapshot_created(snapshot, parent, readonly)
        self.snapshot()
        self.state.start_copy()
        self.state.start_rollback()
        for replacement, parent, readonly in (
                (CURRENT, SNAPSHOT, False), (SNAPSHOT, SNAPSHOT, False),
                (REPLACEMENT, SNAPSHOT, True), (REPLACEMENT, SNAPSHOT, 0)):
            with self.subTest(replacement=replacement, readonly=readonly):
                with self.assertRaises(journal.JournalError):
                    self.state.replacement_created(replacement, parent, readonly)

    def test_hold_blocks_new_copy_without_interrupting_a_running_copy(self):
        self.begin()
        self.snapshot()
        self.state.hold(DISK)
        with self.assertRaisesRegex(journal.JournalError, "exchange hold"):
            self.state.start_copy()
        self.state.finish_cleanup(CURRENT)
        with self.assertRaisesRegex(journal.JournalError, "exchange hold"):
            self.begin()
        self.state.observe_absent(DISK)
        self.begin()
        self.snapshot()
        self.state.start_copy()
        self.state.hold(DISK)
        with self.assertRaisesRegex(journal.JournalError, "during a transaction"):
            self.state.observe_absent(DISK)
        self.state.commit_copy()
        self.state.finish_cleanup(CURRENT)
        self.assertIn(DISK, self.state.status()["holds"])

    def test_identity_change_and_unexpected_cleanup_are_rejected(self):
        self.begin()
        self.state.finish_cleanup(CURRENT)
        with self.assertRaisesRegex(journal.JournalError, "identity changed"):
            self.state.begin(DISK, OTHER, CURRENT, CURRENT)
        self.begin()
        with self.assertRaisesRegex(journal.JournalError, "changed before cleanup"):
            self.state.finish_cleanup(OTHER)
        self.assertEqual(self.state.status()["transaction"]["phase"], "snapshot-intent")

    def test_concurrent_begin_allows_only_one_transaction(self):
        barrier = threading.Barrier(2)

        def begin(disk):
            barrier.wait()
            try:
                journal.RotationJournal(self.path).begin(disk, FILESYSTEM, CURRENT, CURRENT)
                return "started"
            except journal.JournalError:
                return "rejected"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(begin, (DISK, OTHER)))
        self.assertCountEqual(results, ["started", "rejected"])

    def test_failed_flush_does_not_authorize_copy(self):
        self.begin()
        self.snapshot()
        with patch.object(journal.os, "fsync", side_effect=OSError("I/O failure")):
            with self.assertRaisesRegex(journal.JournalError, "persist"):
                self.state.start_copy()
        self.assertEqual(self.state.status()["transaction"]["phase"], "snapshot-ready")

    def test_corrupt_state_and_insecure_files_fail_closed(self):
        path = self.path / "rotation.json"
        path.write_text('{"version": 1}', encoding="utf-8")
        with self.assertRaises(journal.JournalError):
            self.state.status()
        state = {
            "version": 1, "disks": {DISK: {
                "filesystem": FILESYSTEM, "enrolled": CURRENT, "current": CURRENT,
            }},
            "holds": [], "transaction": {
                "disk": DISK, "current": CURRENT, "phase": [], "snapshot": None, "replacement": None,
            },
        }
        path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(journal.JournalError):
            self.state.status()
        path.chmod(0o644)
        with self.assertRaisesRegex(journal.JournalError, "private"):
            self.state.status()


if __name__ == "__main__":
    unittest.main()
