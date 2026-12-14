"""The Python intranet example never hands the employee's password to another
host: urllib copies ordinary request headers onto a
redirect, so the example adds its Authorization header as an unredirected one.
Also: a connection closed mid-answer and a non-JSON answer are tool errors."""

from __future__ import annotations

import importlib.util
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
SERVICE = BACKEND / "tests" / "fixtures" / "services" / "intranet_docs_py" / "service.py"


@pytest.fixture
def service(monkeypatch):
    monkeypatch.syspath_prepend(str(BACKEND / "service_runtime" / "python"))
    for name in [m for m in sys.modules if m == "collhive" or m.startswith("collhive.")]:
        monkeypatch.delitem(sys.modules, name)
    spec = importlib.util.spec_from_file_location("intranet_docs_py_under_test", SERVICE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Context:
    class credential:  # noqa: N801
        @staticmethod
        def basic() -> tuple[str, str]:
            return "alice", "alice-pw"


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_redirect_to_another_host_does_not_carry_the_password(service):
    seen: list[str | None] = []

    class Target(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            body = b'{"authenticated_as": null}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    other = _serve(Target)

    class Redirector(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_address[1]}/whoami")
            self.end_headers()

    first = _serve(Redirector)
    try:
        service.BASE_URL = f"http://127.0.0.1:{first.server_address[1]}"
        assert service._get(_Context, "/whoami") == {"authenticated_as": None}
    finally:
        first.shutdown()
        other.shutdown()
    assert seen == [None], "the redirect target received an Authorization header"


def test_a_closed_connection_and_a_non_json_answer_are_tool_errors(service):
    class Hangup(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/whoami":
                self.connection.shutdown(socket.SHUT_RDWR)  # no answer at all
                return
            body = b"<html>not json</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _serve(Hangup)
    try:
        service.BASE_URL = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(service.ToolError, match="could not be reached"):
            service._get(_Context, "/whoami")
        with pytest.raises(service.ToolError, match="not JSON"):
            service._get(_Context, "/documents/x")
    finally:
        server.shutdown()
