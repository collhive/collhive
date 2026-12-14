"""The ``suggest_next_prompt`` built-in tool (decision 2026-10-21).

Covered: registry and classification; the text rules (one line, trimmed,
capped, empty refused); last call wins; it counts like any tool call (the
persona's hard limit); the records keep no suggestion text; it is not offered
in an automation step; the stored answer carries it encrypted and a reload
returns it only on the conversation's latest message.
"""

from __future__ import annotations

import asyncio
import base64
import os
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.automation_ctx import ceiling_context, consult_nested_ctx
from backend.builtin_tools.registry import REGISTRY, builtin_manifest
from backend.constants import BUILTIN_SUGGESTED_PROMPT_MAX_CHARS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    BuiltinTool,
    MaxAutonomy,
)
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.environments.context import OutputCollector, output_collector
from backend.mcp_client.mutating import infer_mutating
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import persist_assistant_message
from backend.telemetry import writer
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_builtin_skill_tools import (  # noqa: F401
    _retry_text,
    _run,
    _turn,
    _world,
)
from backend.tests.integration.test_environment_sessions_persona import _call, _script

pytestmark = pytest.mark.asyncio

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


_MARKER = "SECRET-SUGGESTION-9c1e"
TOOL = "suggest_next_prompt"


def _names(seen) -> set[str]:
    return {t.name for t in seen[0][1].function_tools}


# --- registry ----------


async def test_registered_read_only_and_not_destructive(db):
    assert BuiltinTool.SUGGEST_NEXT_PROMPT in REGISTRY
    entry = {t["name"]: t for t in builtin_manifest()["tools"]}[TOOL]
    assert entry["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert "at most once" in entry["description"]
    w = await _world(db)
    assert await infer_mutating(db, w.builtin.id, TOOL) is False


# --- text rules ----------


async def test_the_text_is_one_trimmed_line(db):
    w = await _world(db)
    collector = OutputCollector()
    with output_collector(collector):
        result = await _run(db, w, TOOL, {"prompt": "  Show me\n the   Q3\r\n\tnumbers \n"})
    assert result["status"] == "suggested" and result["chars"] == len("Show me the Q3 numbers")
    assert collector.suggested_prompt == "Show me the Q3 numbers"
    assert _MARKER not in str(result)


async def test_empty_too_long_and_non_string_are_refused_with_a_clear_sentence(db):
    w = await _world(db)
    collector = OutputCollector()
    with output_collector(collector):
        for bad in ("", "  \n\t ", None):
            msg = await _retry_text(db, w, TOOL, {"prompt": bad} if bad is not None else {})
            assert "prompt must not be empty" in msg or "prompt must be a string" in msg
        too_long = "x" * (BUILTIN_SUGGESTED_PROMPT_MAX_CHARS + 1)
        msg = await _retry_text(db, w, TOOL, {"prompt": too_long})
        assert str(BUILTIN_SUGGESTED_PROMPT_MAX_CHARS) in msg
        assert "prompt must be a string" in await _retry_text(db, w, TOOL, {"prompt": 5})
        assert collector.suggested_prompt is None  # a refusal sets nothing
        exact = "y" * BUILTIN_SUGGESTED_PROMPT_MAX_CHARS
        await _run(db, w, TOOL, {"prompt": exact})
        assert collector.suggested_prompt == exact
    # Outside a turn (no collector) there is nowhere to deliver it.
    with pytest.raises(ModelRetry):
        await _run(db, w, TOOL, {"prompt": "hi"})


# --- in a turn ----------


async def test_the_last_call_wins_and_it_counts_like_any_tool_call(db):
    w = await _world(db)
    model, seen = _script(
        _call(TOOL, prompt="first idea"),
        _call(TOOL, prompt="second\nidea"),
        ModelResponse(parts=[TextPart("answer")]),
    )
    result, _audit, collector = await _turn(db, w, model)
    assert TOOL in _names(seen)
    assert collector.suggested_prompt == "second idea"
    assert len(result.calls) == 2


async def test_the_personas_hard_limit_counts_it(db):
    # `_turn` runs the subagent with no budget, so the persona's AUTOMATION
    # step limit is the one that applies, not the chat one.
    w = await _world(db)
    w.p.automation_tool_call_hard_limit = 2
    await db.flush()
    model, _seen = _script(
        _call(TOOL, prompt="one"),
        _call(TOOL, prompt="two"),
        _call(TOOL, prompt="three"),
        ModelResponse(parts=[TextPart("answer")]),
        ModelResponse(parts=[TextPart("answer")]),
    )
    _result, _audit, collector = await _turn(db, w, model)
    assert collector.suggested_prompt == "two"


async def test_no_record_holds_the_suggestion_text(db):
    w = await _world(db)
    model, _ = _script(
        _call(TOOL, prompt=f"{_MARKER} please continue"),
        ModelResponse(parts=[TextPart("Here is your answer.")]),
    )
    frames: list[Any] = []

    async def stream_cb(event_type, sequence, actor, payload, ts=None):
        frames.append(payload)

    token = writer._trace_stream_cb.set(stream_cb)
    try:
        result, audit_id, collector = await _turn(db, w, model)
        await asyncio.sleep(0)
    finally:
        writer._trace_stream_cb.reset(token)
    assert collector.suggested_prompt == f"{_MARKER} please continue"
    events = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(steps) == 1
    for record in (
        str(frames),
        str([e.payload for e in events]),
        str([(s.arguments, s.response_summary) for s in steps]),
        str([c.arguments for c in result.calls]),
    ):
        assert _MARKER not in record
    assert steps[0].arguments == {"prompt_chars": len(f"{_MARKER} please continue")}
    assert "suggested" in str(steps[0].response_summary)


# --- not in an automation step ----------


async def test_an_automation_step_is_not_offered_the_tool(db):
    w = await _world(db)
    for ceiling in (MaxAutonomy.READ_ONLY, MaxAutonomy.UNRESTRICTED):
        model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
        _result, _audit, collector = await _turn(db, w, model, ceiling=ceiling)
        assert TOOL not in _names(seen), ceiling
        assert collector.suggested_prompt is None
    # Control: the same persona in chat is offered it.
    model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
    await _turn(db, w, model)
    assert TOOL in _names(seen)


async def test_the_handler_itself_refuses_under_a_ceiling(db):
    w = await _world(db)
    with output_collector(OutputCollector()):
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            assert "nobody to accept" in await _retry_text(db, w, TOOL, {"prompt": "hi"})


# --- not in a nested consult run ----------


async def test_a_nested_consult_run_is_not_offered_the_tool_and_the_handler_refuses(db):
    w = await _world(db)
    token = consult_nested_ctx.set(True)
    try:
        model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
        _result, _audit, collector = await _turn(db, w, model)
        assert TOOL not in _names(seen)
        assert collector.suggested_prompt is None
        c = OutputCollector()
        with output_collector(c):
            assert "nobody to accept" in await _retry_text(db, w, TOOL, {"prompt": "hi"})
        assert c.suggested_prompt is None
    finally:
        consult_nested_ctx.reset(token)


# --- never the turn's "last tool call" ----------

_PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8).decode()
_IMAGE_RESULT = {
    "content": [
        {"type": "text", "text": "rendered"},
        {"type": "image", "data": _PNG_B64, "mimeType": "image/png"},
    ]
}


