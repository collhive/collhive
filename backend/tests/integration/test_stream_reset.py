"""A final answer that drops mid-stream is regenerated once, after a
``stream_reset``.

The bug: ``run_agent_streaming``'s RETRY attempt wrapped every failure as
``LLMTransientError`` — including one after it had streamed chunks — so
``run_agent_streaming_fallback`` moved to the backup model and streamed the
backup's whole answer straight after the half-sentence already on the
client ("…Alpha, Beta, GamHere's an overview…").

Now a final answer that fails AFTER text reached the client is reset on the
client (``stream_reset``, awaited before any regenerated chunk), recorded
(``llm_stream_regenerated``) and written again ONCE, tools-free — on the
backup model when there is one, else the same model. A failed regeneration
ends the turn (``AnswerRegenerationFailedError`` -> ``answer_interrupted``):
never a second reset.

Two answer paths:
  (a) the tools-free synthesis stream — ``synthesise_tool_calls`` through
      ``run_agent_streaming_fallback`` (pydantic-ai ``FunctionModel``s);
  (b) a persona's own final answer — the tool loop (regenerated with
      ``_answer_from_gathered`` from the calls already made: no tool is
      dispatched again) and the tool-less run — driven through the real
      ``PersonaSubagent`` and, end to end, ``_process_turn``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from pydantic_ai.exceptions import ContentFilterError, ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.groups.base import PersonaSubagent, SubagentToolCall
from backend.agents.llm import (
    AnswerRegenerationFailedError,
    Backup,
    _stream_reset_cb,
    _text_chunk_cb,
)
from backend.agents.supervisor import synthesise_tool_calls
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_routing import (
    _make_model,
    _make_provider,
    _make_user,
    _trace_events,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _Mcp, _server

# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# A half-sentence, past the 120-character
# hold-back so the tool loop's streamer sends it live.
PARTIAL = "Here's a summary of your items: you hold five items, all in one list — Alpha, Beta, Gam"
LONG_PARTIAL = PARTIAL + " … and a few more words so the hold-back is passed for certain."
BACKUP_ANSWER = "Here's an overview of your items: Alpha, Beta, Gamma, Delta and Others."
SAME_ANSWER = "Your items: Alpha, Beta, Gamma, Delta and Others, all in one list."


def _dropped() -> httpx.RemoteProtocolError:
    return httpx.RemoteProtocolError("peer closed connection without sending complete message")


def _busy() -> ModelHTTPError:
    return ModelHTTPError(status_code=503, model_name="primary", body="busy")


# `stream_text(delta=True)` groups deltas over a 0.1 s window, so a stream
# that fails instantly would never have shown a chunk. A real dropped
# connection comes later; the fakes wait past the window before failing.
_PAST_DEBOUNCE_S = 0.15


async def _then_fail(exc: BaseException):
    await asyncio.sleep(_PAST_DEBOUNCE_S)
    raise exc


async def _yield_in_pieces(text: str, size: int = 15):
    for i in range(0, len(text), size):
        yield text[i : i + size]


class _Client:
    """What a chat client renders from the turn's frames: ``text_chunk``
    appends, ``stream_reset`` discards the streamed text (chat-core's
    rule). ``log`` keeps the order of everything received."""

    def __init__(self) -> None:
        self.text = ""
        self.log: list[tuple[str, ...]] = []
        self.resets: list[tuple[str, str]] = []

    async def chunk(self, text: str) -> None:
        self.log.append(("chunk", text))
        self.text += text

    async def reset(self, reason: str, model: str) -> None:
        self.log.append(("reset", reason, model))
        self.resets.append((reason, model))
        self.text = ""

    def __enter__(self) -> _Client:
        self._tokens = (_text_chunk_cb.set(self.chunk), _stream_reset_cb.set(self.reset))
        return self

    def __exit__(self, *exc: object) -> None:
        _text_chunk_cb.reset(self._tokens[0])
        _stream_reset_cb.reset(self._tokens[1])


# ---------------------------------------------------------------------------
# (a) the tools-free synthesis stream
# ---------------------------------------------------------------------------

_CALLS = [
    SubagentToolCall(
        skill_name=None,
        mcp_server_name="Inventory",
        mcp_tool="list_items",
        arguments={},
        tool_result={"items": ["Alpha", "Beta", "Gamma", "Delta", "Others"]},
    )
]


class _StreamScript:
    """A streaming ``FunctionModel`` playing one scripted behaviour per
    request: ``"busy"`` (503 before any text), ``"drop"`` (``PARTIAL`` then
    a dropped connection) or an answer string."""

    def __init__(self, name: str, steps: list[str]) -> None:
        self.name = name
        self.steps = list(steps)
        self.requests = 0

    def model(self) -> FunctionModel:
        async def sfn(messages: list[ModelMessage], info: AgentInfo):
            step = self.steps[self.requests]
            self.requests += 1
            if step == "busy":
                raise _busy()
            if step == "bad":  # a hard provider error, before any text
                raise ModelHTTPError(status_code=400, model_name=self.name, body="bad")
            if step == "drop400":  # the same error after text was shown
                async for piece in _yield_in_pieces(PARTIAL):
                    yield piece
                await _then_fail(ModelHTTPError(status_code=400, model_name=self.name, body="bad"))
            if step == "filter":  # the provider's content filter, after text
                async for piece in _yield_in_pieces(PARTIAL):
                    yield piece
                await _then_fail(ContentFilterError("content filtered"))
            if step == "drop":
                async for piece in _yield_in_pieces(PARTIAL):
                    yield piece
                await _then_fail(_dropped())
            async for piece in _yield_in_pieces(step):
                yield piece

        return FunctionModel(stream_function=sfn, model_name=self.name)


async def _synthesise(primary: _StreamScript, backup: _StreamScript | None, client: _Client):
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    with (
        client,
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        text = await synthesise_tool_calls(
            primary.model(),
            "what items do I have?",
            _CALLS,
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            backups=[Backup(name=backup.name, model=backup.model())] if backup is not None else [],
            actor="subagent",
        )
    return text, writes


def _types(writes: list[tuple]) -> list[TraceEventType]:
    return [w[0] for w in writes]


@pytest.mark.asyncio
async def test_retry_that_drops_after_text_is_reset_and_regenerated_never_doubled():
    """The primary returns 503 before any text, the
    retry streams half the answer and the connection drops. Before the fix the
    retry's failure was misread as "nothing streamed" and the backup's
    answer was appended to the half-sentence. Now: one ``stream_reset``,
    the backup writes the answer again, and the client shows only it."""
    primary = _StreamScript("primary", ["busy", "drop"])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    client = _Client()

    text, writes = await _synthesise(primary, backup, client)

    assert text == BACKUP_ANSWER
    # What the employee sees: the backup's answer only — never appended to
    # the half-sentence the dropped retry had shown.
    assert client.text == BACKUP_ANSWER
    assert client.resets == [("connection_dropped", "backup")]
    # The reset arrives after the partial text and before any regenerated chunk.
    reset_at = client.log.index(("reset", "connection_dropped", "backup"))
    assert "".join(e[1] for e in client.log[:reset_at] if e[0] == "chunk") == PARTIAL
    assert "".join(e[1] for e in client.log[reset_at + 1 :] if e[0] == "chunk") == BACKUP_ANSWER
    assert primary.requests == 2 and backup.requests == 1
    assert _types(writes) == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_STREAM_REGENERATED]
    payload = writes[1][1]
    assert payload["reason"] == "connection_dropped"
    assert payload["model"] == "backup"
    assert payload["to_model"] == "backup"
    assert payload["error"] == "RemoteProtocolError"


@pytest.mark.asyncio
async def test_first_attempt_dropping_mid_stream_resets_once_and_regenerates_once():
    primary = _StreamScript("primary", ["drop"])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    client = _Client()

    text, writes = await _synthesise(primary, backup, client)

    assert text == BACKUP_ANSWER
    assert client.resets == [("connection_dropped", "backup")]
    assert client.text == BACKUP_ANSWER
    # No retry of a stream that had shown text: one primary request.
    assert primary.requests == 1 and backup.requests == 1
    assert _types(writes) == [TraceEventType.LLM_STREAM_REGENERATED]


@pytest.mark.asyncio
async def test_a_failed_regeneration_ends_the_turn_with_no_second_reset():
    primary = _StreamScript("primary", ["drop"])
    backup = _StreamScript("backup", ["drop"])
    client = _Client()

    with pytest.raises(AnswerRegenerationFailedError) as exc_info:
        await _synthesise(primary, backup, client)

    assert isinstance(exc_info.value.__cause__, httpx.RemoteProtocolError)
    assert client.resets == [("connection_dropped", "backup")]
    assert primary.requests == 1 and backup.requests == 1


@pytest.mark.asyncio
async def test_without_a_backup_the_same_model_regenerates():
    primary = _StreamScript("primary", ["drop", SAME_ANSWER])
    client = _Client()

    text, writes = await _synthesise(primary, None, client)

    assert text == SAME_ANSWER
    assert client.resets == [("connection_dropped", "same")]
    assert client.text == SAME_ANSWER
    assert primary.requests == 2
    assert writes[-1][1]["model"] == "same"
    assert writes[-1][1]["to_model"] == "primary"


@pytest.mark.asyncio
async def test_a_model_error_mid_stream_is_reported_as_model_error():
    """A provider error after text (not a dropped connection) — still
    regenerated, with ``reason: model_error``."""

    class _Script(_StreamScript):
        def model(self) -> FunctionModel:
            async def sfn(messages, info):
                self.requests += 1
                if self.requests == 1:
                    async for piece in _yield_in_pieces(PARTIAL):
                        yield piece
                    await _then_fail(
                        ModelHTTPError(status_code=500, model_name="primary", body="oops")
                    )
                async for piece in _yield_in_pieces(SAME_ANSWER):
                    yield piece

            return FunctionModel(stream_function=sfn, model_name=self.name)

    primary = _Script("primary", [])
    client = _Client()

    text, writes = await _synthesise(primary, None, client)

    assert text == SAME_ANSWER
    assert client.resets == [("model_error", "same")]
    assert writes[-1][1]["status_code"] == 500


@pytest.mark.asyncio
async def test_an_error_that_is_not_the_models_is_never_regenerated():
    """Only a model failure is regenerated: anything else (a bug, the client
    gone) propagates unchanged, with no reset."""

    class _Script(_StreamScript):
        def model(self) -> FunctionModel:
            async def sfn(messages, info):
                self.requests += 1
                async for piece in _yield_in_pieces(PARTIAL):
                    yield piece
                await _then_fail(ValueError("not the model's"))

            return FunctionModel(stream_function=sfn, model_name=self.name)

    primary = _Script("primary", [])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    client = _Client()

    with pytest.raises(ValueError, match="not the model's"):
        await _synthesise(primary, backup, client)

    assert client.resets == []
    assert backup.requests == 0


@pytest.mark.asyncio
async def test_no_chunk_callback_means_nothing_was_shown_and_nothing_is_regenerated():
    """An automation or a nested consult streams to no one: a failure
    mid-answer showed nothing, so it is the ordinary pre-chunk case — the
    retry, then the backup (``llm_fallback``) — with no reset and no
    ``llm_stream_regenerated``."""
    primary = _StreamScript("primary", ["drop", "drop"])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        text = await synthesise_tool_calls(
            primary.model(),
            "q",
            _CALLS,
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            backups=[Backup(name="backup", model=backup.model())],
        )
    assert text == BACKUP_ANSWER
    assert _types(writes) == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]


@pytest.mark.asyncio
async def test_a_503_then_a_pre_chunk_400_still_reaches_the_backup():
    """The primary is busy (503), its retry fails hard (400)
    before any text. Nothing was shown, so the backup answers — as before,
    and as `run_agent_with_retry_fallback` does — with no reset."""
    primary = _StreamScript("primary", ["busy", "bad"])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    client = _Client()

    text, writes = await _synthesise(primary, backup, client)

    assert text == BACKUP_ANSWER
    assert client.text == BACKUP_ANSWER
    assert client.resets == []
    assert primary.requests == 2 and backup.requests == 1
    assert _types(writes) == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]
    assert writes[1][1]["reason"] == "model_error"
    assert writes[1][1]["status_code"] == 400


@pytest.mark.asyncio
async def test_a_post_chunk_400_never_moves_to_the_backup_silently():
    """The same 400 after text was shown: no `llm_fallback` (the backup
    never takes over under the partial text) — the answer is reset first,
    then regenerated."""
    primary = _StreamScript("primary", ["drop400"])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    client = _Client()

    text, writes = await _synthesise(primary, backup, client)

    assert TraceEventType.LLM_FALLBACK not in _types(writes)
    assert _types(writes) == [TraceEventType.LLM_STREAM_REGENERATED]
    assert client.resets == [("model_error", "backup")]
    reset_at = client.log.index(("reset", "model_error", "backup"))
    assert "".join(e[1] for e in client.log[:reset_at] if e[0] == "chunk") == PARTIAL
    assert text == client.text == BACKUP_ANSWER
    assert primary.requests == 1


@pytest.mark.asyncio
async def test_a_content_filter_stop_is_not_regenerated():
    """The provider's content filter stopped the answer after
    text — the same answer would be refused again, so no reset and no
    backup: the error propagates (chat ends the turn `content_filtered`)."""
    primary = _StreamScript("primary", ["filter"])
    backup = _StreamScript("backup", [BACKUP_ANSWER])
    client = _Client()

    with pytest.raises(ContentFilterError):
        await _synthesise(primary, backup, client)

    assert client.resets == []
    assert backup.requests == 0
    assert primary.requests == 1


# ---------------------------------------------------------------------------
# (b) the persona's own final answer — the tool loop
# ---------------------------------------------------------------------------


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


class _LoopModel:
    """A persona model for the tool loop. Inside the loop (function tools
    offered) its first request calls ``list_items``; its second streams
    ``LONG_PARTIAL`` and drops. A tools-free request (the regeneration from
    the gathered calls) answers ``answer`` — or drops too (``answer=None``).
    Records each tools-free request's user prompt."""

    def __init__(self, name: str, answer: str | None, *, loop: str = "call_then_drop") -> None:
        # `loop`: "call_then_drop" (above); "repeat" — every loop request
        # calls `list_items {}` again, so the repeat-call guard ends the
        # loop and the tools-free call answers; "drop_first" — the
        # first loop request answers with no call and drops.
        self.name = name
        self.answer = answer
        self.loop = loop
        self.loop_requests = 0
        self.free_prompts: list[str] = []
        self.free_system_prompts: list[str] = []

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            raise AssertionError("the persona run streams")

        async def sfn(messages: list[ModelMessage], info: AgentInfo):
            if not info.function_tools:
                last = messages[-1]
                assert isinstance(last, ModelRequest)
                self.free_prompts.append(
                    "\n".join(str(p.content) for p in last.parts if isinstance(p, UserPromptPart))
                )
                self.free_system_prompts.append(prompt_of(messages))
                if self.answer is None:
                    async for piece in _yield_in_pieces(LONG_PARTIAL):
                        yield piece
                    raise _dropped()
                async for piece in _yield_in_pieces(self.answer):
                    yield piece
                return
            self.loop_requests += 1
            if self.loop == "repeat" or (self.loop == "call_then_drop" and self.loop_requests == 1):
                yield {0: DeltaToolCall(name="list_items", json_args="{}")}
                return
            async for piece in _yield_in_pieces(LONG_PARTIAL):
                yield piece
            raise _dropped()

        return FunctionModel(fn, stream_function=sfn, model_name=self.name)


