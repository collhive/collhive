"""Targets and definitions for the end-to-end service conformance test:
a fake intranet (HTTP, per-user sign-in) on this host's private
address, a Samba container published on the same address, and the loader that
turns a definition under ``fixtures/services/<name>/`` into a ``ServiceCreate``.

Both targets are deliberately **off every Docker network**: the egress proxy
refuses any address inside one (``denied_networks``), so a LAN target is the
only kind a service can be allowed to reach.
"""

from __future__ import annotations

import json
import socketserver
import subprocess
import threading
import time
import uuid
from base64 import b64decode
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backend.definitions.package import parse_definition_upload
from backend.schemas.definitions import ServiceDefinition
from backend.schemas.tool_services import ServiceCreate
from backend.services.definitions import service_create_body
from backend.tests.fixtures.definitions import fixture_zip

SERVICES_DIR = Path(__file__).parent / "services"
SMB_TARGET_DIR = SERVICES_DIR / "_targets" / "smb"
TEST_LABEL = "collhive.test=s1e-conformance"

# The addresses the example definitions carry; a test swaps them for the real ones.
EXAMPLE_INTRANET = "intranet.example.com:8443"
EXAMPLE_FILES = "files.example.com:445"


def load_definition(name: str, replacements: dict[str, str]) -> tuple[ServiceCreate, str]:
    """The ``ServiceCreate`` of the example ``services/<name>/`` and its source, read by
    the definition parser like an import would, with every ``old -> new``
    in *replacements* applied to the source and to the yaml's allowlist (the examples
    carry placeholder addresses)."""
    parsed = parse_definition_upload(fixture_zip(name, replacements))
    assert isinstance(parsed.definition, ServiceDefinition) and parsed.source is not None
    body = service_create_body(parsed.definition, parsed.source, parsed.definition.name)
    return body.model_copy(update={"enabled": True}), parsed.source


# -- the fake intranet -----------------------------------------------------------


@dataclass
class IntranetUser:
    username: str
    password: str
    token: str


USERS = {
    "alice": IntranetUser("alice", "alice-pw", "tok-alice-7c1f2e"),
    "bob": IntranetUser("bob", "bob-pw", "tok-bob-93ad41"),
}
DOCUMENTS = {"handbook": "The handbook, as shown to {owner}."}


@dataclass
class IntranetLog:
    requests: list[dict[str, Any]] = field(default_factory=list)
    failed_logons: int = 0
    inflight: int = 0
    max_inflight: int = 0


