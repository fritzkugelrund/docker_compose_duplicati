#!/usr/bin/env python3
"""Verified Duplicati API access for the unfinished rotation service."""

import argparse
from contextlib import contextmanager
import fcntl
import functools
import getpass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import sys
from urllib import error, parse, request


ROOT_UID = 0
MAX_RESPONSE = 1024 * 1024
MAX_CREDENTIALS = 65536
LOGIN_REQUIRED = ("interactive login with the rotation API client is required "
                  "(browser login is separate); run duplicati_rotation_api.py login --replace")


class RotationAPIError(Exception):
    pass


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MappedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, *, connect_ip, **kwargs):
        super().__init__(host, **kwargs)
        # Keep HTTPSConnection's TLS and Host handling; change only TCP routing.
        self._create_connection = lambda address, timeout, source_address: socket.create_connection(
            (connect_ip, address[1]), timeout, source_address
        )


class MappedHTTPSHandler(request.HTTPSHandler):
    def __init__(self, context, connect_ip):
        super().__init__(context=context)
        self.connect_ip = connect_ip

    def https_open(self, req):
        connection = functools.partial(MappedHTTPSConnection, connect_ip=self.connect_ip)
        return self.do_open(connection, req, context=self._context)


def _private(metadata, kind):
    if (metadata.st_uid != ROOT_UID or stat.S_IMODE(metadata.st_mode) & 0o077
            or (kind == "file" and (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1))
            or (kind == "directory" and not stat.S_ISDIR(metadata.st_mode))):
        raise RotationAPIError(f"Credential {kind} must be root-owned and private")


