"""Chat-layer streaming integration tests.

Tests that text_chunk frames flow through _process_turn via the _text_chunk_cb
ContextVar, that the persisted assistant message matches the streamed text, and
that mid-stream errors do NOT leak a partial assistant message.

These tests use committed sessions (not transactional) and rely on the
applied_migrations session-scoped fixture defined here to wipe the schema once
per test session.  They reuse the FakeWebSocket and turn-running helpers
from test_failed_turn_persistence.py — adapted for streaming.

Strategy
--------
The Supervisor mock directly invokes the _text_chunk_cb callback (which is
wired to _send_chunk_frame → ws.send_json by _process_turn) to push text_chunk
frames through the real chat-layer path without needing a real LLM call.

Cases:
  A. text_chunk frames emitted before the final response frame on a successful turn.
  B. The persisted assistant message (decrypted) equals the concatenation of all
     text_chunk frame contents.
  C. Mid-stream exception: 3 text_chunk frames arrive, then an error frame; the
     messages table has the user message but NO assistant message.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.llm import _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.identity import User
from backend.services._conversations_crypto import decrypt_message_content

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Shared helpers (mirrors test_failed_turn_persistence.py)
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """Records every frame sent; raises RuntimeError when dead=True."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.dead = False

    async def send_json(self, data: dict) -> None:
        if self.dead:
            raise RuntimeError("Cannot call 'send' once a close message has been sent")
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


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
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _fetch_messages(maker: async_sessionmaker, conversation_id: uuid.UUID) -> list[Message]:
    async with maker() as session:
        rows = (
            (
                await session.execute(
                    select(Message)
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


def _patched_supervisor(run_impl):
    """Patch backend.api.chat.Supervisor so .run() delegates to run_impl."""
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    mock_cls = MagicMock(return_value=mock_sup)
    return patch("backend.api.chat.Supervisor", mock_cls)


async def _run_turn(maker, user, conversation, run_impl, *, message="hello"):
    """Drive _process_turn for one turn; return the FakeWebSocket."""
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    captured: dict = {}

    async def _wrapped(**kwargs):
        captured["audit_event_id"] = kwargs.get("audit_event_id")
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
    return ws


# ---------------------------------------------------------------------------
# Streaming run_impl builders
# ---------------------------------------------------------------------------


def _streaming_run(chunks: list[str], final_response: str):
    """Build a run_impl that emits text_chunk frames via _text_chunk_cb then returns success."""

    async def _impl(**kwargs):
        cb = _text_chunk_cb.get()
        if cb is not None:
            for chunk in chunks:
                await cb(chunk)
        return SupervisorResult(response=final_response, persona_name="test-group")

    return _impl


def _streaming_run_then_error(chunks: list[str], exc: Exception):
    """Build a run_impl that emits N text_chunk frames then raises exc."""

    async def _impl(**kwargs):
        cb = _text_chunk_cb.get()
        if cb is not None:
            for chunk in chunks:
                await cb(chunk)
        raise exc

    return _impl


# ===========================================================================
# Case A — text_chunk frames arrive before the final response frame
# ===========================================================================


@pytest.mark.asyncio
async def test_text_chunk_frames_emitted_before_response_frame(session_factory):
    """A successful streaming turn produces text_chunk frames in order BEFORE the
    final response frame.  The response frame content matches the supervisor result."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    chunks = ["Hello", ", ", "world", "!"]
    final = "Hello, world!"

    ws = await _run_turn(session_factory, user, conv, _streaming_run(chunks, final_response=final))

    text_frames = ws.frames_of_type("text_chunk")
    response_frames = ws.frames_of_type("response")

    assert len(text_frames) == len(chunks), (
        f"Expected {len(chunks)} text_chunk frames, got {len(text_frames)}"
    )
    assert [f["content"] for f in text_frames] == chunks

    # All text_chunk frames must appear before the response frame in the sent list.
    all_frames = ws.sent
    text_indices = [i for i, f in enumerate(all_frames) if f.get("type") == "text_chunk"]
    response_indices = [i for i, f in enumerate(all_frames) if f.get("type") == "response"]
    assert response_indices, "No response frame received"
    assert all(ti < response_indices[0] for ti in text_indices), (
        "text_chunk frame appeared after the response frame"
    )
    assert response_frames[0]["content"] == final


# ===========================================================================
# Case B — persisted message equals concatenation of streamed text_chunk contents
# ===========================================================================


@pytest.mark.asyncio
async def test_persisted_message_equals_streamed_text(session_factory):
    """The decrypted assistant message persisted in the messages table must exactly
    equal the concatenation of all text_chunk frame contents (no drift)."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    chunks = ["The", " ", "answer", " ", "is", " ", "42"]
    final = "".join(chunks)

    ws = await _run_turn(session_factory, user, conv, _streaming_run(chunks, final_response=final))

    # Collect streamed text from frames
    streamed_text = "".join(f["content"] for f in ws.frames_of_type("text_chunk"))

    # Fetch and decrypt persisted assistant message
    msgs = await _fetch_messages(session_factory, conv.id)
    assistant_msgs = [m for m in msgs if m.role == "assistant"]
    assert len(assistant_msgs) == 1, "Expected exactly one assistant message"

    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, assistant_msgs[0].content, user.id)

    # The persisted content must equal the supervisor's final response which itself
    # must equal the concatenation of streamed chunks (both should be `final`).
    assert plaintext == final
    assert streamed_text == final
    assert plaintext == streamed_text


# ===========================================================================
# Case C — mid-stream error: text_chunk frames arrive, then error frame;
#           no PARTIAL content leaks into the persisted assistant message.
# ===========================================================================


@pytest.mark.asyncio
async def test_mid_stream_error_persists_error_detail_not_partial_content(session_factory):
    """When the supervisor raises mid-stream (after emitting text_chunk frames),
    the client receives the text_chunk frames followed by an error frame.
    The _process_turn error path persists an error-detail assistant message —
    but crucially the persisted content must be the fixed error string, NOT
    any partial content from the chunks that were already emitted.

    This defends against a regression where partial streaming content leaks
    into the conversation transcript instead of the canonical error message.
    """
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    chunks = ["chunk1", "chunk2", "chunk3"]

    ws = await _run_turn(
        session_factory,
        user,
        conv,
        _streaming_run_then_error(chunks, ValueError("mid-stream failure")),
    )

    text_frames = ws.frames_of_type("text_chunk")
    error_frames = ws.frames_of_type("error")

    # All 3 text_chunk frames arrived at the client
    assert [f["content"] for f in text_frames] == chunks

    # An error frame followed (the internal_error branch)
    assert len(error_frames) == 1, "Expected exactly one error frame"
    assert error_frames[0]["code"] == "internal_error"

    # The persisted assistant message must be the error detail string —
    # not the partial streaming content.
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"], (
        "Expected exactly user + assistant (error-detail) messages"
    )
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)

    # The canonical error detail — not the partial chunks
    assert plaintext == "An internal error occurred"
    for chunk in chunks:
        assert chunk not in plaintext, (
            f"Partial streaming chunk {chunk!r} leaked into persisted message"
        )