async def _loop_world(db: AsyncSession, *, with_backup: bool, tools: bool = True):
    provider = await _make_provider(db)
    primary = await _make_model(db, provider.id)
    backup = await _make_model(db, provider.id) if with_backup else None
    user = await _make_user(db)
    persona = await make_persona(
        db,
        model_id=primary.id,
        backup_model_id=backup.id if backup is not None else None,
        name=f"acc-{uuid.uuid4().hex[:8]}",
    )
    if tools:
        server = await _server(db, {"list_items": _READ})
        await attach_server(db, persona.id, server.id, None)
    await connect(db, user.id, persona.id)
    return user, persona, primary.id, (backup.id if backup is not None else None)


async def _run_loop(db, user, persona, models: dict[uuid.UUID, _LoopModel], client: _Client):
    mcp = _Mcp()

    async def _resolve(model_id, _db):
        return models[model_id].model()

    audit_event_id = uuid.uuid4()
    with (
        client,
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what items do I have?",
            db=db,
        )
    return result, mcp, audit_event_id


@pytest.mark.asyncio
async def test_tool_loop_answer_dropped_mid_stream_is_regenerated_from_the_gathered_calls(db):
    """The loop's final answer drops after text was shown. The tool is NOT
    dispatched again (the loop is not re-run); the backup writes the answer
    once more from the call already made, after one reset."""
    user, persona, primary_id, backup_id = await _loop_world(db, with_backup=True)
    primary = _LoopModel("primary", answer="unused")
    backup = _LoopModel("backup", answer=BACKUP_ANSWER)
    client = _Client()

    result, mcp, audit_event_id = await _run_loop(
        db, user, persona, {primary_id: primary, backup_id: backup}, client
    )

    assert mcp.dispatched == [("list_items", {})]
    assert primary.loop_requests == 2 and backup.loop_requests == 0
    assert primary.free_prompts == []
    assert len(backup.free_prompts) == 1
    assert "Tool call results gathered this turn" in backup.free_prompts[0]
    assert "Alpha" in backup.free_prompts[0]  # the gathered result itself
    assert result.final_text == BACKUP_ANSWER
    assert result.answer_streamed is True
    assert client.resets == [("connection_dropped", "backup")]
    assert client.text == BACKUP_ANSWER
    events = await _trace_events(db, audit_event_id)
    regenerated = [e for e in events if e.event_type == TraceEventType.LLM_STREAM_REGENERATED.value]
    assert len(regenerated) == 1
    assert regenerated[0].actor == "subagent"
    assert regenerated[0].payload["model"] == "backup"
    assert regenerated[0].payload["reason"] == "connection_dropped"
    # The row names the model whose stream dropped.
    assert regenerated[0].payload["from_model"] == "primary"
    assert regenerated[0].payload["to_model"] == "backup"
    # One dispatch, so exactly one tool_called row.
    assert [e.event_type for e in events].count(TraceEventType.TOOL_CALLED.value) == 1