class IntranetServer:
    """HTTP on the host's private address. ``GET /whoami`` and
    ``GET /documents/<name>``, signed in with Basic (``user:password``) or
    Bearer (a per-user token); a bad credential is a 401, an unknown document a
    404. While ``hold`` is set a ``/whoami`` waits for a second one to arrive
    (so two overlapping calls are provably in flight together)."""

    def __init__(self, address: str) -> None:
        self.log = IntranetLog()
        self.hold = False
        self._lock = threading.Lock()
        self._arrivals = 0
        self._peer_seen = threading.Event()
        self._released = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence
                pass

            def _identity(self) -> tuple[str | None, str]:
                header = self.headers.get("Authorization", "")
                scheme, _, value = header.partition(" ")
                if scheme == "Basic":
                    try:
                        user, _, password = b64decode(value).decode().partition(":")
                    except ValueError:
                        return None, "basic"
                    known = USERS.get(user)
                    return (user if known and known.password == password else None), "basic"
                if scheme == "Bearer":
                    for known in USERS.values():
                        if known.token == value:
                            return known.username, "bearer"
                return None, scheme.lower() or "none"

            def _send(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                user, scheme = self._identity()
                with outer._lock:
                    outer.log.requests.append({"path": self.path, "user": user, "scheme": scheme})
                    if user is None:
                        outer.log.failed_logons += 1
                if user is None:
                    self._send(401, {"error": "bad credential"})
                    return
                if self.path == "/whoami":
                    outer._maybe_hold()
                    self._send(200, {"authenticated_as": user, "scheme": scheme})
                elif self.path.startswith("/documents/"):
                    name = self.path.removeprefix("/documents/")
                    if name in DOCUMENTS:
                        body = DOCUMENTS[name].format(owner=user)
                        self._send(200, {"name": name, "owner": user, "body": body})
                    else:
                        self._send(404, {"error": "no such document"})
                else:
                    self._send(404, {"error": "no such path"})

        self._server = ThreadingHTTPServer((address, 0), Handler)
        self._server.daemon_threads = True
        self.port: int = self._server.server_address[1]

    def _maybe_hold(self) -> None:
        """While ``hold`` is set, ``/whoami`` calls pair up: the first is
        answered once the second has arrived, the second once the test calls
        ``release()``. No timing involved."""
        if not self.hold:
            return
        with self._lock:
            self.log.inflight += 1
            self.log.max_inflight = max(self.log.max_inflight, self.log.inflight)
            self._arrivals += 1
            first = self._arrivals % 2 == 1
        try:
            if first:
                self._peer_seen.wait(30)
            else:
                self._peer_seen.set()
                self._released.wait(30)
        finally:
            with self._lock:
                self.log.inflight -= 1
            if not first:
                self._peer_seen.clear()
                self._released.clear()

    def release(self) -> None:
        """Let the held second ``/whoami`` answer."""
        self._released.set()

    def wait_inflight(self, count: int, timeout: float = 20) -> None:
        deadline = time.monotonic() + timeout
        while self.log.inflight < count:
            if time.monotonic() > deadline:
                raise AssertionError(f"the intranet never saw {count} calls in flight")
            time.sleep(0.05)

    def start(self) -> None:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@contextmanager
def intranet(address: str) -> Iterator[IntranetServer]:
    server = IntranetServer(address)
    server.start()
    try:
        yield server
    finally:
        server.stop()


class ConnectionCounter:
    """A live TCP listener that only counts the connections it accepts: a
    target the service must never reach."""

    def __init__(self, address: str) -> None:
        self.accepted = 0
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                outer.accepted += 1

        self._server = socketserver.ThreadingTCPServer((address, 0), Handler)
        self._server.daemon_threads = True
        self.port: int = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# -- the Samba target ------------------------------------------------------------


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def build_smb_image() -> str:
    """Build the Samba image (layers cached by Docker), tagged for this session."""
    tag = f"collhive-test-smb:{uuid.uuid4().hex[:8]}"
    _docker("build", "-q", "-t", tag, "--label", TEST_LABEL, str(SMB_TARGET_DIR))
    return tag


def remove_image(tag: str) -> None:
    _docker("rmi", "-f", tag, check=False)


@dataclass
class SmbTarget:
    container: str
    port: int

    def log_lines(self) -> list[str]:
        out = _docker(
            "exec",
            self.container,
            "sh",
            "-c",
            "cat /var/log/samba/log.smbd /var/log/samba/log.1* 2>/dev/null",
            check=False,
        ).stdout
        return out.splitlines()

    def failed_logons(self, user: str) -> int:
        marker = f"Authentication for user [{user}] -> [{user}] FAILED"
        return sum(1 for line in self.log_lines() if marker in line)

    def successful_logons(self, user: str) -> int:
        marker = f"authentication for user [{user}] -> [{user}] -> [{user}] succeeded"
        return sum(1 for line in self.log_lines() if marker in line)


@contextmanager
def smb_target(image: str, address: str) -> Iterator[SmbTarget]:
    """A Samba container with its port 445 published on *address*."""
    name = f"collhive-test-smb-{uuid.uuid4().hex[:8]}"
    try:
        _docker("run", "-d", "--name", name, "--label", TEST_LABEL, "-p", f"{address}::445", image)
        mapped = _docker("port", name, "445/tcp").stdout.split(":")[-1].strip()
        deadline = time.monotonic() + 30
        ready = ("exec", name, "grep", "-qs", "smbd version", "/var/log/samba/log.smbd")
        while _docker(*ready, check=False).returncode != 0:
            if time.monotonic() > deadline:
                raise AssertionError("the Samba container did not start")
            time.sleep(0.3)
        time.sleep(0.5)
        yield SmbTarget(name, int(mapped))
    finally:
        _docker("rm", "-f", name, check=False)
