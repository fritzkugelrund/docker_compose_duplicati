import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "duplicati_rotation_api",
    Path(__file__).resolve().parents[1] / "tools/duplicati_rotation_api.py",
)
api = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(api)


class RotationAPITests(unittest.TestCase):
    def test_status_requires_exact_idle_fields(self):
        self.assertEqual(api.parse_status({
            "ProgramState": "Running", "ActiveTask": None, "SchedulerQueueIds": [],
        }), ("Running", True))
        for value in (
            {}, {"ProgramState": "Running", "ActiveTask": None},
            {"ProgramState": "Unknown", "ActiveTask": None, "SchedulerQueueIds": []},
            {"ProgramState": "Running", "ActiveTask": 1, "SchedulerQueueIds": []},
            {"ProgramState": "Running", "ActiveTask": None, "SchedulerQueueIds": None},
        ):
            with self.subTest(value=value), self.assertRaises(api.RotationAPIError):
                api.parse_status(value)

    def test_invalid_urls_mapping_and_unowned_resume_are_rejected(self):
        for url in ("http://example.test", "https://[", "https://u:p@example.test",
                    "https://example.test/path", "https://example.test:bad"):
            with self.subTest(url=url), self.assertRaises(api.RotationAPIError):
                api.DuplicatiAPI(url, "/unused")
        for address in ("example.test", "127.0.0.1:8200", ""):
            with self.subTest(address=address), self.assertRaises(api.RotationAPIError):
                api.DuplicatiAPI("https://example.test", "/unused", connect_ip=address)
        client = api.DuplicatiAPI("https://example.test", "/unused")
        with self.assertRaises(api.RotationAPIError):
            client.resume()

    def test_insecure_credential_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            store = api.CredentialStore(Path(directory) / "credentials.json")
            with patch.object(api, "ROOT_UID", os.getuid()), self.assertRaises(api.RotationAPIError):
                with store.locked():
                    pass

    def test_cookie_suffix_matches_explicit_or_missing_host_port(self):
        self.assertEqual(api.DuplicatiAPI("https://example.test", "/unused").cookie_name, "RefreshToken_0")
        self.assertEqual(api.DuplicatiAPI("https://example.test:8200", "/unused").cookie_name, "RefreshToken_8200")


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed for the HTTPS test")
class RotationHTTPSIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.certificate = Path(cls.temp.name) / "cert.pem"
        key = Path(cls.temp.name) / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=backup.test", "-addext", "subjectAltName=DNS:backup.test",
             "-keyout", str(key), "-out", str(cls.certificate)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )

        class Handler(http.server.BaseHTTPRequestHandler):
            state = "Running"
            active = None
            queue = []
            posts = []
            refreshes = 0
            login_count = 0
            token = "refresh.0"
            nonce = "nonce+/0="
            redirect = False
            invalid_refresh = False
            queue_after_pause = False
            fail_pause_response = False
            hosts = []
            sni = []

            def log_message(self, format, *args):
                pass

            def send_auth(self):
                body = json.dumps({
                    "AccessToken": "access-token",
                    "RefreshNonce": type(self).nonce,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                cookie = f"RefreshToken_{self.server.server_port}"
                self.send_header("Set-Cookie", f"{cookie}=; Max-Age=0; Domain=backup.test")
                if not self.invalid_refresh:
                    self.send_header("Set-Cookie", f"{cookie}={type(self).token}; Path=/api/v1/auth/refresh; HttpOnly")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                type(self).hosts.append(self.headers.get("Host"))
                if self.headers.get("Authorization") != "Bearer access-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.redirect:
                    self.send_response(302)
                    self.send_header("Location", "https://example.invalid/")
                    self.end_headers()
                    return
                body = json.dumps({
                    "ProgramState": self.state, "ActiveTask": self.active,
                    "SchedulerQueueIds": self.queue,
                }).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                type(self).hosts.append(self.headers.get("Host"))
                if self.path == "/api/v1/auth/login":
                    payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if payload != {"Password": "synthetic-password", "RememberMe": True}:
                        self.send_response(401)
                        self.end_headers()
                        return
                    type(self).login_count += 1
                    type(self).token = f"refresh.login{self.login_count}"
                    type(self).nonce = f"nonce+/{self.login_count}="
                    self.send_auth()
                    return
                if self.path == "/api/v1/auth/refresh":
                    payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    expected = f"RefreshToken_{self.server.server_port}={self.token}"
                    if self.headers.get("Cookie") != expected or payload != {"Nonce": self.nonce}:
                        self.send_response(401)
                        self.end_headers()
                        return
                    type(self).refreshes += 1
                    type(self).token = f"refresh.{self.refreshes}"
                    type(self).nonce = f"nonce+/{self.refreshes}="
                    self.send_auth()
                    return
                if self.headers.get("Authorization") != "Bearer access-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                type(self).posts.append(self.path)
                if self.path.endswith("/pause"):
                    type(self).state = "Paused"
                    if self.queue_after_pause:
                        type(self).queue = [1]
                    if self.fail_pause_response:
                        self.send_response(500)
                        self.end_headers()
                        return
                elif self.path.endswith("/resume"):
                    type(self).state = "Running"
                self.send_response(200)
                self.end_headers()

        cls.handler = Handler
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.certificate, key)
        context.set_servername_callback(lambda sock, name, ctx: Handler.sni.append(name))
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.url = f"https://backup.test:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()
        cls.temp.cleanup()

    def setUp(self):
        self.handler.state = "Running"
        self.handler.active = None
        self.handler.queue = []
        self.handler.posts = []
        self.handler.refreshes = 0
        self.handler.login_count = 0
        self.handler.token = "refresh.0"
        self.handler.nonce = "nonce+/0="
        self.handler.redirect = False
        self.handler.invalid_refresh = False
        self.handler.queue_after_pause = False
        self.handler.fail_pause_response = False
        self.handler.hosts = []
        self.handler.sni = []
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "credentials.json"
        owner = patch.object(api, "ROOT_UID", os.getuid())
        owner.start()
        self.addCleanup(owner.stop)
        self.client = api.DuplicatiAPI(
            self.url, self.path, self.certificate, connect_ip="127.0.0.1",
        )

    def login(self):
        self.client.login("synthetic-password")

    def test_mapped_https_login_refresh_and_persistent_rotation(self):
        self.login()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("synthetic-password", self.path.read_text())
        self.assertEqual(self.client.status(), ("Running", True))
        second = api.DuplicatiAPI(self.url, self.path, self.certificate, connect_ip="127.0.0.1")
        self.assertEqual(second.status(), ("Running", True))
        stored = json.loads(self.path.read_text())
        self.assertEqual((stored["refresh_token"], stored["nonce"]), ("refresh.2", "nonce+/2="))
        self.assertFalse(Path(str(self.path) + ".pending").exists())
        self.assertTrue(all(host == f"backup.test:{self.server.server_port}" for host in self.handler.hosts))
        self.assertTrue(all(name == "backup.test" for name in self.handler.sni))

    def test_verified_https_pause_recheck_and_resume(self):
        self.login()
        self.client.pause_idle()
        self.client.verify_paused_idle()
        self.client.resume()
        self.assertEqual(self.handler.posts, ["/api/v1/serverstate/pause", "/api/v1/serverstate/resume"])

    def test_busy_or_already_paused_never_triggers_pause(self):
        self.login()
        for state, active, queue in (
            ("Running", {"Item1": 1}, []), ("Running", None, [1]), ("Paused", None, []),
        ):
            self.handler.state, self.handler.active, self.handler.queue = state, active, queue
            with self.assertRaises(api.RotationAPIError):
                self.client.pause_idle()
        self.assertEqual(self.handler.posts, [])

    def test_rejects_untrusted_tls_wrong_hostname_and_redirects(self):
        for ca, host in ((None, "backup.test"), (self.certificate, "wrong.test")):
            client = api.DuplicatiAPI(
                f"https://{host}:{self.server.server_port}", self.path, ca, connect_ip="127.0.0.1",
            )
            with self.subTest(host=host, ca=ca), self.assertRaises(api.RotationAPIError):
                client.login("synthetic-password")
        self.assertEqual(self.handler.login_count, 0)
        self.login()
        self.handler.redirect = True
        with self.assertRaisesRegex(api.RotationAPIError, "HTTP 302"):
            self.client.status()

    def test_work_queued_during_pause_is_not_treated_as_idle(self):
        self.login()
        self.handler.queue_after_pause = True
        with self.assertRaisesRegex(api.RotationAPIError, "investigate"):
            self.client.pause_idle()
        self.assertTrue(self.client.paused_by_us)
        with self.assertRaises(api.RotationAPIError):
            self.client.verify_paused_idle()
        self.assertEqual(self.handler.posts, ["/api/v1/serverstate/pause"])

    def test_ambiguous_pause_failure_is_reported_without_retry_or_resume(self):
        self.login()
        self.handler.fail_pause_response = True
        with self.assertRaisesRegex(api.RotationAPIError, "may be paused, investigate"):
            self.client.pause_idle()
        self.assertEqual(self.handler.state, "Paused")
        self.assertEqual(self.handler.posts, ["/api/v1/serverstate/pause"])
        self.assertFalse(self.client.paused_by_us)

    def test_uncertain_refresh_is_not_retried_and_can_be_reenrolled(self):
        self.login()
        self.handler.invalid_refresh = True
        with self.assertRaisesRegex(api.RotationAPIError, r"browser login is separate.*login --replace"):
            self.client.status()
        self.assertEqual(self.handler.refreshes, 1)
        self.assertTrue(Path(str(self.path) + ".pending").exists())
        with self.assertRaisesRegex(api.RotationAPIError, "interactive login"):
            self.client.status()
        self.assertEqual(self.handler.refreshes, 1)
        self.handler.invalid_refresh = False
        with self.assertRaisesRegex(api.RotationAPIError, "explicit replacement"):
            self.client.login("synthetic-password")
        self.client.login("synthetic-password", replace=True)
        self.assertFalse(Path(str(self.path) + ".pending").exists())
        self.assertEqual(self.client.status(), ("Running", True))

    def test_failed_credential_write_does_not_replay_consumed_token(self):
        self.login()
        write = self.client.store.write
        writes = []

        def fail_replacement(directory, data):
            writes.append(data["status"])
            if data["status"] == "ready":
                raise api.RotationAPIError("simulated write failure")
            return write(directory, data)

        with patch.object(self.client.store, "write", side_effect=fail_replacement):
            with self.assertRaisesRegex(api.RotationAPIError, "simulated write failure"):
                self.client.status()
        self.assertEqual(writes, ["pending", "ready"])
        self.assertEqual(self.handler.refreshes, 1)
        with self.assertRaisesRegex(api.RotationAPIError, "interactive login"):
            self.client.status()
        self.assertEqual(self.handler.refreshes, 1)

    def test_pending_marker_blocks_even_if_credentials_look_ready(self):
        self.login()
        Path(str(self.path) + ".pending").touch()
        with self.assertRaisesRegex(api.RotationAPIError, "interactive login"):
            self.client.status()
        self.assertEqual(self.handler.refreshes, 0)

    def test_origin_and_private_file_checks_fail_before_refresh(self):
        self.login()
        other = api.DuplicatiAPI(
            f"https://wrong.test:{self.server.server_port}", self.path,
            self.certificate, connect_ip="127.0.0.1",
        )
        with self.assertRaisesRegex(api.RotationAPIError, "origin"):
            other.status()
        self.path.chmod(0o644)
        with self.assertRaises(api.RotationAPIError):
            self.client.status()
        self.assertEqual(self.handler.refreshes, 0)

    def test_symlinked_credentials_are_not_read_or_replaced(self):
        self.login()
        other = self.path.with_name("other.json")
        self.path.rename(other)
        self.path.symlink_to(other)
        with self.assertRaises(api.RotationAPIError):
            self.client.status()
        with self.assertRaises(api.RotationAPIError):
            self.client.login("synthetic-password", replace=True)
        self.assertEqual(self.handler.refreshes, 0)
        self.assertEqual(self.handler.login_count, 1)

    def test_insecure_ca_file_is_rejected(self):
        insecure = Path(self.directory.name) / "insecure-ca.pem"
        shutil.copyfile(self.certificate, insecure)
        insecure.chmod(0o666)
        with self.assertRaisesRegex(api.RotationAPIError, "CA file"):
            api.DuplicatiAPI(self.url, self.path, insecure, connect_ip="127.0.0.1")
        insecure.chmod(0o600)
        insecure.write_text("")
        with self.assertRaisesRegex(api.RotationAPIError, "CA file is empty"):
            api.DuplicatiAPI(self.url, self.path, insecure, connect_ip="127.0.0.1")
        fifo = Path(self.directory.name) / "ca.fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(api.RotationAPIError, "CA file"):
            api.DuplicatiAPI(self.url, self.path, fifo, connect_ip="127.0.0.1")

    def test_concurrent_clients_serialize_refresh_rotation(self):
        self.login()
        barrier = threading.Barrier(3)
        results = []
        errors = []

        def run():
            try:
                client = api.DuplicatiAPI(self.url, self.path, self.certificate, connect_ip="127.0.0.1")
                barrier.wait()
                results.append(client.status())
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(results, [("Running", True), ("Running", True)])
        self.assertEqual(self.handler.refreshes, 2)


if __name__ == "__main__":
    unittest.main()