@pytest.mark.asyncio
async def test_tool_loop_without_a_backup_regenerates_on_the_same_model(db):
    user, persona, primary_id, _ = await _loop_world(db, with_backup=False)
    primary = _LoopModel("primary", answer=SAME_ANSWER)
    client = _Client()

    result, mcp, _audit = await _run_loop(db, user, persona, {primary_id: primary}, client)

    assert mcp.dispatched == [("list_items", {})]
    assert primary.loop_requests == 2
    assert len(primary.free_prompts) == 1
    assert result.final_text == SAME_ANSWER
    assert client.resets == [("connection_dropped", "same")]
    assert client.text == SAME_ANSWER


@pytest.mark.asyncio
async def test_tool_loop_regeneration_failing_too_ends_the_turn_without_a_second_reset(db):
    user, persona, primary_id, backup_id = await _loop_world(db, with_backup=True)
    primary = _LoopModel("primary", answer="unused")
    backup = _LoopModel("backup", answer=None)  # drops too
    client = _Client()

    with pytest.raises(AnswerRegenerationFailedError):
        await _run_loop(db, user, persona, {primary_id: primary, backup_id: backup}, client)

    assert client.resets == [("connection_dropped", "backup")]
    assert primary.loop_requests == 2
    assert len(backup.free_prompts) == 1