class CredentialStore:
    def __init__(self, path):
        self.path = Path(path).absolute()
        if not self.path.name:
            raise RotationAPIError("Invalid credential file path")

    @contextmanager
    def locked(self):
        try:
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise RotationAPIError(f"Cannot open credential directory: {exc}") from exc
        try:
            _private(os.fstat(directory), "directory")
            try:
                lock = os.open(
                    self.path.name + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600, dir_fd=directory,
                )
            except OSError as exc:
                raise RotationAPIError(f"Cannot open credential lock: {exc}") from exc
            try:
                _private(os.fstat(lock), "file")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                except OSError as exc:
                    raise RotationAPIError(f"Cannot lock credentials: {exc}") from exc
                yield directory
            finally:
                os.close(lock)
        finally:
            os.close(directory)

    def read(self, directory):
        try:
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                _private(os.fstat(stream.fileno()), "file")
                content = stream.read(MAX_CREDENTIALS + 1)
        except OSError as exc:
            raise RotationAPIError(f"Cannot read credentials: {exc}") from exc
        if len(content) > MAX_CREDENTIALS:
            raise RotationAPIError("Credential file is too large")
        try:
            data = json.loads(content)
        except (ValueError, UnicodeError) as exc:
            raise RotationAPIError("Invalid credential file") from exc
        if not isinstance(data, dict):
            raise RotationAPIError("Invalid credential file")
        return data

    def write(self, directory, data):
        content = json.dumps(data, separators=(",", ":")).encode("utf-8")
        if len(content) > MAX_CREDENTIALS:
            raise RotationAPIError("Credential file is too large")
        temporary = "." + self.path.name + "." + secrets.token_hex(16) + ".tmp"
        created = False
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            created = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            created = False
            os.fsync(directory)
        except OSError as exc:
            raise RotationAPIError(f"Cannot persist credentials: {exc}") from exc
        finally:
            if created:
                os.unlink(temporary, dir_fd=directory)

    def pending(self, directory):
        try:
            os.stat(self.path.name + ".pending", dir_fd=directory, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise RotationAPIError(f"Cannot inspect refresh state: {exc}") from exc

    def mark_pending(self, directory):
        try:
            fd = os.open(self.path.name + ".pending",
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as stream:
                os.fsync(stream.fileno())
            os.fsync(directory)
        except OSError as exc:
            raise RotationAPIError(f"Cannot persist refresh marker: {exc}") from exc

    def clear_pending(self, directory):
        try:
            os.unlink(self.path.name + ".pending", dir_fd=directory)
            os.fsync(directory)
        except OSError as exc:
            raise RotationAPIError(f"Cannot clear refresh marker: {exc}") from exc


def parse_status(value):
    if not isinstance(value, dict):
        raise RotationAPIError("Invalid Duplicati status response")
    try:
        state = value["ProgramState"]
        active = value["ActiveTask"]
        queued = value["SchedulerQueueIds"]
    except KeyError as exc:
        raise RotationAPIError("Incomplete Duplicati status response") from exc
    if state not in ("Running", "Paused") or not isinstance(queued, list):
        raise RotationAPIError("Invalid Duplicati status response")
    if active is not None and not isinstance(active, dict):
        raise RotationAPIError("Invalid Duplicati active task")
    return state, active is None and not queued


def _valid_token(value):
    return isinstance(value, str) and len(value) <= 16384 and re.fullmatch(r"[A-Za-z0-9._~-]+", value)


def _valid_nonce(value):
    return value is None or (
        isinstance(value, str) and len(value) <= 16384
        and re.fullmatch(r"[A-Za-z0-9+/=_-]+", value)
    )


def _tls_context(ca_file):
    if ca_file is None:
        return ssl.create_default_context()
    try:
        fd = os.open(ca_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != ROOT_UID
                    or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) & 0o022):
                raise RotationAPIError("CA file must be root-owned and not group/world writable")
            certificate = stream.read(MAX_RESPONSE + 1)
        if len(certificate) > MAX_RESPONSE:
            raise RotationAPIError("CA file is too large")
        if not certificate.strip():
            raise RotationAPIError("CA file is empty")
        return ssl.create_default_context(cadata=certificate.decode("ascii"))
    except (OSError, ssl.SSLError, UnicodeError) as exc:
        raise RotationAPIError(f"Cannot load trusted CA: {exc}") from exc


class DuplicatiAPI:
    def __init__(self, base_url, credentials_file, ca_file=None, timeout=10, connect_ip=None):
        try:
            parsed = parse.urlsplit(base_url)
            valid_port = parsed.port is None or 0 < parsed.port <= 65535
        except ValueError as exc:
            raise RotationAPIError("Invalid Duplicati API URL") from exc
        if (parsed.scheme != "https" or not parsed.hostname or not valid_port
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise RotationAPIError("Duplicati API URL must be an HTTPS origin without credentials or path")
        if connect_ip is not None:
            try:
                connect_ip = str(ipaddress.ip_address(connect_ip))
            except ValueError as exc:
                raise RotationAPIError("Connection address must be a literal IP address") from exc
        self.base_url = base_url.rstrip("/")
        self.cookie_name = f"RefreshToken_{parsed.port if parsed.port is not None else 0}"
        self.store = CredentialStore(credentials_file)
        self.timeout = timeout
        context = _tls_context(ca_file)
        handler = (MappedHTTPSHandler(context, connect_ip) if connect_ip
                   else request.HTTPSHandler(context=context))
        self.opener = request.build_opener(request.ProxyHandler({}), handler, NoRedirect())
        self.paused_by_us = False

    def _send(self, method, endpoint, data=None, headers=None):
        req = request.Request(
            self.base_url + "/api/v1/" + endpoint, data=data,
            headers={"Accept": "application/json", **(headers or {})}, method=method,
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                body = response.read(MAX_RESPONSE + 1)
                response_headers = response.headers
        except error.HTTPError as exc:
            exc.close()
            raise RotationAPIError(f"Duplicati API returned HTTP {exc.code}") from exc
        except (error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
            raise RotationAPIError(f"Duplicati API request failed: {exc}") from exc
        if len(body) > MAX_RESPONSE:
            raise RotationAPIError("Duplicati API response is too large")
        return body, response_headers

    def _auth(self, endpoint, payload, headers=None):
        body, response_headers = self._send(
            "POST", endpoint, json.dumps(payload).encode("utf-8"),
            {"Content-Type": "application/json", **(headers or {})},
        )
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise RotationAPIError("Invalid Duplicati authentication response") from exc
        if not isinstance(data, dict) or "RefreshNonce" not in data:
            raise RotationAPIError("Incomplete Duplicati authentication response")
        cookies = []
        for header in response_headers.get_all("Set-Cookie", []):
            name, sep, value = header.split(";", 1)[0].strip().partition("=")
            if sep and name == self.cookie_name and value:
                cookies.append(value)
        access = data.get("AccessToken")
        nonce = data["RefreshNonce"]
        if len(cookies) != 1 or not _valid_token(cookies[0]) or not _valid_token(access) or not _valid_nonce(nonce):
            raise RotationAPIError("Invalid Duplicati authentication response")
        return access, cookies[0], nonce

    def login(self, password, replace=False):
        if not isinstance(password, str) or not password:
            raise RotationAPIError("Duplicati password is required")
        with self.store.locked() as directory:
            try:
                metadata = os.stat(self.store.path.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                metadata = None
            except OSError as exc:
                raise RotationAPIError(f"Cannot inspect credentials: {exc}") from exc
            if metadata is not None:
                _private(metadata, "file")
                if not replace:
                    raise RotationAPIError("Credentials already exist; use explicit replacement")
                existing = self.store.read(directory)
                if existing.get("origin") != self.base_url or existing.get("status") not in ("ready", "pending"):
                    raise RotationAPIError("Existing credentials do not match this Duplicati origin")
            _, refresh, nonce = self._auth("auth/login", {"Password": password, "RememberMe": True})
            self.store.write(directory, {
                "status": "ready", "origin": self.base_url,
                "refresh_token": refresh, "nonce": nonce,
            })
            if self.store.pending(directory):
                self.store.clear_pending(directory)

    def _access_token(self):
        with self.store.locked() as directory:
            if self.store.pending(directory):
                raise RotationAPIError(f"Refresh state is uncertain; {LOGIN_REQUIRED}")
            data = self.store.read(directory)
            if data.get("origin") != self.base_url:
                raise RotationAPIError("Credential origin does not match the Duplicati API URL")
            if data.get("status") != "ready":
                raise RotationAPIError(f"Refresh state is uncertain; {LOGIN_REQUIRED}")
            refresh, nonce = data.get("refresh_token"), data.get("nonce")
            if not _valid_token(refresh) or "nonce" not in data or not _valid_nonce(nonce):
                raise RotationAPIError(f"Invalid stored refresh credentials; {LOGIN_REQUIRED}")
            self.store.mark_pending(directory)
            self.store.write(directory, {"status": "pending", "origin": self.base_url})
            try:
                access, refresh, nonce = self._auth(
                    "auth/refresh", {"Nonce": nonce},
                    {"Cookie": f"{self.cookie_name}={refresh}"},
                )
                self.store.write(directory, {
                    "status": "ready", "origin": self.base_url,
                    "refresh_token": refresh, "nonce": nonce,
                })
                self.store.clear_pending(directory)
            except RotationAPIError as exc:
                raise RotationAPIError(f"Refresh failed: {exc}; {LOGIN_REQUIRED}") from exc
            return access

    def _request(self, method, endpoint):
        token = self._access_token()
        body, _ = self._send(
            method, endpoint, data=b"" if method == "POST" else None,
            headers={"Authorization": "Bearer " + token},
        )
        return body

    def status(self):
        try:
            response = json.loads(self._request("GET", "serverstate"))
        except (ValueError, UnicodeError) as exc:
            raise RotationAPIError("Invalid Duplicati status JSON") from exc
        return parse_status(response)

    def pause_idle(self):
        state, idle = self.status()
        if state != "Running" or not idle:
            raise RotationAPIError("Duplicati is paused, busy, or has queued work")
        try:
            self._request("POST", "serverstate/pause")
        except RotationAPIError as exc:
            raise RotationAPIError(f"Pause failed: {exc}; Duplicati may be paused, investigate") from exc
        self.paused_by_us = True
        try:
            state, idle = self.status()
        except RotationAPIError as exc:
            raise RotationAPIError(f"Cannot verify pause: {exc}; Duplicati may be paused, investigate") from exc
        if state != "Paused" or not idle:
            raise RotationAPIError("Duplicati did not remain paused and idle; investigate before resuming")

    def verify_paused_idle(self):
        if not self.paused_by_us:
            raise RotationAPIError("This client did not establish the Duplicati pause")
        state, idle = self.status()
        if state != "Paused" or not idle:
            raise RotationAPIError("Duplicati is no longer paused and idle")

    def resume(self):
        if not self.paused_by_us:
            raise RotationAPIError("Refusing to resume a pause not established by this client")
        try:
            self._request("POST", "serverstate/resume")
            state, _ = self.status()
        except RotationAPIError as exc:
            raise RotationAPIError(f"Cannot verify resume: {exc}; investigate Duplicati state") from exc
        if state != "Running":
            raise RotationAPIError("Duplicati did not resume; investigate its state")
        self.paused_by_us = False


def main():
    parser = argparse.ArgumentParser(description="Manage authentication for the unfinished rotation client")
    parser.add_argument("command", choices=["login", "status"], help="log in interactively or check server status")
    parser.add_argument("--url", required=True, help="HTTPS origin matching the Duplicati certificate")
    parser.add_argument("--connect-ip", help="literal TCP destination IP, without changing HTTPS identity")
    parser.add_argument("--ca-file", required=True, help="trusted public CA certificate")
    parser.add_argument("--credentials", required=True, help="credential file in a root-owned private directory")
    parser.add_argument("--replace", action="store_true", help="replace existing credentials for the same origin")
    args = parser.parse_args()
    if args.replace and args.command != "login":
        parser.error("--replace is only valid for login")
    if os.geteuid() != 0:
        parser.exit(1, "ERROR: the client must be run as root\n")
    if args.command == "login" and not sys.stdin.isatty():
        parser.exit(1, "ERROR: login requires an interactive terminal\n")
    try:
        client = DuplicatiAPI(args.url, args.credentials, args.ca_file, connect_ip=args.connect_ip)
        if args.command == "login":
            password = getpass.getpass("Duplicati UI password: ")
            client.login(password, replace=args.replace)
            print("Refresh credentials saved. The rotation service is not yet implemented.")
        else:
            state, idle = client.status()
            print(json.dumps({"program_state": state, "idle": idle}))
    except (RotationAPIError, EOFError, KeyboardInterrupt) as exc:
        parser.exit(1, f"ERROR: {args.command} failed: {exc}\n")


if __name__ == "__main__":
    main()
