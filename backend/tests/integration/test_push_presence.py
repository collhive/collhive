"""The chat page reports, over its socket, which conversation it shows and whether it is visible:
the device's row says so while the socket lives, ignores a device that is not the caller's or a
malformed id, and is cleared when the socket closes."""

from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from fastapi import WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api import chat as chat_module
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.push import PushSubscription
from backend.services import push_notifications as push
from backend.services.webpush import b64url_encode
from backend.tests.integration.test_push_notifications import Device
from backend.tests.integration.test_turn_error_audit import _dev_admin_conversation

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("one_retry_test_doubles", "persona_selection_held_live"),
]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEV_TOKEN = "dev"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class _Socket:
    """Delivers *frames*, then calls *between* (to look at the database while the socket is
    still open) and disconnects."""

    def __init__(self, frames: list[dict], between) -> None:
        self._frames = list(frames)
        self._between = between
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict:
        if self._frames:
            return self._frames.pop(0)
        for _ in range(20):
            await asyncio.sleep(0.01)
        await self._between()
        raise WebSocketDisconnect(code=1000)


async def _viewing(maker, device: Device):
    async with maker() as db:
        row = (
            await db.execute(
                select(PushSubscription.viewing_conversation_id).where(
                    PushSubscription.endpoint_hash == device.hash
                )
            )
        ).one()
        return row[0]


async def _subscribed(user_id, device: Device) -> None:
    await push.subscribe(
        user_id,
        endpoint=device.endpoint,
        p256dh=b64url_encode(device.public),
        auth=b64url_encode(device.auth),
        label=None,
    )


async def test_presence_is_kept_while_the_socket_lives_and_cleared_when_it_closes(
    session_factory, monkeypatch
):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    user_id, conv_id = await _dev_admin_conversation(session_factory)
    mine, other = Device(), Device()
    await _subscribed(user_id, mine)
    seen_while_open: list = []

    async def between():
        seen_while_open.append(await _viewing(session_factory, mine))

    ws = _Socket(
        [
            {
                "type": "presence",
                "device": mine.hash,
                "conversation_id": str(conv_id),
                "visible": True,
            },
            # Not a device hash, and one that is not registered: both ignored.
            {
                "type": "presence",
                "device": "nope",
                "conversation_id": str(conv_id),
                "visible": True,
            },
            {
                "type": "presence",
                "device": other.hash,
                "conversation_id": str(conv_id),
                "visible": True,
            },
        ],
        between,
    )
    await chat_module._handle_chat(ws, DEV_TOKEN, None)
    assert seen_while_open == [conv_id]
    assert await _viewing(session_factory, mine) is None


async def test_a_hidden_page_or_no_open_conversation_reports_nothing_to_suppress(
    session_factory, monkeypatch
):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    user_id, conv_id = await _dev_admin_conversation(session_factory)
    device = Device()
    await _subscribed(user_id, device)
    seen: list = []

    async def between():
        seen.append(await _viewing(session_factory, device))

    frames = [
        {
            "type": "presence",
            "device": device.hash,
            "conversation_id": str(conv_id),
            "visible": True,
        },
        {
            "type": "presence",
            "device": device.hash,
            "conversation_id": str(conv_id),
            "visible": False,
        },
    ]
    await chat_module._handle_chat(_Socket(frames, between), DEV_TOKEN, None)
    frames = [
        {
            "type": "presence",
            "device": device.hash,
            "conversation_id": str(conv_id),
            "visible": True,
        },
        {"type": "presence", "device": device.hash, "conversation_id": None, "visible": True},
    ]
    await chat_module._handle_chat(_Socket(frames, between), DEV_TOKEN, None)
    assert seen == [None, None]
