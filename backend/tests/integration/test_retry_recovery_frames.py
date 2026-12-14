"""The backend half.

- `llm_retrying` / `llm_fallback` reach the client as a `recovery` frame
  whatever the Detailed view setting (the pending bubble's recovery line),
  carrying model names and status only; the full `trace_event` stays gated.
- `MessageOut.id`: a reloaded conversation can name its latest unanswered
  prompt in `retry_of`.
- `branch_conversation_from_run` copies a message's attachments with a
  strictly increasing `created_at` in source order.
"""

import json
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.automations import AutomationRun
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.services._conversations_persistence import (
    branch_conversation_from_run,
    persist_user_message,
    read_attachment_plaintext,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _get_conversation_detail,
    _make_conversation,
    _make_user,
    _run_turn,
    _set_detailed_view_mode,
)

pytestmark = [
    pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles"),
    pytest.mark.default_own_automation_persona,
]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
async def test_recovery_events_stream_with_detailed_view_off(session_factory):
    from backend.telemetry.writer import write_trace_event

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _set_detailed_view_mode(session_factory, "locked_off")
    secret = "PROMPT-TEXT-MUST-NOT-LEAK"

    async def _impl(**kwargs):
        aid = kwargs["audit_event_id"]
        write_trace_event(
            aid,
            0,
            TraceEventType.LLM_RETRYING,
            "subagent",
            {
                "model_name": "gpt-x",
                "model_display_name": "gpt-x",
                "status_code": 503,
                "attempt": 1,
                "max_attempts": 3,
                "wait_ms": 400,
                "retry_after_ms": 400,
                "wait_source": "exponential_jitter",
                "extra": secret,
            },
        )
        write_trace_event(
            aid,
            1,
            TraceEventType.LLM_FALLBACK,
            "subagent",
            {
                "from_model": "gpt-x",
                "to_model": "backup-y",
                "status_code": 503,
                "reason": "retry_exhausted",
                "extra": secret,
            },
        )
        return SupervisorResult(response="Answered by the backup.")

    ws, _audit_id = await _run_turn(session_factory, user, conv, _impl)

    # The event type only — plus, on a retry, its numbers:
    # no model name or status under locked_off.
    # Each names its turn, as `response` does.
    (turn_id,) = {f["turn_id"] for f in ws.frames_of_type("response")}
    assert ws.frames_of_type("recovery") == [
        {
            "type": "recovery",
            "event_type": "llm_retrying",
            "wait_ms": 400,
            "attempt": 1,
            "max_attempts": 3,
            "turn_id": turn_id,
        },
        {"type": "recovery", "event_type": "llm_fallback", "turn_id": turn_id},
    ]
    assert "gpt-x" not in json.dumps(ws.sent)
    # The ordinary trace channel stays gated, and nothing else leaks.
    assert ws.frames_of_type("trace_event") == []
    assert {f["type"] for f in ws.sent} == {"recovery", "response"}
    assert secret not in json.dumps(ws.sent)


@pytest.mark.asyncio
async def test_message_out_carries_the_stored_id(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _impl(**_kwargs):
        return SupervisorResult(response="hi")

    await _run_turn(session_factory, user, conv, _impl)

    detail = await _get_conversation_detail(user, conv.id)
    async with session_factory() as s:
        ids = (
            (
                await s.execute(
                    select(Message.id)
                    .where(Message.conversation_id == conv.id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
    assert [m.id for m in detail.messages] == list(ids)
    # The id is what a reloaded client names in `retry_of`.
    assert detail.messages[0].role == "user"


@pytest.mark.asyncio
async def test_a_branched_message_keeps_its_attachment_order(session_factory):
    """Source rows written before an earlier fix share one `created_at`, so
    their order is `(created_at, id)`. The branch copies get new random
    ids — without strictly increasing timestamps their order would be lost."""
    from datetime import UTC, datetime

    from backend.db.constants import AutomationRunStatus, AutomationTrigger, StorageBackend
    from backend.db.models.automations import Automation, AutomationInstance
    from backend.services._conversations_crypto import encrypt_attachment_data

    user = await _make_user(session_factory)
    source = await _make_conversation(session_factory, user.id)
    names = [f"page-{i}.png" for i in range(5)]
    tied = datetime.now(UTC)

    async with session_factory() as db:
        automation = Automation(user_id=user.id, display_name="Digest")
        db.add(automation)
        await db.flush()
        instance = AutomationInstance(
            blueprint_id=automation.id, user_id=user.id, conversation_id=source.id
        )
        db.add(instance)
        await db.flush()
        run = AutomationRun(
            instance_id=instance.id,
            trigger=AutomationTrigger.SCHEDULED,
            status=AutomationRunStatus.SUCCESS,
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        conv = await db.get(Conversation, source.id)
        msg = await persist_user_message(db, conv, "the run's prompt", automation_run_id=run_id)
        # Legacy rows: one shared created_at, ids ascending in upload order.
        for i, name in enumerate(names):
            db.add(
                MessageAttachment(
                    id=uuid.UUID(int=i + 1),
                    message_id=msg.id,
                    media_type="image/png",
                    data=await encrypt_attachment_data(db, name.encode(), user.id),
                    storage_backend=StorageBackend.POSTGRES.value,
                    byte_size=len(name),
                    filename=name,
                    created_at=tied,
                )
            )
        await db.commit()

    async with session_factory() as db:
        branched = await branch_conversation_from_run(
            db,
            source_conversation_id=source.id,
            automation_run_id=run_id,
            user_id=user.id,
            title="Branch",
            branched_from_automation_id=None,
        )
        branched_id = branched.id

    async with session_factory() as db:
        (new_msg,) = (
            (await db.execute(select(Message).where(Message.conversation_id == branched_id)))
            .scalars()
            .all()
        )
        rows = (
            (
                await db.execute(
                    select(MessageAttachment).where(MessageAttachment.message_id == new_msg.id)
                )
            )
            .scalars()
            .all()
        )
        assert len({r.created_at for r in rows}) == len(names)  # no ties
        # The order a retry reads them back in (`load_retry_target`).
        ordered = sorted(rows, key=lambda r: (r.created_at, r.id))
        plain = [await read_attachment_plaintext(db, r, user.id) for r in ordered]
    assert [r.filename for r in ordered] == names
    assert plain == [n.encode() for n in names]
