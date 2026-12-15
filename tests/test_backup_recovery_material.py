import importlib.util
import io
import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import sys
from types import SimpleNamespace


SPEC = importlib.util.spec_from_file_location(
    "backup_recovery_material",
    Path(__file__).resolve().parents[1] / "tools/backup_recovery_material.py",
)
recovery = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "tools"), *sys.path]):
    SPEC.loader.exec_module(recovery)


class RecoveryBackupTests(unittest.TestCase):
    def test_main_exports_under_rotation_lock_after_journal_validation(self):
        state = Path("/var/lib/duplicati-backup/rotation")
        events = []

        @contextmanager
        def lock(directory):
            self.assertEqual(directory, state)
            events.append("lock")
            yield
            events.append("unlock")

        class Journal:
            def __init__(self, directory):
                self.directory = directory

            def status(self):
                events.append(("validate", self.directory))

        def export(*args):
            events.append("export")
            return Path("/recovery/archive.gpg")

        with patch.object(recovery.os, "geteuid", return_value=0), \
                patch.object(recovery.sys.stdin, "isatty", return_value=True), \
                patch.object(recovery.sys, "argv", ["backup", "--mount", "/recovery",
                                                   "--filesystem-uuid", "test"]), \
                patch.object(recovery, "recovery_inputs", return_value=([Path("/input")], state)), \
                patch.object(recovery.getpass, "getpass", return_value="passphrase"), \
                patch.object(recovery, "operation_lock", lock), \
                patch.object(recovery, "RotationJournal", Journal), \
                patch.object(recovery, "backup", side_effect=export):
            self.assertEqual(recovery.main(), 0)
        self.assertEqual(events, ["lock", ("validate", state), "export", "unlock"])

    def test_inventory_includes_flattened_config_key_ca_journal_and_each_enrolled_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guard = root
            (guard / "configs").mkdir(parents=True)
            keys = root / "keys"
            keys.mkdir()
            state = root / "state"
            state.mkdir()
            settings, ca, config = root / "settings.key", root / "ca.pem", root / "rotation.json"
            key = keys / "disk.key"
            for path in (settings, ca, config, key, state / "rotation.json",
                         guard / "compose.yaml", guard / "configs/compose.env"):
                path.write_text("test")
            (guard / "configs/manager.json").write_text(json.dumps({"settings_key": str(settings)}))
            args = SimpleNamespace(config_dir=guard, rotation_config=config, settings_key=settings,
                                   key_dir=keys, include=[])
            rotation = {"disks": [{"key_file": str(key)}],
                        "api": {"ca_file": str(ca)}, "state_directory": str(state)}
            with patch.object(recovery, "load_config", return_value=rotation):
                inputs, directory = recovery.recovery_inputs(args)
                self.assertIn(guard / "configs/manager.json", inputs)
                self.assertIn(ca, inputs)
                self.assertIn(settings, inputs)
                self.assertIn(state / "rotation.json", inputs)
                self.assertEqual(directory, state)
                rotation["disks"][0]["key_file"] = str(root / "outside")
                with self.assertRaisesRegex(recovery.BackupError, "outside key directory"):
                    recovery.recovery_inputs(args)

    def test_missing_required_input_fails_before_prompt_or_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "missing.json")
            args = ["backup_recovery_material.py", "--mount", directory,
                    "--filesystem-uuid", "test", "--rotation-config", missing]
            with patch.object(recovery.os, "geteuid", return_value=0), \
                    patch.object(recovery.sys.stdin, "isatty", return_value=True), \
                    patch.object(recovery.sys, "argv", args), \
                    patch.object(recovery.sys, "stderr", new_callable=io.StringIO) as stderr, \
                    patch.object(recovery.getpass, "getpass") as prompt, \
                    patch.object(recovery, "backup") as backup:
                self.assertEqual(recovery.main(), 1)
                self.assertIn("missing or empty", stderr.getvalue())
                prompt.assert_not_called()
                backup.assert_not_called()

    def test_mount_identity_requires_exact_mount_and_uuid(self):
        record = {"target": "/media/backup", "uuid": "abcd", "fstype": "btrfs",
                  "source": "/dev/test", "fsroot": "/"}
        response = subprocess.CompletedProcess([], 0, json.dumps({"filesystems": [record]}), "")
        with patch.object(recovery.subprocess, "run", return_value=response):
            self.assertEqual(recovery.mount_identity(Path("/media/backup"), "ABCD"), record)
            with self.assertRaises(recovery.BackupError):
                recovery.mount_identity(Path("/media/backup"), "different")
            with self.assertRaises(recovery.BackupError):
                recovery.mount_identity(Path("/media/other"), "abcd")

    def test_missing_empty_and_symlinked_inputs_fail(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory(dir="/dev/shm") as dest:
            root = Path(source)
            destination = Path(dest)
            device = destination.stat().st_dev
            with self.assertRaises(OSError):
                recovery.collect_files([root / "missing"], destination, device)
            with self.assertRaises(recovery.BackupError):
                recovery.collect_files([root], destination, device)
            (root / "link").symlink_to("/etc/passwd")
            with self.assertRaises(recovery.BackupError):
                recovery.collect_files([root], destination, device)

    def test_refuses_input_on_destination_filesystem(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "key"
            source.write_text("synthetic")
            with self.assertRaisesRegex(recovery.BackupError, "destination filesystem"):
                recovery.collect_files([source], root / "other", source.stat().st_dev)

    @unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgconf"), "GnuPG required")
    def test_encrypted_backup_round_trip_and_failed_verification_cleanup(self):
        with tempfile.TemporaryDirectory() as source, \
                tempfile.TemporaryDirectory(dir="/dev/shm") as destination, \
                tempfile.TemporaryDirectory() as home:
            root = Path(source)
            mount = Path(destination)
            key = root / "key"
            config = root / "settings.json"
            key.write_bytes(b"synthetic-private-key-12345")
            config.write_text('{"synthetic": true}', encoding="utf-8")
            passphrase = b"synthetic-passphrase-not-a-secret"
            identity = {"target": str(mount), "uuid": "test"}
            try:
                with patch.dict(os.environ, {"GNUPGHOME": home}), \
                        patch.object(recovery, "mount_identity", return_value=identity):
                    archive = recovery.backup(mount, "test", [key, config], passphrase)
                    ciphertext = archive.read_bytes()
                    self.assertNotIn(key.read_bytes(), ciphertext)
                    self.assertNotIn(config.read_bytes(), ciphertext)
                    with archive.open("rb") as encrypted:
                        process = recovery.start_gpg(
                            "decrypt", passphrase, stdin=encrypted, stdout=subprocess.PIPE,
                        )
                        plaintext, stderr = process.communicate()
                    self.assertEqual(process.returncode, 0, stderr.decode())
                    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:") as restored:
                        self.assertEqual(restored.extractfile("root/" + str(key).lstrip("/")).read(), key.read_bytes())
                        self.assertEqual(restored.extractfile("root/" + str(config).lstrip("/")).read(), config.read_bytes())
                    with archive.open("rb") as encrypted:
                        with self.assertRaises((recovery.BackupError, tarfile.TarError)):
                            recovery.verify_archive(encrypted, b"wrong-passphrase", {})
                    before = set(mount.iterdir())
                    with patch.object(recovery, "verify_archive", side_effect=recovery.BackupError("verification failed")):
                        with self.assertRaisesRegex(recovery.BackupError, "verification failed"):
                            recovery.backup(mount, "test", [key, config], passphrase)
                    self.assertEqual(set(mount.iterdir()), before)
                    with patch.object(recovery, "mount_identity", side_effect=[identity, {"uuid": "changed"}]):
                        with self.assertRaisesRegex(recovery.BackupError, "mount changed"):
                            recovery.backup(mount, "test", [key, config], passphrase)
                    self.assertEqual(set(mount.iterdir()), before)
                    files = recovery.collect_files([key], mount, mount.stat().st_dev)
                    key.write_bytes(b"changed")
                    with tempfile.TemporaryFile() as output:
                        with self.assertRaisesRegex(recovery.BackupError, "changed"):
                            recovery.encrypt_archive(output, files, passphrase)
            finally:
                subprocess.run(["gpgconf", "--homedir", home, "--kill", "gpg-agent"],
                               check=False, capture_output=True)


if __name__ == "__main__":
    unittest.main()