async def test_the_suggestion_is_not_the_last_call_for_the_images_and_the_audit_fields(db):
    w = await _world(db)

    async def _mcp(*args: Any, **kwargs: Any) -> Any:
        return _IMAGE_RESULT

    model, _seen = _script(
        _call("peek"),
        _call(TOOL, prompt="make it bigger"),
        ModelResponse(parts=[TextPart("Here it is.")]),
    )
    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp):
        result, _audit, collector = await _turn(db, w, model)
    assert [c.mcp_tool for c in result.calls] == ["peek", TOOL]
    assert result.mcp_tool == "peek"
    assert result.mcp_server_name == w.srv.display_name
    assert result.arguments == {}
    assert result.tool_result == _IMAGE_RESULT
    assert collector.suggested_prompt == "make it bigger"


async def test_the_suggestion_alone_still_works_and_stays_the_singular_result(db):
    w = await _world(db)
    model, _seen = _script(
        _call(TOOL, prompt="go on"),
        ModelResponse(parts=[TextPart("answer")]),
    )
    result, _audit, collector = await _turn(db, w, model)
    assert result.mcp_tool == TOOL
    assert collector.suggested_prompt == "go on"
    assert result.final_text == "answer"


# --- stored encrypted, returned only on the latest message ----------


async def test_the_answer_stores_it_encrypted_and_a_reload_offers_it_on_the_latest_only(db):
    from unittest.mock import patch

    from backend.services import conversations as conv_svc

    w = await _world(db)
    conv = Conversation(user_id=w.owner.id)
    db.add(conv)
    await db.flush()
    first = await persist_assistant_message(db, conv, "first answer", suggested_prompt=_MARKER)
    raw = (
        await db.execute(
            text("SELECT suggested_prompt FROM messages WHERE id = :i"), {"i": first.id}
        )
    ).scalar_one()
    assert _MARKER.encode() not in bytes(raw)
    assert await decrypt_message_content(db, raw, w.owner.id) == _MARKER

    plain = await persist_assistant_message(db, conv, "second answer")
    assert plain.suggested_prompt is None

    with patch("backend.services.conversations.session", _session_of(db)):
        detail = await conv_svc.get_conversation_detail(w.owner.id, conv.id)
    # The first answer is no longer the latest message: no suggestion on it.
    assert [m.suggested_prompt for m in detail.messages] == [None, None]

    last = await persist_assistant_message(db, conv, "third", suggested_prompt="and then?")
    with patch("backend.services.conversations.session", _session_of(db)):
        detail = await conv_svc.get_conversation_detail(w.owner.id, conv.id)
    assert [m.suggested_prompt for m in detail.messages] == [None, None, "and then?"]
    assert last.id == detail.messages[-1].id


def _session_of(db):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _s():
        yield db

    return _s