@pytest.mark.asyncio
async def test_repeat_call_end_answer_dropped_mid_stream_is_regenerated(db):
    """The repeat-call guard ends the loop and its
    tools-free answer drops mid-stream. It is regenerated once on the
    backup from the gathered call: one dispatch, one reset, and the backup
    never runs the loop."""
    user, persona, primary_id, backup_id = await _loop_world(db, with_backup=True)
    primary = _LoopModel("primary", answer=None, loop="repeat")  # its answer drops
    backup = _LoopModel("backup", answer=BACKUP_ANSWER)
    client = _Client()

    result, mcp, audit_event_id = await _run_loop(
        db, user, persona, {primary_id: primary, backup_id: backup}, client
    )

    assert mcp.dispatched == [("list_items", {})]
    assert backup.loop_requests == 0
    assert len(primary.free_prompts) == 1 and len(backup.free_prompts) == 1
    assert "Tool call results gathered this turn" in backup.free_prompts[0]
    assert client.resets == [("connection_dropped", "backup")]
    assert client.text == BACKUP_ANSWER
    assert result.final_text == BACKUP_ANSWER
    events = await _trace_events(db, audit_event_id)
    regenerated = [e for e in events if e.event_type == TraceEventType.LLM_STREAM_REGENERATED.value]
    assert len(regenerated) == 1
    assert regenerated[0].payload["from_model"] == "primary"
    dedup = [e.payload["action"] for e in events if e.event_type == "tool_call_deduplicated"]
    assert dedup[-1] == "ended_loop"


