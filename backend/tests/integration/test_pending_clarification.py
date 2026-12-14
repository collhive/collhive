"""Integration tests for the `pending_clarification` round-trip (gap A).

The clarification flow spans two turns:

  Turn 1: the Supervisor asks a clarifying question. `backend/api/chat.py` (~line 461)
          calls `set_pending_clarification(db, conversation, original_message=<msg>,
          question=<q>)`, which stores `{original_message, question}` as JSONB on the
          conversation row and **commits** (`backend/services/_conversations_persistence.py:372`).

  Turn 2: `_process_turn` (chat.py ~line 375) sees `conversation.pending_clarification
          is not None`, composes a single `effective_message` folding in the original
          message, the question, and the user's new answer, hands THAT (not the raw
          follow-up) to the Supervisor, then calls `clear_pending_clarification` (commits
          None).

This file covers (only) gap A:
  1. `set_pending_clarification` persists AND commits (durable across a fresh session).
  2. The follow-up turn composes `effective_message` correctly and that's what the
     Supervisor is called with.
  3. After resolution, `pending_clarification` is cleared (committed) — a third turn is
     an ordinary turn, not treated as a follow-up.
  4. `clear_pending_clarification` on an already-null field is a safe no-op.

Harness: reuses the exact `_process_turn`-driving pattern from
`test_failed_turn_persistence.py` (same file, same idioms) — a `FakeWebSocket`, a
committed `session_factory`, and `Supervisor` patched at `backend.api.chat.Supervisor`
(the import site, per the patch-where-imported rule). This is the smallest real seam
that still exercises the full read+compose+clear path against a real DB conversation:
`_process_turn` is the actual production code that reads `conversation.pending_clarification`,
builds `effective_message`, and calls the persistence helpers — driving the full
WebSocket loop (`_handle_chat`) would add auth/reconnect machinery irrelevant to this
gap without exercising any additional code on the composition path itself.

Sessions are committed (not transactional) — mirrors test_failed_turn_persistence.py's
approach, since `_process_turn` calls `db.commit()`/`db.rollback()` internally and the
audit/trace writers open their own sessions via `AsyncSessionLocal`. The schema is wiped
by the session-scoped `applied_migrations` fixture below, so committed rows are fine.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.services._conversations_persistence import (
    clear_pending_clarification,
    set_pending_clarification,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    """Yield a fresh-engine async_sessionmaker; dispose the engine on teardown."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Fake transport
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """Records every frame sent by the handler."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


# ---------------------------------------------------------------------------
# Committed fixture builders
# ---------------------------------------------------------------------------


async def _make_user(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _make_conversation(maker: async_sessionmaker, user_id: uuid.UUID) -> Conversation:
    async with maker() as session:
        conv = Conversation(user_id=user_id)
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        return conv


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks run to completion."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _fetch_conversation(
    maker: async_sessionmaker, conversation_id: uuid.UUID
) -> Conversation:
    """Read the conversation back through a brand-new session (never the writer's)."""
    async with maker() as session:
        return await session.get(Conversation, conversation_id)


def _patched_supervisor(run_impl):
    """Patch `backend.api.chat.Supervisor` (the import site) so .run() delegates to `run_impl`."""
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    mock_cls = MagicMock(return_value=mock_sup)
    return patch("backend.api.chat.Supervisor", mock_cls)


async def _run_turn(maker, user, conversation, run_impl, *, message="hello"):
    """Drive `_process_turn` for one turn against a committed session.

    Returns (ws, captured_kwargs) where captured_kwargs holds the exact kwargs
    `Supervisor().run()` was invoked with (notably `message=` and `audit_event_id=`).
    """
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    captured: dict = {}

    async def _wrapped(**kwargs):
        captured.update(kwargs)
        return await run_impl(**kwargs)

    async with maker() as db:
        conv = await db.get(Conversation, conversation.id)
        with _patched_supervisor(_wrapped):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": message, "conversation_id": str(conv.id)},
            )
    await _drain_background_tasks()
    return ws, captured


def _returns(result: SupervisorResult):
    async def _impl(**kwargs):
        return result

    return _impl


# ===========================================================================
# 1 — persist + commit durability
# ===========================================================================


@pytest.mark.asyncio
async def test_set_pending_clarification_persists_and_commits(session_factory):
    """A committed write survives being re-read through a totally fresh session.

    This is the "commit-fix" regression guard: a non-committing implementation
    would leave the write visible only inside the writer's own (uncommitted)
    session/transaction and it would vanish (or never even be visible) once read
    back from a brand-new connection — exactly what the next turn's request does.
    """
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async with session_factory() as db:
        loaded = await db.get(Conversation, conv.id)
        await set_pending_clarification(
            db,
            loaded,
            original_message="What's the weather?",
            question="Which city?",
        )
    # writer session is closed — the row above must have made it to disk.

    fresh = await _fetch_conversation(session_factory, conv.id)
    assert fresh.pending_clarification == {
        "original_message": "What's the weather?",
        "question": "Which city?",
    }


# ===========================================================================
# 2 — follow-up turn composes effective_message and hands it to the Supervisor
# ===========================================================================


@pytest.mark.asyncio
async def test_followup_turn_composes_effective_message(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    original_message = "Book me a flight"
    question = "Which destination city?"

    async with session_factory() as db:
        loaded = await db.get(Conversation, conv.id)
        await set_pending_clarification(
            db, loaded, original_message=original_message, question=question
        )

    answer = "Paris"
    ws, captured = await _run_turn(
        session_factory,
        user,
        conv,
        _returns(SupervisorResult(response="Booking your flight to Paris.")),
        message=answer,
    )

    assert "message" in captured
    effective_message = captured["message"]
    assert original_message in effective_message
    assert question in effective_message
    assert answer in effective_message
    # The raw follow-up alone must NOT be what's sent to the Supervisor.
    assert effective_message != answer

    assert ws.frames_of_type("error") == []


# ===========================================================================
# 3 — cleared after resolution; a subsequent turn is ordinary
# ===========================================================================


@pytest.mark.asyncio
async def test_pending_clarification_cleared_after_followup_turn(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async with session_factory() as db:
        loaded = await db.get(Conversation, conv.id)
        await set_pending_clarification(
            db, loaded, original_message="Book me a flight", question="Which city?"
        )

    await _run_turn(
        session_factory,
        user,
        conv,
        _returns(SupervisorResult(response="Booking your flight to Paris.")),
        message="Paris",
    )

    cleared = await _fetch_conversation(session_factory, conv.id)
    assert cleared.pending_clarification is None

    # A third, ordinary turn: no pending clarification, so no composition — the
    # Supervisor is called with the raw message, unmodified.
    _ws3, captured3 = await _run_turn(
        session_factory,
        user,
        conv,
        _returns(SupervisorResult(response="Sure, anything else?")),
        message="Thanks!",
    )
    assert captured3["message"] == "Thanks!"

    still_none = await _fetch_conversation(session_factory, conv.id)
    assert still_none.pending_clarification is None


# ===========================================================================
# 4 — clearing an already-null field is a safe no-op
# ===========================================================================


@pytest.mark.asyncio
async def test_clear_pending_clarification_on_null_is_safe_noop(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    assert conv.pending_clarification is None

    async with session_factory() as db:
        loaded = await db.get(Conversation, conv.id)
        # Should not raise even though there's nothing to clear.
        await clear_pending_clarification(db, loaded)

    fresh = await _fetch_conversation(session_factory, conv.id)
    assert fresh.pending_clarification is None
