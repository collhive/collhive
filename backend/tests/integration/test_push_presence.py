"""Every chat window reports, over its socket, which conversation it shows and whether it is
visible - with or without a push subscription: its row says so while the socket lives, ignores a
malformed id, and is removed when the socket closes (another window's row is untouched)."""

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
from backend.db.models.push import ChatPresence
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


async def _rows(maker):
    async with maker() as db:
        return [r.conversation_id for r in (await db.execute(select(ChatPresence))).scalars()]


async def test_presence_is_kept_while_the_socket_lives_and_removed_when_it_closes(
    session_factory, monkeypatch
):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    _user_id, conv_id = await _dev_admin_conversation(session_factory)
    seen_while_open: list = []

    async def between():
        seen_while_open.append(await _rows(session_factory))

    # No push subscription anywhere: the window reports all the same. A malformed conversation
    # id is read as "none", and the one row is updated, not duplicated.
    ws = _Socket(
        [
            {"type": "presence", "conversation_id": str(conv_id), "visible": True},
            {"type": "presence", "conversation_id": "nope", "visible": True},
            {"type": "presence", "conversation_id": str(conv_id), "visible": True},
        ],
        between,
    )
    await chat_module._handle_chat(ws, DEV_TOKEN, None)
    assert seen_while_open == [[conv_id]]
    assert await _rows(session_factory) == []


async def test_a_hidden_window_reports_nothing_to_silence(session_factory, monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    _user_id, conv_id = await _dev_admin_conversation(session_factory)
    seen: list = []

    async def between():
        seen.append(await _rows(session_factory))

    frames = [
        {"type": "presence", "conversation_id": str(conv_id), "visible": True},
        {"type": "presence", "conversation_id": str(conv_id), "visible": False},
    ]
    await chat_module._handle_chat(_Socket(frames, between), DEV_TOKEN, None)
    frames = [{"type": "presence", "conversation_id": None, "visible": True}]
    await chat_module._handle_chat(_Socket(frames, between), DEV_TOKEN, None)
    assert seen == [[None], [None]]


async def test_closing_one_socket_leaves_the_other_windows_row(session_factory, monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    _user_id, conv_id = await _dev_admin_conversation(session_factory)
    other_closed_between: list = []

    async def inner_between():
        other_closed_between.append(await _rows(session_factory))

    frame = {"type": "presence", "conversation_id": str(conv_id), "visible": True}

    async def outer_between():
        # The first window is still open: a second one opens and closes meanwhile.
        await chat_module._handle_chat(_Socket([frame], inner_between), DEV_TOKEN, None)
        other_closed_between.append(await _rows(session_factory))

    await chat_module._handle_chat(_Socket([frame], outer_between), DEV_TOKEN, None)
    # Both open together, then only the first one's row remains.
    assert other_closed_between == [[conv_id, conv_id], [conv_id]]
    assert await _rows(session_factory) == []