@pytest.mark.asyncio
async def test_a_loop_that_made_no_call_regenerates_from_the_plain_message(db):
    """The loop's answer (no tool called) drops mid-stream.
    Nothing was gathered: the regeneration is a tools-free call with the
    plain message under the tool-less rules, on the same model (no
    backup), and the result is a direct answer with no calls."""
    user, persona, primary_id, _ = await _loop_world(db, with_backup=False)
    primary = _LoopModel("primary", answer=SAME_ANSWER, loop="drop_first")
    client = _Client()

    result, mcp, _audit = await _run_loop(db, user, persona, {primary_id: primary}, client)

    assert mcp.dispatched == []
    assert result.calls == []
    assert result.direct_answer == SAME_ANSWER
    assert result.final_text is None
    assert primary.loop_requests == 1
    assert primary.free_prompts == ["what items do I have?"]
    assert "Tool call results gathered" not in primary.free_system_prompts[0]
    assert "You have no tools for this task" in primary.free_system_prompts[0]
    assert client.resets == [("connection_dropped", "same")]
    assert client.text == SAME_ANSWER


# ---------------------------------------------------------------------------
# (b) end to end — a tool-less persona turn through `_process_turn`
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class _FreeModel:
    """A tool-less persona model: each request plays the next step —
    ``"drop"`` (``LONG_PARTIAL`` then a dropped connection) or an answer."""

    def __init__(self, steps: list[str]) -> None:
        self.steps = list(steps)
        self.requests = 0

    def model(self) -> FunctionModel:
        async def sfn(messages, info):
            step = self.steps[self.requests]
            self.requests += 1
            if step == "drop":
                async for piece in _yield_in_pieces(LONG_PARTIAL):
                    yield piece
                raise _dropped()
            if step == "filter":
                async for piece in _yield_in_pieces(LONG_PARTIAL):
                    yield piece
                raise ContentFilterError("content filtered")
            async for piece in _yield_in_pieces(step):
                yield piece

        return FunctionModel(stream_function=sfn)