# ===========================================================================
# Case D — the REAL dispatch: a persona-direct turn streams the
#           persona's own answer in several text_chunk frames on the turn id.
# ===========================================================================


_PERSONA_ANSWER = (
    "Renewal is due on the first of March. The account owner is Dana, the "
    "uplift is ten percent on the platform fee, and support stays on the "
    "standard tier for the full three-year term."
)


@pytest.mark.asyncio
async def test_persona_direct_turn_streams_answer_on_the_turn_id(session_factory):
    """No Supervisor mock: one selected persona, its model streams. The turn
    sends at least two ``text_chunk`` frames, each carrying the turn's audit
    id as ``turn_id``, whose concatenation equals the
    ``response`` frame and the stored assistant message."""
    from pydantic_ai.models.function import FunctionModel

    from backend.api import chat as chat_module
    from backend.db.models.governance import AuditEvent
    from backend.tests.fixtures.persona_access import (
        connect,
        conversation_selecting,
        ensure_model_id,
        make_persona,
    )

    user = await _make_user(session_factory)
    async with session_factory() as s:
        model_id = await ensure_model_id(s)
        persona = await make_persona(s, model_id=model_id)
        await connect(s, user.id, persona.id)
        conv = await conversation_selecting(s, user.id, persona.id)
        await s.commit()

    async def _stream(messages, info):
        for i in range(0, len(_PERSONA_ANSWER), 10):
            yield _PERSONA_ANSWER[i : i + 10]

    async def _resolve(model_id_, _db):
        return FunctionModel(stream_function=_stream)

    ws = FakeWebSocket()
    async with session_factory() as db:
        with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
            await chat_module._process_turn(
                ws, user, db, {"message": "when is it due?", "conversation_id": str(conv.id)}
            )
    await _drain_background_tasks()

    text_frames = ws.frames_of_type("text_chunk")
    assert len(text_frames) >= 2
    assert "".join(f["content"] for f in text_frames) == _PERSONA_ANSWER
    assert ws.frames_of_type("response")[0]["content"] == _PERSONA_ANSWER

    async with session_factory() as s:
        audit_ids = (
            (await s.execute(select(AuditEvent.id).where(AuditEvent.conversation_id == conv.id)))
            .scalars()
            .all()
        )
    assert len(audit_ids) == 1
    # No client_turn_id on the frame (an older client): the audit id.
    assert {f["turn_id"] for f in text_frames} == {str(audit_ids[0])}
    assert ws.frames_of_type("response")[0]["turn_id"] == str(audit_ids[0])

    msgs = await _fetch_messages(session_factory, conv.id)
    assistant = [m for m in msgs if m.role == "assistant"]
    async with session_factory() as s:
        stored = await decrypt_message_content(s, assistant[0].content, user.id)
    assert stored == _PERSONA_ANSWER


