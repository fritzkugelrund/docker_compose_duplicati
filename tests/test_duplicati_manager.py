import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "duplicati_manager", Path(__file__).resolve().parents[1] / "tools/duplicati_manager.py"
)
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)

MOUNTS = {
    "/data": ("/srv/duplicati/state", "eaa5504b-5c2a-42c1-92c8-3f5c55c54454", "/docker-data"),
    "/backup-repositories": ("/srv/duplicati/backups", "9604b754-b0da-40b7-99b2-8037bb0da367", "/internal-backup"),
}


def configuration():
    return {
        "name": guard.PROJECT,
        "services": {
            "duplicati": {
                "restart": "no",
                "volumes": [
                    {"type": "bind", "source": source, "target": target}
                    for target, (source, _, _) in MOUNTS.items()
                ],
            }
        },
    }


def compose_environment(mounts=MOUNTS):
    settings = {}
    for target, (uuid_key, root_key) in guard.MOUNT_SETTINGS.items():
        _, uuid, fsroot = mounts[target]
        settings[uuid_key] = uuid
        settings[root_key] = fsroot
    return "\n".join(f"{key}={value}" for key, value in settings.items())


class ConfigurationTests(unittest.TestCase):
    def test_legacy_config_is_not_used_when_manager_config_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "configs").mkdir()
            (root / "configs/guard.json").write_text(json.dumps({
                "project": "legacy", "settings_key": "/etc/old.key",
            }))
            with patch.object(guard, "ROOT", root):
                with self.assertRaisesRegex(guard.GuardError, "Cannot read manager configuration"):
                    guard.load_manager_configuration()

    def test_guard_configuration_selects_project_and_key_independently_of_compose(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "configs").mkdir()
            path = root / "configs/manager.json"
            path.write_text(json.dumps({"project": "backup", "settings_key": "/etc/backup.key"}))
            path.chmod(0o600)
            metadata = path.lstat()
            with patch.object(guard, "ROOT", root), patch.object(guard, "PROJECT", "duplicati-poc"), \
                    patch.object(guard, "KEY", Path("/etc/old.key")), \
                    patch.object(Path, "lstat", return_value=type("Metadata", (), {
                        "st_mode": metadata.st_mode, "st_uid": 0, "st_nlink": 1,
                    })()):
                guard.load_manager_configuration()
                self.assertEqual(guard.PROJECT, "backup")
                self.assertEqual(guard.KEY, Path("/etc/backup.key"))
                with patch.object(guard, "run", side_effect=["id\n", ""]) as run:
                    guard.stop_containers()
                self.assertIn("label=com.docker.compose.project=backup", run.call_args_list[0].args[0])

    def test_guard_configuration_rejects_invalid_project_and_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "configs").mkdir()
            path = root / "configs/manager.json"
            for project, key in (("bad/project", "/etc/key"), ("backup", "../key")):
                path.write_text(json.dumps({"project": project, "settings_key": key}))
                path.chmod(0o600)
                metadata = path.lstat()
                with patch.object(guard, "ROOT", root), patch.object(Path, "lstat",
                        return_value=type("Metadata", (), {"st_mode": metadata.st_mode,
                                                           "st_uid": 0, "st_nlink": 1})()):
                    with self.assertRaises(guard.GuardError):
                        guard.load_manager_configuration()

    def test_derives_bind_paths_and_storage_identities(self):
        with patch.object(guard, "run", side_effect=[json.dumps(configuration()), compose_environment()]):
            self.assertEqual(guard.check_configuration(), MOUNTS)

    def test_rejects_invalid_binds_and_overlapping_mount(self):
        for change in ("relative", "non_bind", "overlap", "restart"):
            with self.subTest(change=change):
                config = configuration()
                service = config["services"]["duplicati"]
                if change == "relative":
                    service["volumes"][0]["source"] = "relative"
                elif change == "non_bind":
                    service["volumes"][0]["type"] = "volume"
                elif change == "overlap":
                    service["volumes"].append({"type": "bind", "target": "/data/nested"})
                else:
                    service["restart"] = "always"
                with patch.object(guard, "run", side_effect=[json.dumps(config), compose_environment()]):
                    with self.assertRaises(guard.GuardError):
                        guard.check_configuration()

    def test_rejects_missing_or_invalid_storage_identity(self):
        valid = compose_environment()
        for bad in (
            "",
            valid.replace("eaa5504b-5c2a-42c1-92c8-3f5c55c54454", "not-a-uuid"),
            valid.replace("/docker-data", "relative"),
            valid.replace("/docker-data", "/some/../other"),
            valid + "\nDUPLICATI_DATA_FILESYSTEM_UUID=duplicate",
        ):
            with self.subTest(environment=bad):
                with patch.object(guard, "run", side_effect=[json.dumps(configuration()), bad]):
                    with self.assertRaises(guard.GuardError):
                        guard.check_configuration()

    def test_project_mismatch_is_rejected(self):
        config = configuration()
        config["name"] = "other-project"
        with patch.object(guard, "run", side_effect=[json.dumps(config), compose_environment()]):
            with self.assertRaisesRegex(guard.GuardError, "project"):
                guard.check_configuration()

    def test_configured_uuid_controls_mount_check(self):
        config = configuration()
        environment = compose_environment().replace(
            MOUNTS["/data"][1], "00000000-0000-0000-0000-000000000001"
        )
        actual = json.dumps({"filesystems": [{
            "source": "/dev/test[/docker-data]", "fstype": "btrfs",
            "uuid": MOUNTS["/data"][1], "fsroot": MOUNTS["/data"][2],
        }]})
        with patch.object(guard, "run", side_effect=[json.dumps(config), environment, actual]):
            with patch.object(Path, "is_dir", return_value=True):
                mounts = guard.check_configuration()
                with self.assertRaises(guard.GuardError):
                    guard.check_mounts(mounts)