async def _tool_less_turn(session_factory, primary: _FreeModel, backup: _FreeModel):
    from backend.api import chat as chat_module
    from backend.tests.fixtures.persona_access import conversation_selecting
    from backend.tests.integration.test_chat_streaming import (
        FakeWebSocket,
        _drain_background_tasks,
    )
    from backend.tests.integration.test_chat_streaming import _make_user as _committed_user

    user = await _committed_user(session_factory)
    async with session_factory() as s:
        provider = await _make_provider(s)
        primary_row = await _make_model(s, provider.id)
        backup_row = await _make_model(s, provider.id)
        persona = await make_persona(s, model_id=primary_row.id, backup_model_id=backup_row.id)
        await connect(s, user.id, persona.id)
        conv = await conversation_selecting(s, user.id, persona.id)
        await s.commit()
    by_id = {primary_row.id: primary, backup_row.id: backup}

    async def _resolve(model_id, _db):
        return by_id[model_id].model()

    ws = FakeWebSocket()
    client_turn_id = "turn-41"
    async with session_factory() as db:
        with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {
                    "message": "what items do I have?",
                    "conversation_id": str(conv.id),
                    "client_turn_id": client_turn_id,
                },
            )
    await _drain_background_tasks()
    return ws, client_turn_id


def _rendered(frames: list[dict]) -> str:
    """The client's bubble text from the turn's frames, in order."""
    text = ""
    for f in frames:
        if f.get("type") == "text_chunk":
            text += f["content"]
        elif f.get("type") == "stream_reset":
            text = ""
    return text