async def _persona_direct_turn(session_factory, extra: dict) -> tuple[FakeWebSocket, Conversation]:
    from pydantic_ai.models.function import FunctionModel

    from backend.api import chat as chat_module
    from backend.tests.fixtures.persona_access import (
        connect,
        conversation_selecting,
        ensure_model_id,
        make_persona,
    )

    user = await _make_user(session_factory)
    async with session_factory() as s:
        model_id = await ensure_model_id(s)
        persona = await make_persona(s, model_id=model_id)
        await connect(s, user.id, persona.id)
        conv = await conversation_selecting(s, user.id, persona.id)
        await s.commit()

    async def _stream(messages, info):
        for i in range(0, len(_PERSONA_ANSWER), 10):
            yield _PERSONA_ANSWER[i : i + 10]

    async def _resolve(model_id_, _db):
        return FunctionModel(stream_function=_stream)

    ws = FakeWebSocket()
    async with session_factory() as db:
        with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": "when is it due?", "conversation_id": str(conv.id), **extra},
            )
    await _drain_background_tasks()
    return ws, conv


@pytest.mark.asyncio
async def test_frames_echo_the_clients_turn_id(session_factory):
    """The client half: a frame carrying ``client_turn_id`` gets it
    back as ``turn_id`` on every streamed chunk and on the response — the
    audit row keeps its own id."""
    client_turn_id = str(uuid.uuid4())
    ws, conv = await _persona_direct_turn(session_factory, {"client_turn_id": client_turn_id})

    text_frames = ws.frames_of_type("text_chunk")
    assert len(text_frames) >= 2
    assert {f["turn_id"] for f in text_frames} == {client_turn_id}
    assert ws.frames_of_type("response")[0]["turn_id"] == client_turn_id

    from backend.db.models.governance import AuditEvent

    async with session_factory() as s:
        audit_ids = (
            (await s.execute(select(AuditEvent.id).where(AuditEvent.conversation_id == conv.id)))
            .scalars()
            .all()
        )
    assert len(audit_ids) == 1
    assert str(audit_ids[0]) != client_turn_id


@pytest.mark.asyncio
async def test_a_malformed_client_turn_id_falls_back_to_the_audit_id(session_factory):
    """Not a short id (here: a space and a quote): ignored — the audit id is
    echoed, as for a client that sent none."""
    ws, conv = await _persona_direct_turn(session_factory, {"client_turn_id": 'bad id"'})

    from backend.db.models.governance import AuditEvent

    async with session_factory() as s:
        audit_id = (
            await s.execute(select(AuditEvent.id).where(AuditEvent.conversation_id == conv.id))
        ).scalar_one()
    assert {f["turn_id"] for f in ws.frames_of_type("text_chunk")} == {str(audit_id)}
    assert ws.frames_of_type("response")[0]["turn_id"] == str(audit_id)
