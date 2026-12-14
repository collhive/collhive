"""What a send does to the conversation's saved draft (part 2).

The draft goes with a prompt that is KEPT, in the commit that keeps it:
``persist_user_message`` deletes it in its own transaction (a failure after the
delete and before the commit rolls both back); a send with uploaded files
removes it only after the files are bound; a refused send (a turn already in
progress, files that cannot be bound), a Retry and a Continue store no new
prompt and leave it alone.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation, ConversationDraft, Message
from backend.services import conversations as svc
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import persist_user_message
from backend.tests.integration.test_environment_files_chat import _turn as _file_turn
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_resume_failed_turn_chat import (
    _failed_prompt,
    _resume_frame,
)
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn
from backend.tests.integration.test_turn_error_audit import _dev_admin_conversation

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles"),
]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DRAFT = "words I saved earlier"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _draft_text(maker, conv_id) -> str | None:
    async with maker() as db:
        row = await db.get(ConversationDraft, conv_id)
        return None if row is None else "present"


async def _message_count(maker, conv_id) -> int:
    async with maker() as db:
        return (
            await db.execute(
                select(func.count()).select_from(Message).where(Message.conversation_id == conv_id)
            )
        ).scalar_one()


async def test_a_failure_before_the_commit_rolls_back_the_prompt_and_the_draft_delete(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await svc.save_draft(user.id, conv.id, DRAFT)

    class _Boom:
        @staticmethod
        def now(*_a, **_k):
            raise RuntimeError("injected between the draft delete and the commit")

    async with session_factory() as db:
        live = await db.get(Conversation, conv.id)
        with patch("backend.services._conversations_persistence.datetime", _Boom):
            with pytest.raises(RuntimeError, match="injected"):
                await persist_user_message(db, live, "the prompt", with_heartbeat=True)
        await db.rollback()

    assert await _draft_text(session_factory, conv.id) == "present"
    assert await _message_count(session_factory, conv.id) == 0


async def test_a_kept_prompt_removes_the_draft_in_the_same_commit(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await svc.save_draft(user.id, conv.id, DRAFT)
    async with session_factory() as db:
        live = await db.get(Conversation, conv.id)
        await persist_user_message(db, live, "the prompt", with_heartbeat=True)
    assert await _draft_text(session_factory, conv.id) is None
    assert await _message_count(session_factory, conv.id) == 1


async def test_a_turn_in_progress_refusal_keeps_the_draft(session_factory, monkeypatch):
    user_id, conv_id = await _dev_admin_conversation(session_factory)
    await svc.save_draft(user_id, conv_id, DRAFT)
    async with session_factory() as db:
        db.add(
            Message(
                conversation_id=conv_id,
                sequence=1,
                role="user",
                content=await encrypt_message_content(db, "running prompt", user_id),
                turn_status="running",
                heartbeat_at=func.clock_timestamp(),
                heartbeat_claim=uuid.uuid4(),
            )
        )
        await db.commit()
    ws, calls, _ = await _file_turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, conv_id=conv_id
    )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["turn_in_progress"]
    assert calls == []
    assert await _draft_text(session_factory, conv_id) == "present"
    assert await _message_count(session_factory, conv_id) == 1


async def test_a_send_whose_upload_cannot_be_bound_keeps_the_draft(session_factory, monkeypatch):
    from backend.services.errors import ValidationError

    user_id, conv_id = await _dev_admin_conversation(session_factory)
    await svc.save_draft(user_id, conv_id, DRAFT)

    # The files pass the intake checks, the prompt is stored, and only then the
    # binding fails (a race: the upload was bound or removed meanwhile).
    async def _fails(**_kwargs):
        raise ValidationError("That file is gone.")

    with patch("backend.api.chat.bind_pending_uploads", _fails):
        ws, calls, _ = await _file_turn(
            session_factory,
            monkeypatch,
            [],
            sandbox_allowed=False,
            conv_id=conv_id,
            uploads=[(b"hello", "text/plain", "a.txt")],
        )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["invalid_attachment"]
    assert calls == []
    assert await _message_count(session_factory, conv_id) == 0  # the prompt was taken back
    assert await _draft_text(session_factory, conv_id) == "present"


async def test_a_send_with_uploads_removes_the_draft_once_they_are_bound(
    session_factory, monkeypatch
):
    user_id, conv_id = await _dev_admin_conversation(session_factory)
    await svc.save_draft(user_id, conv_id, DRAFT)
    ws, calls, _ = await _file_turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=conv_id,
        uploads=[(b"hello", "text/plain", "a.txt")],
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    assert await _draft_text(session_factory, conv_id) is None


async def test_a_normal_send_removes_the_draft_and_keep_draft_leaves_it(
    session_factory, monkeypatch
):
    # The save-as chip's send carries `keep_draft` and must not touch the draft.
    user_id, conv_id = await _dev_admin_conversation(session_factory)
    await svc.save_draft(user_id, conv_id, DRAFT)
    ws, calls, _ = await _file_turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=conv_id,
        extra_frame={"keep_draft": True},
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    assert await _draft_text(session_factory, conv_id) == "present"

    # A normal send (no flag) still removes it.
    ws, calls, _ = await _file_turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, conv_id=conv_id
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    assert await _draft_text(session_factory, conv_id) is None


async def test_a_failing_draft_cleanup_after_the_bind_does_not_fail_the_turn(
    session_factory, monkeypatch
):
    from sqlalchemy.ext.asyncio import AsyncSession

    user_id, conv_id = await _dev_admin_conversation(session_factory)
    await svc.save_draft(user_id, conv_id, DRAFT)
    failed = []
    rollbacks_after_failure = []
    real_rollback = AsyncSession.rollback

    async def _boom(db, *_a, **_k):
        failed.append(db)
        raise RuntimeError("draft cleanup failed")

    async def _spy_rollback(self):
        # A session rollback expires every row the turn loaded and still reads;
        # a failed clean-up must undo only itself (a savepoint).
        if failed and self is failed[0]:
            rollbacks_after_failure.append(self)
        return await real_rollback(self)

    with (
        patch("backend.api.chat.delete_conversation_draft", _boom),
        patch.object(AsyncSession, "rollback", _spy_rollback),
    ):
        ws, calls, _ = await _file_turn(
            session_factory,
            monkeypatch,
            [],
            sandbox_allowed=False,
            conv_id=conv_id,
            uploads=[(b"hello", "text/plain", "a.txt")],
        )
    assert failed, "the clean-up never ran"
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    assert rollbacks_after_failure == []
    assert await _message_count(session_factory, conv_id) >= 1
    assert await _draft_text(session_factory, conv_id) == "present"


async def test_a_retry_keeps_the_draft(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=0)
    prompt = msgs[0]
    await svc.save_draft(user.id, conv.id, DRAFT)
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, retry_of=prompt.id),
        _Recorder(SupervisorResult(response="ok")),
    )
    assert ws.frames_of_type("error") == [] and len(ws.frames_of_type("response")) == 1
    assert await _draft_text(session_factory, conv.id) == "present"
    assert (
        len([m for m in await _fetch_messages(session_factory, conv.id) if m.role == "user"]) == 1
    )


async def test_a_continue_keeps_the_draft(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt = msgs[0]
    await svc.save_draft(user.id, conv.id, DRAFT)
    ws = await _turn(
        session_factory,
        user,
        _resume_frame(conv.id, prompt.id),
        _Recorder(SupervisorResult(response="All done.")),
    )
    assert ws.frames_of_type("error") == [] and len(ws.frames_of_type("response")) == 1
    assert await _draft_text(session_factory, conv.id) == "present"
    assert (
        len([m for m in await _fetch_messages(session_factory, conv.id) if m.role == "user"]) == 1
    )


async def test_a_draft_over_the_limit_is_refused_with_a_sentence(session_factory):
    from httpx import ASGITransport, AsyncClient

    from backend.auth.jwt import get_current_user
    from backend.constants import MAX_CONVERSATION_DRAFT_LENGTH
    from backend.main import create_app
    from backend.tests.integration.conftest import make_actor

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: make_actor(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/conversations/{conv.id}/draft",
            json={"text": "a" * (MAX_CONVERSATION_DRAFT_LENGTH + 1)},
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "That draft is too long to save (200,000 characters at most)."