@pytest.mark.asyncio
async def test_turn_sends_one_stream_reset_then_only_the_regenerated_answer(session_factory):
    primary = _FreeModel(["drop"])
    backup = _FreeModel([BACKUP_ANSWER])

    ws, turn_id = await _tool_less_turn(session_factory, primary, backup)

    resets = ws.frames_of_type("stream_reset")
    assert resets == [
        {
            "type": "stream_reset",
            "turn_id": turn_id,
            "reason": "connection_dropped",
            "model": "backup",
        }
    ]
    assert ws.frames_of_type("error") == []
    assert ws.frames_of_type("response")[0]["content"] == BACKUP_ANSWER
    assert _rendered(ws.sent) == BACKUP_ANSWER
    reset_at = ws.sent.index(resets[0])
    assert "".join(
        f["content"] for f in ws.sent[:reset_at] if f.get("type") == "text_chunk"
    ).startswith(LONG_PARTIAL[:40])
    assert primary.requests == 1 and backup.requests == 1


@pytest.mark.asyncio
async def test_turn_whose_regeneration_fails_ends_with_answer_interrupted(session_factory):
    primary = _FreeModel(["drop"])
    backup = _FreeModel(["drop"])

    ws, _turn_id = await _tool_less_turn(session_factory, primary, backup)

    assert len(ws.frames_of_type("stream_reset")) == 1
    errors = ws.frames_of_type("error")
    assert len(errors) == 1
    assert errors[0]["code"] == "answer_interrupted"
    assert errors[0]["retryable"] is True
    assert ws.frames_of_type("response") == []
    assert primary.requests == 1 and backup.requests == 1


async def _trace_rows(session_factory, event_type: str) -> list[Any]:
    from backend.db.models.governance import AgentTraceEvent

    async with session_factory() as s:
        return list(
            (
                await s.execute(
                    select(AgentTraceEvent).where(AgentTraceEvent.event_type == event_type)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_the_regeneration_is_recorded_in_the_audit_trail(session_factory):
    """The `llm_stream_regenerated` row lands in `audit_trace_events` (the
    widened CHECK, migration 0122)."""
    before = {r.id for r in await _trace_rows(session_factory, "llm_stream_regenerated")}
    await _tool_less_turn(session_factory, _FreeModel(["drop"]), _FreeModel([BACKUP_ANSWER]))
    rows = await _trace_rows(session_factory, "llm_stream_regenerated")
    # The new row by id: the query has no order, so rows[-1] can be an
    # earlier test's row (it failed a pre-push run that way).
    (new,) = [r for r in rows if r.id not in before]
    assert new.payload["model"] == "backup"


@pytest.mark.asyncio
async def test_a_content_filter_stop_ends_the_turn_as_content_filtered(session_factory):
    """No reset, no regeneration — the turn ends
    with a non-retryable `content_filtered` error (the same prompt would be
    filtered again)."""
    primary = _FreeModel(["filter"])
    backup = _FreeModel([BACKUP_ANSWER])

    ws, _turn_id = await _tool_less_turn(session_factory, primary, backup)

    assert ws.frames_of_type("stream_reset") == []
    errors = ws.frames_of_type("error")
    assert len(errors) == 1
    assert errors[0]["code"] == "content_filtered"
    assert errors[0]["retryable"] is False
    assert "content filter" in errors[0]["detail"]
    assert primary.requests == 1 and backup.requests == 0
