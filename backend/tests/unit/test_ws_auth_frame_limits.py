"""The first frame is read BEFORE the client is authenticated, so what an anonymous client can make
the server hold is bounded: text only, at most ``WS_AUTH_FRAME_MAX_BYTES``, refused before it is
parsed, within ``WS_AUTH_FRAME_TIMEOUT_SECONDS``."""

import asyncio
import json
from unittest.mock import patch

import pytest

from backend.api import ws_router
from backend.constants import WS_AUTH_FRAME_MAX_BYTES, WS_AUTH_FRAME_TIMEOUT_SECONDS


class _Raw:
    """A socket whose first message is the given raw ASGI message."""

    def __init__(self, message: dict | None) -> None:
        self._message = message

    async def receive(self) -> dict:
        if self._message is None:
            await asyncio.Event().wait()
        return self._message

    async def receive_json(self) -> dict:  # never to be called: it would parse before any check
        raise AssertionError("the auth frame must not be read through receive_json")


def _text(frame_text: str) -> _Raw:
    return _Raw({"type": "websocket.receive", "text": frame_text})


def test_the_limits_are_pinned():
    assert WS_AUTH_FRAME_MAX_BYTES == 4096
    assert WS_AUTH_FRAME_TIMEOUT_SECONDS == 5.0


@pytest.mark.asyncio
async def test_a_valid_frame_is_read():
    assert await ws_router.read_auth_frame(_text(json.dumps({"type": "auth", "token": "t"}))) == "t"


@pytest.mark.asyncio
async def test_a_frame_at_the_limit_is_read_and_one_byte_over_is_refused():
    pad = WS_AUTH_FRAME_MAX_BYTES - len(json.dumps({"type": "auth", "token": ""}))
    at_limit = json.dumps({"type": "auth", "token": "x" * pad})
    assert len(at_limit) == WS_AUTH_FRAME_MAX_BYTES
    assert await ws_router.read_auth_frame(_text(at_limit)) == "x" * pad
    with pytest.raises(ValueError):
        await ws_router.read_auth_frame(_text(at_limit + " "))


@pytest.mark.asyncio
async def test_an_oversized_frame_is_refused_without_being_parsed():
    big = json.dumps({"type": "auth", "token": "x" * (14 * 1024 * 1024)})
    with patch.object(ws_router.json, "loads", side_effect=AssertionError("parsed")) as loads:
        with pytest.raises(ValueError):
            await ws_router.read_auth_frame(_text(big))
    loads.assert_not_called()


@pytest.mark.asyncio
async def test_multibyte_text_is_measured_in_bytes():
    # 2000 two-byte characters: 2000 characters but 4000 bytes + the envelope > 4096.
    frame = json.dumps({"type": "auth", "token": "é" * 2100}, ensure_ascii=False)
    assert len(frame) < WS_AUTH_FRAME_MAX_BYTES < len(frame.encode())
    with pytest.raises(ValueError):
        await ws_router.read_auth_frame(_text(frame))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        {"type": "websocket.receive", "bytes": b'{"type":"auth","token":"t"}'},
        {"type": "websocket.disconnect", "code": 1000},
        {"type": "websocket.receive", "text": "not json"},
        {"type": "websocket.receive", "text": "[1]"},
    ],
)
async def test_a_binary_closed_or_unparseable_first_frame_is_refused(message):
    with pytest.raises(ValueError):
        await ws_router.read_auth_frame(_Raw(message))


@pytest.mark.asyncio
async def test_a_silent_client_is_refused_after_the_timeout(monkeypatch):
    monkeypatch.setattr(ws_router, "WS_AUTH_FRAME_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(ValueError):
        await ws_router.read_auth_frame(_Raw(None))
