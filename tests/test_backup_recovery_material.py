import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "backup_recovery_material",
    Path(__file__).resolve().parents[1] / "tools/backup_recovery_material.py",
)
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


class RecoveryBackupTests(unittest.TestCase):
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