class MountTests(unittest.TestCase):
    def test_mount_identities_and_failure(self):
        expected = list(MOUNTS.values())
        outputs = []
        for _, uuid, fsroot in expected:
            outputs.extend([
                json.dumps({"filesystems": [{
                    "source": f"/dev/test[{fsroot}]", "fstype": "btrfs",
                    "uuid": uuid, "fsroot": fsroot,
                }]}),
                uuid,
            ])
        with patch.object(Path, "is_dir", return_value=True), patch.object(Path, "is_block_device", return_value=True), patch.object(guard, "run", side_effect=outputs):
            guard.check_mounts(MOUNTS)

        for bad in (
            json.dumps({"filesystems": [{"fstype": "btrfs", "uuid": "wrong", "fsroot": expected[0][2]}]}),
            json.dumps({"filesystems": [{"fstype": "ext4", "uuid": expected[0][1], "fsroot": expected[0][2]}]}),
            json.dumps({"filesystems": [{"fstype": "btrfs", "uuid": expected[0][1], "fsroot": "/wrong"}]}),
            json.dumps({"filesystems": []}),
        ):
            with self.subTest(bad=bad), patch.object(Path, "is_dir", return_value=True):
                with patch.object(guard, "run", return_value=bad), self.assertRaises(guard.GuardError):
                    guard.check_mounts(MOUNTS)

    def test_missing_directory_fails(self):
        with patch.object(Path, "is_dir", return_value=False), self.assertRaises(guard.GuardError):
            guard.check_mounts(MOUNTS)

    def test_missing_or_unreadable_backing_device_fails(self):
        _, uuid, fsroot = next(iter(MOUNTS.values()))
        mount = json.dumps({"filesystems": [{
            "source": f"/dev/test[{fsroot}]", "fstype": "btrfs",
            "uuid": uuid, "fsroot": fsroot,
        }]})
        with patch.object(Path, "is_dir", return_value=True):
            with patch.object(Path, "is_block_device", return_value=False):
                with patch.object(guard, "run", return_value=mount), self.assertRaises(guard.GuardError):
                    guard.check_mounts(MOUNTS)
            with patch.object(Path, "is_block_device", return_value=True):
                with patch.object(guard, "run", side_effect=[mount, guard.GuardError("device unavailable")]):
                    with self.assertRaises(guard.GuardError):
                        guard.check_mounts(MOUNTS)
                with patch.object(guard, "run", side_effect=[mount, "wrong-uuid"]):
                    with self.assertRaises(guard.GuardError):
                        guard.check_mounts(MOUNTS)


