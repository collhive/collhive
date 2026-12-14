"""A permanent provider refusal ends a chat turn cleanly.

A ``ModelHTTPError`` with a permanent 4xx that survives the backup walk used
to fall into ``_process_turn``'s generic ``except Exception``: the employee
read "An internal error occurred" and the log got an ERROR with a ~150-line
traceback. It is now its own ``model_refused`` error: a generic employee text
(no provider text — it can hold account links), ↻ Retry kept, ONE WARNING
without a traceback, and the details in an ``llm_refused`` trace row written
where the walk ends.
"""

import logging
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.llm import Backup, run_agent_with_retry_fallback
from backend.constants import CONTEXT_TOO_LONG_DETAIL, MODEL_REFUSED_DETAIL
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.conversations import Conversation, Message
from backend.providers.refusal import without_links
from backend.services._conversations_crypto import decrypt_message_content
from backend.tests.fixtures.caplog_records import own_records
from backend.tests.integration.test_turn_error_audit import (
    ScriptedWebSocket,
    _dev_admin_conversation,
    _drain_background_tasks,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("one_retry_test_doubles", "persona_selection_held_live"),
]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEV_TOKEN = "dev"

from backend.tests.unit.test_model_refusal import GEMINI_402  # noqa: E402


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _refusing(name: str, status: int = 402, body: object = GEMINI_402) -> Backup:
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=status, model_name=name, body=body)

    return Backup(
        name=name, model=FunctionModel(fn, model_name=name), display_name=f"{name} (disp)"
    )


async def _walk(primary: str, backups: list[Backup]):
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((sequence, event_type, payload))

    seq = [5]
    with patch("backend.agents.llm.write_trace_event", side_effect=_write):
        with pytest.raises(ModelHTTPError) as caught:
            await run_agent_with_retry_fallback(
                Agent(_refusing(primary).model, output_type=str),
                "hello",
                backups=backups,
                audit_event_id=uuid.uuid4(),
                seq=seq,
                actor="subagent",
            )
    return caught.value, writes, seq


async def test_the_walk_traces_the_refusal_once_with_the_last_models_name():
    exc, writes, _ = await _walk("primary", [_refusing("backup-1")])
    refused = [(s, p) for s, t, p in writes if t == TraceEventType.LLM_REFUSED]
    assert len(refused) == 1
    sequence, payload = refused[0]
    assert payload == {
        "model": "backup-1",
        "model_display_name": "backup-1 (disp)",
        "status_code": 402,
        "provider_code": "RESOURCE_EXHAUSTED",
        "category": "billing",
        # Employees with Detailed view read this row: every link is replaced.
        "message": without_links(GEMINI_402["error"]["message"]).strip(),
    }
    assert "http" not in payload["message"] and "[link]" in payload["message"]
    assert exc.model_display_name == "backup-1 (disp)"  # type: ignore[attr-defined]
    # It took the next number of the turn's counter (5 was the fallback hop).
    assert sequence == 6


async def test_no_backup_names_the_primary():
    exc, writes, _ = await _walk("primary", [])
    [payload] = [p for _, t, p in writes if t == TraceEventType.LLM_REFUSED]
    assert payload["model"] == "primary" and payload["category"] == "billing"
    assert exc.model_display_name  # type: ignore[attr-defined]


async def test_a_temporary_or_unclassified_failure_writes_no_refused_row():
    # 429 never reaches here as a refusal (the retry engine owns it); a 500 is
    # a server error, not a refusal.
    _, writes, _ = await _walk("primary", [_refusing("b", status=500, body="boom")])
    assert [t for _, t, _ in writes if t == TraceEventType.LLM_REFUSED] == []


async def _chat_turn(session_factory, monkeypatch, exc):
    from backend.api import chat as chat_module

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    _, conv_id = await _dev_admin_conversation(session_factory)

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=exc)
    ws = ScriptedWebSocket({"message": "hello", "conversation_id": str(conv_id)})
    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()
    return ws, conv_id


async def test_a_refused_turn_ends_with_model_refused_and_one_warning(
    session_factory, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    exc = ModelHTTPError(status_code=402, model_name="gemini-3.8-flash", body=GEMINI_402)
    exc.model_display_name = "Gemini Flash"  # type: ignore[attr-defined]

    ws, conv_id = await _chat_turn(session_factory, monkeypatch, exc)

    [frame] = ws.frames_of_type("error")
    assert frame["code"] == "model_refused"
    assert frame["detail"] == MODEL_REFUSED_DETAIL
    assert frame["retryable"] is True
    # Never the provider's text — it can carry account links.
    assert "prepayment" not in frame["detail"] and "ai.studio" not in frame["detail"]
    async with session_factory() as db:
        reply = (
            await db.execute(
                select(Message).where(
                    Message.conversation_id == conv_id, Message.role == "assistant"
                )
            )
        ).scalar_one()
        conv = await db.get(Conversation, conv_id)
        # The stored reply is the generic text — no provider text, no links.
        stored = await decrypt_message_content(db, reply.content, conv.user_id)
    assert stored == MODEL_REFUSED_DETAIL
    assert "prepayment" not in stored and "http" not in stored

    refused = [r for r in caplog.records if "model refused the request" in r.getMessage()]
    assert len(refused) == 1
    [record] = refused
    assert record.levelno == logging.WARNING and not record.exc_info
    text = record.getMessage()
    for part in ("Gemini Flash", "402", "RESOURCE_EXHAUSTED", "billing", "prepayment credits"):
        assert part in text
    assert "https://ai.studio/projects" in text  # the log keeps the provider's full text
    # No ERROR record, no traceback anywhere for this turn.
    assert [r for r in own_records(caplog, "backend") if r.levelno >= logging.ERROR] == []
    assert [r for r in own_records(caplog, "backend") if r.exc_info] == []


async def test_a_provider_error_that_is_not_a_refusal_stays_internal(
    session_factory, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    exc = ModelHTTPError(status_code=500, model_name="m", body="boom")
    ws, _ = await _chat_turn(session_factory, monkeypatch, exc)
    [frame] = ws.frames_of_type("error")
    assert frame["code"] == "internal_error"
    assert frame["detail"] == "An internal error occurred"
    assert any(r.levelno == logging.ERROR and r.exc_info for r in own_records(caplog, "backend"))


async def test_a_conversation_over_the_context_window_ends_as_context_too_long(
    session_factory, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    body = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "prompt is too long: 250000 tokens > 200000 maximum",
        },
    }
    exc = ModelHTTPError(status_code=400, model_name="claude", body=body)
    ws, conv_id = await _chat_turn(session_factory, monkeypatch, exc)

    [frame] = ws.frames_of_type("error")
    assert frame["code"] == "context_too_long"
    assert frame["detail"] == CONTEXT_TOO_LONG_DETAIL
    assert frame["retryable"] is False
    async with session_factory() as db:
        reply = (
            await db.execute(
                select(Message).where(
                    Message.conversation_id == conv_id, Message.role == "assistant"
                )
            )
        ).scalar_one()
        conv = await db.get(Conversation, conv_id)
        assert await decrypt_message_content(db, reply.content, conv.user_id) == (
            CONTEXT_TOO_LONG_DETAIL
        )
    [record] = [r for r in caplog.records if "model refused the request" in r.getMessage()]
    assert record.levelno == logging.WARNING and not record.exc_info
    assert "category=too_long" in record.getMessage()
