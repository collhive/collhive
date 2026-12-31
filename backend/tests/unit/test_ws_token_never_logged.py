"""A session token sent in a URL (the deprecated ``?token=`` WebSocket form) reaches no log line.

A real uvicorn server runs in a thread with the real Studio Assistant route; a real WebSocket
client connects with the token in the query, and so does a plain HTTP request. uvicorn's own
access line carries the URL, so the test records every record of every logger (caplog's handler
sits on the root logger) and asserts the token string is in none of them. The control assertions
prove the lines were written at all, so the test cannot pass by logging nothing.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from backend.api.admin import agent_ws
from backend.middleware.logging import AccessLogMiddleware
from backend.telemetry.logging import (
    TokenRedactionFilter,
    install_token_redaction,
    redact_token_query,
)

TOKEN = f"{uuid.uuid4()}.{'ab12' * 16}"  # the shape of a session token: <id>.<hmac>
_FILTERED = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


@pytest.fixture(autouse=True)
def _no_leftover_filters():
    """Start each test with no redaction installed anywhere (another test may have set up the
    app's logging, whose handlers carry the filter), and put the handlers' filters back after."""
    names = (*_FILTERED, "websockets", "websockets.server", "websockets.protocol", "backend")
    saved: list[tuple[logging.Filterer, TokenRedactionFilter]] = []
    holders: list[logging.Filterer] = [logging.getLogger(n) for n in names]
    holders += list(logging.getLogger().handlers)
    holders += list(logging.getLogger("backend").handlers)
    for h in holders:
        for f in [f for f in h.filters if isinstance(f, TokenRedactionFilter)]:
            h.removeFilter(f)
            saved.append((h, f))
    yield
    for name in names:
        lg = logging.getLogger(name)
        for f in [f for f in lg.filters if isinstance(f, TokenRedactionFilter)]:
            lg.removeFilter(f)
    for h, f in saved:
        if isinstance(h, logging.Handler):
            h.addFilter(f)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Server:
    def __init__(self, *, log_config: dict | None = None, log_level: str = "info") -> None:
        app = FastAPI()
        app.add_middleware(AccessLogMiddleware)
        app.include_router(agent_ws.router)

        @app.get("/ping")
        async def ping() -> dict:
            return {"ok": True}

        self.port = _free_port()
        # log_config=None: uvicorn leaves logging alone, so its records propagate to the root
        # logger where caplog sees them. Its default config gives them private handlers instead
        # (what production runs); that case is read from the captured streams.
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_config=log_config,
                log_level=log_level,
                lifespan="off",
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _Server:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert time.monotonic() < deadline, "the test server did not start"
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


# The test's own CLIENT libraries log the URL they were asked to open; that is the test, not the
# server under test, so their loggers are left out.
_CLIENT_LOGGERS = ("httpx", "httpcore", "websockets.client")


def _every_text(caplog) -> list[str]:
    out = []
    for r in caplog.records:
        if r.name.startswith(_CLIENT_LOGGERS):
            continue
        out.append(r.getMessage())
        out.append(str(r.msg))
        out.append(str(r.args))
        out.extend(str(v) for v in r.__dict__.values())
    return out


def _drive(
    caplog, *, install: bool, log_config: dict | None = None, log_level: str = "info", wait=None
) -> None:
    """One query-form socket, one first-frame socket and one HTTP GET, all carrying TOKEN."""
    if install:
        install_token_redaction()
    caplog.set_level(logging.DEBUG)
    refused = AsyncMock(side_effect=ValueError("no"))  # the access line is written either way
    with (
        patch.object(agent_ws, "authenticate_admin_ws", refused),
        _Server(log_config=log_config, log_level=log_level) as srv,
    ):
        with connect(f"ws://127.0.0.1:{srv.port}/ws/admin/agent?token={TOKEN}") as ws:
            with pytest.raises(ConnectionClosed):  # closed 4001 by the server
                ws.recv(timeout=5)
        with connect(f"ws://127.0.0.1:{srv.port}/ws/admin/agent") as ws:
            ws.send(json.dumps({"type": "auth", "token": TOKEN}))
            with pytest.raises(ConnectionClosed):
                ws.recv(timeout=5)

        httpx.get(f"http://127.0.0.1:{srv.port}/ping?token={TOKEN}&x=1", timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if wait is not None and wait():
                break
            msgs = [r.getMessage() for r in caplog.records]
            if (
                wait is None
                and any("WebSocket /ws/admin/agent" in m for m in msgs)
                and any("GET /ping" in m for m in msgs)
            ):
                break
            time.sleep(0.05)
        time.sleep(0.3)  # the server's trailing lines


def test_a_query_token_reaches_no_log_record_on_any_logger(caplog):
    _drive(caplog, install=True)

    messages = [r.getMessage() for r in caplog.records]
    ws_lines = [m for m in messages if "WebSocket /ws/admin/agent" in m]
    http_lines = [m for m in messages if "GET /ping" in m]
    assert ws_lines, f"uvicorn wrote no WebSocket access line: {messages}"
    assert http_lines, f"uvicorn wrote no HTTP access line: {messages}"
    with_token = [m for m in ws_lines + http_lines if "token" in m]
    assert len(with_token) == 2, "the query-form socket and the GET both carried a token"
    assert all("token=[redacted]" in m for m in with_token)
    assert any("&x=1" in m for m in http_lines), "other query parameters must survive"

    secret_parts = [TOKEN, TOKEN.split(".")[0], TOKEN.split(".")[1]]
    for text in _every_text(caplog):
        for part in secret_parts:
            assert part not in text, f"token leaked into a log record: {text!r}"


def test_without_the_filter_the_same_connection_does_log_the_token(caplog):
    """The mutation check, kept as a test: the leak is real, and the filter is what closes it."""
    _drive(caplog, install=False)
    assert any(TOKEN in text for text in _every_text(caplog))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("WebSocket /ws/chat?token=abc.def", "WebSocket /ws/chat?token=[redacted]"),
        ("/x?csrf=1&token=abc&y=2", "/x?csrf=1&token=[redacted]&y=2"),
        ('"GET /x?token=abc" 200', '"GET /x?token=[redacted]" 200'),
        ("/x?mytoken=abc", "/x?mytoken=abc"),
        ("token=abc in prose", "token=abc in prose"),
        ("/x?token=[redacted]", "/x?token=[redacted]"),
        (
            '< TEXT \'{"type": "auth", "token": "abc.def"}\' [66 bytes]',
            '< TEXT \'{"type": "auth", "token": "[redacted]"}\' [66 bytes]',
        ),
        ('{"token":"abc","x":"token"}', '{"token":"[redacted]","x":"token"}'),
    ],
)
def test_redact_token_query(text, expected):
    assert redact_token_query(text) == expected


def test_the_filter_rewrites_the_message_and_every_string_arg():
    rec = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        __file__,
        1,
        '%s - "WebSocket %s" [accepted]',
        ("1.2.3.4:5", "/ws/admin/agent?token=SECRET"),
        None,
    )
    assert TokenRedactionFilter().filter(rec) is True
    assert "SECRET" not in rec.getMessage()
    assert rec.args[1] == "/ws/admin/agent?token=[redacted]"
    rec2 = logging.LogRecord("x", logging.INFO, __file__, 1, "go /a?token=SECRET", None, None)
    TokenRedactionFilter().filter(rec2)
    assert rec2.getMessage() == "go /a?token=[redacted]"


def test_the_shipped_caddyfile_writes_no_access_log():
    root = Path(__file__).resolve().parents[3]
    lines = [
        ln.strip()
        for ln in (root / "Caddyfile").read_text().splitlines()
        if not ln.strip().startswith("#")
    ]
    assert not [ln for ln in lines if re.match(r"^log\b", ln)], (
        "an access log would record the URL of every request, query included; "
        "filter the query string out of it if one is ever added"
    )


def test_the_request_log_middleware_logs_a_path_never_a_query_string():
    import inspect

    from backend.middleware import logging as mw

    src = inspect.getsource(mw.AccessLogMiddleware)
    assert "request.url.path" in src
    assert "query" not in src and "request.url)" not in src


def test_every_logging_setup_installs_the_redaction():
    import inspect

    from backend import main
    from backend.telemetry.logging import configure_process_logging

    assert "install_token_redaction(" in inspect.getsource(main._setup_file_logging)
    assert "install_token_redaction(" in inspect.getsource(configure_process_logging)


def test_the_auth_frame_is_not_logged_at_debug_level(caplog):
    """`--log-level debug` makes websockets log every frame it receives, the auth frame included."""
    _drive(caplog, install=True, log_level="debug")
    frame_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("uvicorn") and "TEXT" in r.getMessage()
    ]
    assert any('"type": "auth"' in m or '"type":"auth"' in m for m in frame_lines), (
        f"no debug frame line was written, so this test proves nothing: {frame_lines}"
    )
    assert any("[redacted]" in m for m in frame_lines)
    for text in _every_text(caplog):
        assert TOKEN not in text, f"token leaked into a log record: {text!r}"


def test_the_debug_frame_line_does_leak_without_the_filter(caplog):
    _drive(caplog, install=False, log_level="debug")
    assert any(TOKEN in text for text in _every_text(caplog))


@pytest.fixture
def _uvicorn_logging_restored():
    """uvicorn's default log config rewires its own three loggers; put them back after."""
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        n: (list(lg.handlers), lg.propagate, lg.level, lg.disabled)
        for n in names
        for lg in [logging.getLogger(n)]
    }
    yield
    for n, (handlers, propagate, level, disabled) in saved.items():
        lg = logging.getLogger(n)
        lg.handlers[:] = handlers
        lg.propagate, lg.disabled = propagate, disabled
        lg.setLevel(level)


@pytest.mark.parametrize("install", [True, False])
def test_with_uvicorns_default_log_config_the_streams_carry_no_token(
    capfd, _uvicorn_logging_restored, install
):
    """What production runs: uvicorn's own handlers write the access line to stdout and stderr,
    the filter having been installed when the app loaded. Without it the same run leaks."""
    import uvicorn.config

    def _seen() -> str:
        out, err = capfd.readouterr()
        _seen.text += out + err
        return _seen.text

    _seen.text = ""

    class _Caplog:  # _drive only needs `.records` and `.set_level`
        records: list = []

        def set_level(self, *_a) -> None:
            return None

    _drive(
        _Caplog(),
        install=install,
        log_config=uvicorn.config.LOGGING_CONFIG,
        log_level="debug",
        wait=lambda: "GET /ping" in _seen() and "WebSocket /ws/admin/agent" in _seen(),
    )
    text = _seen()
    assert "WebSocket /ws/admin/agent" in text and "GET /ping" in text, text
    if install:
        assert TOKEN not in text
        assert "token=[redacted]" in text
    else:
        assert TOKEN in text