class ContainerTests(unittest.TestCase):
    def test_selected_settings_key_must_be_private_and_nonempty(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "key"
            key.write_text("test-key\n")
            key.chmod(0o600)
            parent_stat = type("Metadata", (), {"st_mode": 0o40755, "st_uid": 0})()
            real_fstat = os.fstat

            def fstat(fd):
                result = real_fstat(fd)
                return type("Metadata", (), {"st_mode": result.st_mode, "st_uid": 0,
                                              "st_nlink": result.st_nlink})()

            with patch.object(guard, "KEY", key), patch.object(Path, "stat", return_value=parent_stat), \
                    patch.object(guard.os, "fstat", side_effect=fstat):
                self.assertEqual(guard.read_settings_key(), "test-key")
                key.chmod(0o644)
                with self.assertRaisesRegex(guard.GuardError, "private"):
                    guard.read_settings_key()

    def test_running_container_must_match_binds_and_restart_policy(self):
        mounts = [
            {"Type": "bind", "Source": source, "Destination": target}
            for target, (source, _, _) in MOUNTS.items()
        ]
        with patch.object(guard, "run", side_effect=[json.dumps(mounts), "no\n"]):
            guard.check_containers(["container"], MOUNTS)
        mounts[0]["Source"] = "/wrong"
        with patch.object(guard, "run", return_value=json.dumps(mounts)):
            with self.assertRaises(guard.GuardError):
                guard.check_containers(["container"], MOUNTS)
        with patch.object(guard, "run", side_effect=[json.dumps([
            {"Type": "bind", "Source": source, "Destination": target}
            for target, (source, _, _) in MOUNTS.items()
        ]), "always\n"]):
            with self.assertRaises(guard.GuardError):
                guard.check_containers(["container"], MOUNTS)

    def test_failed_monitor_and_start_stop_container(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "guard.lock"
            for action, failed_call in (("monitor", "validate"), ("start", "start")):
                with self.subTest(action=action), patch.object(guard, "LOCK", lock):
                    with patch.object(guard.os, "fstat") as fstat:
                        fstat.return_value.st_uid = 0
                        fstat.return_value.st_mode = 0o100600
                        with patch.object(guard, failed_call, side_effect=guard.GuardError("failed")):
                            with patch.object(guard, "stop_containers") as stop:
                                with self.assertRaises(guard.GuardError):
                                    guard.locked_run(action)
                                stop.assert_called_once_with()

    def test_start_rechecks_and_requires_running_container(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "key"
            key.write_text("test-key\n", encoding="utf-8")
            with patch.object(guard, "read_settings_key", return_value="test-key"), patch.object(guard, "validate") as validate:
                with patch.object(guard, "run") as run, patch.object(guard, "running_containers", return_value=[]):
                    with self.assertRaises(guard.GuardError):
                        guard.start()
                    self.assertEqual(validate.call_count, 2)
                    self.assertEqual(run.call_args.kwargs["env"]["DUPLICATI_SETTINGS_ENCRYPTION_KEY"], "test-key")

    def test_emergency_stop_attempts_container_even_if_systemctl_fails(self):
        with patch.object(guard, "run", side_effect=guard.GuardError("systemctl unavailable")):
            with patch.object(guard, "stop_containers") as stop:
                with self.assertRaises(guard.GuardError):
                    guard.emergency_stop()
                stop.assert_called_once_with()

    def test_emergency_stop_targets_guard_service(self):
        with patch.object(guard, "run") as run, patch.object(guard, "stop_containers"):
            guard.emergency_stop()
        run.assert_called_once_with(["systemctl", "--no-block", "stop", "duplicati.service"])

    def test_stop_targets_only_selected_running_containers(self):
        with patch.object(guard, "run", side_effect=["abc123\n", ""]) as run:
            guard.stop_containers()
        self.assertIn(f"label=com.docker.compose.project={guard.PROJECT}", run.call_args_list[0].args[0])
        self.assertEqual(run.call_args_list[1].args[0], ["docker", "stop", "--time", "10", "abc123"])

    def test_start_validates_before_and_after_compose_up(self):
        mounts = [
            {"Type": "bind", "Source": source, "Destination": target}
            for target, (source, _, _) in MOUNTS.items()
        ]
        identities = {
            source: (uuid, fsroot, f"/dev/test{index}")
            for index, (source, uuid, fsroot) in enumerate(MOUNTS.values())
        }
        state = {"started": False, "bad_mount": False, "up_calls": 0}

        def fake_run(args, **_kwargs):
            if args[0] == "findmnt":
                source = args[args.index("--target") + 1]
                uuid, fsroot, device = identities[source]
                return json.dumps({"filesystems": [{
                    "source": f"{device}[{fsroot}]", "fstype": "btrfs",
                    "uuid": "wrong" if state["bad_mount"] else uuid, "fsroot": fsroot,
                }]})
            if args[0] == "blkid":
                return next(uuid for uuid, _, device in identities.values() if device == args[-1])
            if args[:2] == ["docker", "compose"] and "--environment" in args:
                return compose_environment()
            if args[:2] == ["docker", "compose"] and "config" in args:
                return json.dumps(configuration())
            if args[:2] == ["docker", "compose"] and "up" in args:
                state["started"] = True
                state["up_calls"] += 1
                return ""
            if args[:2] == ["docker", "ps"]:
                return "container\n" if state["started"] else ""
            if args[:2] == ["docker", "inspect"]:
                return json.dumps(mounts) if "{{json .Mounts}}" in args else "no\n"
            raise AssertionError(f"Unexpected command: {args}")

        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "key"
            key.write_text("test-key\n", encoding="utf-8")
            with patch.object(guard, "read_settings_key", return_value="test-key"), patch.object(Path, "is_dir", return_value=True):
                with patch.object(Path, "is_block_device", return_value=True), patch.object(guard, "run", side_effect=fake_run):
                    guard.start()
                    self.assertEqual(state["up_calls"], 1)
                    state["bad_mount"] = True
                    with self.assertRaises(guard.GuardError):
                        guard.start()
                    self.assertEqual(state["up_calls"], 1)


class InstallerTests(unittest.TestCase):
    def test_install_snapshot_without_enabling_and_refuse_overwrite(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            for subdir in ("tools", "configs"):
                (checkout / subdir).mkdir(parents=True)
            for relative in (
                "compose.yaml", "configs/compose.env",
                "configs/duplicati.service", "configs/duplicati-monitor.service",
                "configs/duplicati-monitor.timer", "configs/duplicati-emergency.service",
            ):
                shutil.copyfile(project / relative, checkout / relative)
            for path in (project / "tools").glob("*.py"):
                shutil.copyfile(path, checkout / "tools" / path.name)
            shutil.copyfile(project / "configs/manager.json.example", checkout / "configs/manager.json")
            destination = root / "installed"
            config_root = destination
            tool_dir = root / "installed-tools"
            state_root = root / "state-root"
            unit_dir = root / "units"
            unit_dir.mkdir()
            source = (project / "tools/install-systemd.sh").read_text(encoding="utf-8")
            self.assertIn(f"destination={guard.ROOT}", source)
            source = source.replace(f"destination={guard.ROOT}", f"destination={destination}")
            source = source.replace("config_root=/etc/duplicati-backup", f"config_root={config_root}")
            source = source.replace("tool_dir=/usr/local/lib/duplicati-backup", f"tool_dir={tool_dir}")
            source = source.replace("state_root=/var/lib/duplicati-backup", f"state_root={state_root}")
            source = source.replace("unit_dir=/etc/systemd/system", f"unit_dir={unit_dir}")
            installer = checkout / "tools/install-systemd.sh"
            installer.write_text(source, encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            for name, content in (
                ("id", "#!/bin/sh\nprintf '0\\n'\n"),
                ("systemctl", "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$TEST_SYSTEMCTL_LOG\"\n"),
            ):
                path = bin_dir / name
                path.write_text(content, encoding="utf-8")
                path.chmod(0o755)
            log = root / "systemctl.log"
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TEST_SYSTEMCTL_LOG": str(log)}
            result = subprocess.run(["sh", str(installer)], env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(log.read_text(encoding="utf-8"), "daemon-reload\n")
            self.assertEqual((destination / "compose.yaml").read_bytes(), (project / "compose.yaml").read_bytes())
            self.assertEqual((destination / "configs/compose.env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((destination / "configs/manager.json").stat().st_mode & 0o777, 0o600)
            self.assertFalse((destination / "guard").exists())
            self.assertTrue((tool_dir / "duplicati_manager.py").is_file())
            self.assertFalse((tool_dir / "duplicati_guard.py").exists())
            self.assertTrue((tool_dir / "rotation_manual.py").is_file())
            self.assertEqual(len(list(unit_dir.iterdir())), 4)
            for name in ("duplicati.service", "duplicati-monitor.service", "duplicati-emergency.service"):
                self.assertIn("/usr/local/lib/duplicati-backup/duplicati_manager.py",
                              (unit_dir / name).read_text(encoding="utf-8"))
            second = subprocess.run(["sh", str(installer)], env=env, text=True, capture_output=True)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("Refusing to overwrite", second.stderr)


if __name__ == "__main__":
    unittest.main()
