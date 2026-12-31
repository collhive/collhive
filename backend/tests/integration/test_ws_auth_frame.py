# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""``/ws/chat`` authenticates a bearer client from its FIRST frame, not from the URL.

A client sends ``{"type":"auth","token":...}`` right after the socket opens; the server runs the
same ladder as for the deprecated ``?token=`` form (dev bypass, session token, IdP JWT). A wrong,
missing, non-auth or late first frame closes the socket with 4001 "Unauthorized", as a bad token
always has. The web app's cookie + ``?csrf=`` form needs no frame and waits for none.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from backend.api import chat as chat_module
from backend.api import ws_router
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    runner,
    session_factory,
    until,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

DEV = "dev-frame-token"


@pytest.fixture(autouse=True)
def _dev_auth(monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV)


class QueueSocket:
    def __init__(self, *frames: dict) -> None:
        self.inbox: asyncio.Queue[dict | None] = asyncio.Queue()
        for frame in frames:
            self.inbox.put_nowait(frame)
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code, self.close_reason = code, reason

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def receive(self) -> dict:
        """The raw ASGI message ``read_auth_frame`` reads (a text frame, here the queued JSON)."""
        return {"type": "websocket.receive", "text": json.dumps(await self.receive_json())}

    async def receive_json(self) -> dict:
        frame = await self.inbox.get()
        if frame is None:
            raise WebSocketDisconnect(code=1000)
        return frame


def _auth(token: str) -> dict:
    return {"type": "auth", "token": token}


async def _connected(runner, ws: QueueSocket, token=None, csrf=None) -> bool:
    """Run the endpoint; True if it got as far as joining the user's channel."""
    task = asyncio.create_task(chat_module._handle_chat(ws, token, csrf))
    try:
        await until(lambda: task.done() or any(runner._user_subs.values()))
        return bool(any(runner._user_subs.values()))
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_the_first_frame_authenticates(session_factory, runner):
    ws = QueueSocket(_auth(DEV))
    assert await _connected(runner, ws)
    assert ws.close_code is None


@pytest.mark.asyncio
async def test_the_deprecated_query_form_still_authenticates(session_factory, runner):
    ws = QueueSocket()
    assert await _connected(runner, ws, token=DEV)
    assert ws.close_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frames",
    [
        [_auth("wrong-token")],
        [{"type": "auth"}],
        [{"type": "auth", "token": ""}],
        [{"type": "auth", "token": 5}],
        [{"message": "hello"}],
        [{"type": "prompt", "token": DEV}],
    ],
)
async def test_a_wrong_or_malformed_first_frame_closes_unauthorized(
    session_factory, runner, frames
):
    ws = QueueSocket(*frames)
    assert not await _connected(runner, ws)
    assert (ws.close_code, ws.close_reason) == (4001, "Unauthorized")
    assert ws.sent == []


@pytest.mark.asyncio
async def test_a_late_first_frame_closes_unauthorized(session_factory, runner, monkeypatch):
    monkeypatch.setattr(ws_router, "WS_AUTH_FRAME_TIMEOUT_SECONDS", 0.2)
    ws = QueueSocket()  # nothing arrives within the window
    task = asyncio.create_task(chat_module._handle_chat(ws, None, None))
    await asyncio.wait_for(task, timeout=5)
    assert (ws.close_code, ws.close_reason) == (4001, "Unauthorized")
    assert not any(runner._user_subs.values())


@pytest.mark.asyncio
async def test_the_cookie_form_waits_for_no_frame(session_factory, runner, monkeypatch):
    """A browser (cookie + csrf) never sends an auth frame: the session check runs at once."""
    read = AsyncMock(side_effect=AssertionError("must not wait for an auth frame"))
    monkeypatch.setattr(chat_module, "read_auth_frame", read)
    ws = QueueSocket()
    ws.cookies = {chat_module._COOKIE_NAME: "not-a-session"}
    await asyncio.wait_for(chat_module._handle_chat(ws, None, "csrf-value"), timeout=5)
    read.assert_not_awaited()
    assert ws.close_code == 4001  # the (invalid) cookie was judged, not an auth frame
