"""Continue a failed chat turn from where it stopped, through the chat socket
what a failed turn stores, the `error` frame and read API flag
that offer Continue, the `resume_of` frame, its refusals, and the stored set's
life cycle.

Drives the real ``_process_turn`` on committed sessions (the harness of
``test_retry_of.py``). Most tests replace ``Supervisor.run`` by a script that
fills the turn's ``TurnGathered`` the way the engine does; the last test runs
the REAL ``Supervisor`` / ``PersonaSubagent`` tool loop end to end on a
``FunctionModel`` (the engine on its own: ``test_resume_failed_turn_engine.py``).
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.groups.base import SubagentToolCall, turn_dispatched_writes
from backend.agents.llm import LLMTransientError
from backend.agents.resume import ResumeState, turn_gathered
from backend.agents.supervisor import SupervisorResult
from backend.constants import RESUME_NOT_ALLOWED_DETAIL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.oauth.consent import OAuthConsentRequired
from backend.services._conversations_crypto import decrypt_message_content
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _WRITE, _world
from backend.tests.integration.test_retry_of import _frame, _oauth_server, _Recorder, _turn

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
PERSONA_ID = uuid.uuid4()
PROMPT = "import this statement please"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def _gathered_call(i: int, result: Any = None) -> SubagentToolCall:
    return SubagentToolCall(
        skill_name=None,
        mcp_server_name="Inventory",
        mcp_server_id=uuid.uuid4(),
        mcp_tool=f"tool_{i}",
        arguments={"n": i},
        tool_result=result if result is not None else {"ok": i},
        tool_name=f"tool_{i}",
        tool_call_id=f"call_{i}",
    )


def _fail_after(n_new: int, exc: BaseException, *, first_index: int = 0):
    """A ``Supervisor.run`` that gathers *n_new* calls (after any it was
    resumed with) and then raises *exc* - the engine's bookkeeping, scripted."""

    async def _impl(**kwargs):
        gathered = turn_gathered.get()
        assert gathered is not None
        resume: ResumeState | None = kwargs.get("resume")
        gathered.persona_id = resume.persona_id if resume else PERSONA_ID
        gathered.skill_id = resume.skill_id if resume else None
        seeded = (
            [
                SubagentToolCall(
                    skill_name=c.skill_name,
                    mcp_server_name=c.mcp_server_name,
                    mcp_server_id=c.mcp_server_id,
                    mcp_tool=c.mcp_tool,
                    arguments=c.arguments,
                    tool_result=c.result,
                    tool_name=c.tool_name,
                    tool_call_id=c.tool_call_id,
                )
                for c in resume.calls
            ]
            if resume
            else []
        )
        gathered.calls = [
            *seeded,
            *(_gathered_call(first_index + i) for i in range(n_new)),
        ]
        gathered.position_ref = [len(gathered.calls)]
        raise exc

    return _impl


def _transient() -> LLMTransientError:
    return LLMTransientError(model_name="m", status_code=503, attempts=2)


async def _stored_state(maker, user_id, message: Message) -> ResumeState | None:
    async with maker() as s:
        row = await s.get(Message, message.id)
        if row is None or row.resume_state is None:
            return None
        return ResumeState.loads(await decrypt_message_content(s, row.resume_state, user_id))


async def _failed_prompt(maker, n_calls: int = 2, exc: BaseException | None = None):
    user = await _make_user(maker)
    conv = await _make_conversation(maker, user.id)
    ws = await _turn(maker, user, _frame(conv.id), _fail_after(n_calls, exc or _transient()))
    return user, conv, ws, await _fetch_messages(maker, conv.id)


def _resume_frame(conv_id, prompt_id, **extra) -> dict:
    return {"message": "", "conversation_id": str(conv_id), "resume_of": str(prompt_id), **extra}


# --- a failed turn keeps its tool calls ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_retryable_failure_after_tool_calls_stores_them_encrypted(session_factory):
    user, conv, ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt, reply = msgs
    [error] = ws.frames_of_type("error")
    assert error["code"] == "llm_transient"
    assert error["retryable"] is True
    assert error["can_continue"] is True
    assert error["user_message_id"] == str(prompt.id)

    # On the error reply, encrypted with the user's key like its content: the
    # stored bytes hold no plaintext of the calls.
    async with session_factory() as s:
        raw = (await s.get(Message, reply.id)).resume_state
        assert raw is not None
        assert b"tool_0" not in raw and b"Inventory" not in raw
    state = await _stored_state(session_factory, user.id, reply)
    assert state is not None
    assert state.persona_id == PERSONA_ID
    assert [c.tool_name for c in state.calls] == ["tool_0", "tool_1"]
    assert state.calls_made == 2
    # Only the error reply carries one; the prompt does not.
    assert await _stored_state(session_factory, user.id, prompt) is None

    # The read API offers Continue next to Retry on the latest prompt.
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry is not None and retry.allowed is True and retry.can_continue is True


@pytest.mark.asyncio
async def test_a_failure_before_any_tool_call_offers_only_retry(session_factory):
    user, conv, ws, msgs = await _failed_prompt(session_factory, n_calls=0)
    [error] = ws.frames_of_type("error")
    assert error["retryable"] is True and not error.get("can_continue")
    assert await _stored_state(session_factory, user.id, msgs[1]) is None
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry is not None and retry.allowed is True and retry.can_continue is False


@pytest.mark.asyncio
async def test_a_failure_no_second_try_fixes_stores_nothing(session_factory):
    user, conv, ws, msgs = await _failed_prompt(
        session_factory, n_calls=2, exc=ContentFilterError("filtered")
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "content_filtered"
    assert error["retryable"] is False and not error.get("can_continue")
    assert await _stored_state(session_factory, user.id, msgs[1]) is None


@pytest.mark.asyncio
async def test_a_set_too_large_to_keep_is_not_stored_and_continue_is_not_offered(
    session_factory,
):
    with patch("backend.agents.resume.RESUME_STATE_MAX_CHARS", 10):
        user, conv, ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    [error] = ws.frames_of_type("error")
    assert error["retryable"] is True and not error.get("can_continue")
    assert await _stored_state(session_factory, user.id, msgs[1]) is None
    # The error reply itself is stored as always.
    assert len(msgs) == 2


# --- the resume_of frame --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_of_replays_the_stored_calls_and_stores_the_answer(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt, failed_reply = msgs
    stored = await _stored_state(session_factory, user.id, failed_reply)

    recorder = _Recorder(SupervisorResult(response="All done."))
    ws = await _turn(session_factory, user, _resume_frame(conv.id, prompt.id), recorder)

    assert ws.frames_of_type("error") == []
    [response] = ws.frames_of_type("response")
    assert response["content"] == "All done."
    [call] = recorder.calls
    # The stored prompt, with a history that stops before it - and the stored
    # set handed to the engine as it was kept.
    assert call["message"] == PROMPT
    assert call["message_history"] == []
    assert call["resume"] == stored

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant", "assistant"]
    assert await decrypt_msg(session_factory, user.id, msgs[2]) == "All done."
    # Answered: the failed attempt's calls are dropped, and nothing is offered.
    assert await _stored_state(session_factory, user.id, failed_reply) is None
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.retry for m in detail.messages if m.role == "user"][-1].allowed is False
    ws = await _turn(session_factory, user, _resume_frame(conv.id, prompt.id), _Recorder())
    assert [f["code"] for f in ws.frames_of_type("error")] == ["resume_not_allowed"]


async def decrypt_msg(maker, user_id, message: Message) -> str:
    async with maker() as s:
        return await decrypt_message_content(s, message.content, user_id)


@pytest.mark.asyncio
async def test_a_resume_that_fails_again_stores_the_combined_set(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt, first_reply = msgs

    ws = await _turn(
        session_factory,
        user,
        _resume_frame(conv.id, prompt.id),
        _fail_after(1, _transient(), first_index=2),
    )
    [error] = ws.frames_of_type("error")
    assert error["can_continue"] is True and error["user_message_id"] == str(prompt.id)

    msgs = await _fetch_messages(session_factory, conv.id)
    second_reply = msgs[-1]
    combined = await _stored_state(session_factory, user.id, second_reply)
    assert combined is not None
    assert [c.tool_name for c in combined.calls] == ["tool_0", "tool_1", "tool_2"]
    assert combined.calls_made == 3

    # The newest reply's set is the one continued: a third attempt gets all three.
    recorder = _Recorder(SupervisorResult(response="Finished."))
    await _turn(session_factory, user, _resume_frame(conv.id, prompt.id), recorder)
    assert [c.tool_name for c in recorder.calls[0]["resume"].calls] == [
        "tool_0",
        "tool_1",
        "tool_2",
    ]
    # ...and both failed replies' sets are dropped once it is answered.
    assert await _stored_state(session_factory, user.id, first_reply) is None
    assert await _stored_state(session_factory, user.id, second_reply) is None


@pytest.mark.asyncio
async def test_a_resume_that_fails_with_a_code_no_retry_fixes_offers_neither(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt = msgs[0]
    ws = await _turn(
        session_factory,
        user,
        _resume_frame(conv.id, prompt.id),
        _fail_after(0, ContentFilterError("filtered")),
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "content_filtered" and not error.get("can_continue")
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry is not None and retry.allowed is False and retry.can_continue is False


@pytest.mark.asyncio
async def test_a_plain_retry_that_succeeds_drops_the_stored_calls(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt, failed_reply = msgs
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, retry_of=prompt.id),
        _Recorder(SupervisorResult(response="Fresh start.")),
    )
    assert ws.frames_of_type("error") == []
    assert await _stored_state(session_factory, user.id, failed_reply) is None


# --- refusals --------------------------------------------------------------------------------


async def _refused(maker, user, frame, *, expect_stored_unchanged_for: Message | None = None):
    ws = await _turn(maker, user, frame, _Recorder())
    [error] = ws.frames_of_type("error")
    assert error["code"] == "resume_not_allowed"
    assert error["detail"] == RESUME_NOT_ALLOWED_DETAIL
    assert error["retryable"] is False
    return ws


@pytest.mark.asyncio
async def test_a_prompt_whose_attempt_kept_no_calls_cannot_be_continued(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=0)
    before = await _fetch_messages(session_factory, conv.id)
    await _refused(session_factory, user, _resume_frame(conv.id, msgs[0].id))
    # Nothing stored, nothing claimed: a Retry still works.
    assert len(await _fetch_messages(session_factory, conv.id)) == len(before)
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, retry_of=msgs[0].id),
        _Recorder(SupervisorResult(response="ok")),
    )
    assert ws.frames_of_type("error") == []


@pytest.mark.asyncio
async def test_only_the_latest_prompt_can_be_continued(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    await _turn(
        session_factory,
        user,
        _frame(conv.id, message="a newer question"),
        _Recorder(SupervisorResult(response="newer answer")),
    )
    await _refused(session_factory, user, _resume_frame(conv.id, msgs[0].id))


@pytest.mark.asyncio
async def test_resume_of_needs_a_conversation_a_real_prompt_and_not_retry_of(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    # No conversation.
    await _refused(session_factory, user, {"message": "", "resume_of": str(msgs[0].id)})
    # A prompt id that is not this conversation's (here: the reply's id).
    await _refused(session_factory, user, _resume_frame(conv.id, msgs[1].id))
    await _refused(session_factory, user, _resume_frame(conv.id, uuid.uuid4()))
    # Not together with retry_of; a malformed id.
    ws = await _turn(
        session_factory,
        user,
        {**_resume_frame(conv.id, msgs[0].id), "retry_of": str(msgs[0].id)},
        _Recorder(),
    )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["invalid_input"]
    ws = await _turn(
        session_factory, user, {**_resume_frame(conv.id, msgs[0].id), "resume_of": "x"}, _Recorder()
    )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["invalid_input"]
    # The stored set survived every refusal.
    assert await _stored_state(session_factory, user.id, msgs[1]) is not None


@pytest.mark.asyncio
async def test_another_users_conversation_cannot_be_continued(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    stranger = await _make_user(session_factory)
    ws = await _turn(session_factory, stranger, _resume_frame(conv.id, msgs[0].id), _Recorder())
    assert [f["code"] for f in ws.frames_of_type("error")] == ["not_found"]
    assert await _stored_state(session_factory, user.id, msgs[1]) is not None


@pytest.mark.asyncio
async def test_a_prompt_that_may_still_be_running_cannot_be_continued(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    # Another attempt holds the claim with a fresh heartbeat.
    async with session_factory() as s:
        await s.execute(
            text(
                "UPDATE messages SET heartbeat_at = clock_timestamp(), heartbeat_ended = false "
                "WHERE id = :i"
            ),
            {"i": msgs[0].id},
        )
        await s.commit()
    await _refused(session_factory, user, _resume_frame(conv.id, msgs[0].id))
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry is not None and retry.running is True and retry.can_continue is False


@pytest.mark.asyncio
async def test_an_unreadable_stored_set_refuses_the_resume_and_leaves_retry(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    async with session_factory() as s:
        row = await s.get(Message, msgs[1].id)
        row.resume_state = b"garbage that is not a pgcrypto payload"
        await s.commit()
    await _refused(session_factory, user, _resume_frame(conv.id, msgs[0].id))
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, retry_of=msgs[0].id),
        _Recorder(SupervisorResult(response="ok")),
    )
    assert ws.frames_of_type("error") == []


@pytest.mark.asyncio
async def test_a_resume_claims_the_prompt_like_a_retry(session_factory):
    """The heartbeat claim is taken and ended around a resumed turn, as a
    retry's: while it runs the prompt reads as running, after it the attempt
    has ended."""
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    seen: dict[str, Any] = {}

    async def _during(**kwargs):
        async with session_factory() as s:
            row = await s.get(Message, msgs[0].id)
            seen["claimed"] = row.heartbeat_at is not None and row.heartbeat_ended is False
        return SupervisorResult(response="done")

    await _turn(session_factory, user, _resume_frame(conv.id, msgs[0].id), _during)
    assert seen["claimed"] is True
    async with session_factory() as s:
        assert (await s.get(Message, msgs[0].id)).heartbeat_ended is True


# --- the whole chain on the real engine -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_fails_after_tool_calls_and_is_continued_without_running_them_again(
    session_factory,
):
    """The incident: a tool loop made calls, then the next model call raised an
    unexpected error ("An internal error occurred"). Continue replays the calls
    to the model - the MCP transport is not called for them again - lets it make
    one more, and stores its answer."""
    async with session_factory() as s:
        w, persona = await _world(s, {"list_items": _READ, "get_balance": _READ, "move": _WRITE})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        user = w.user

    dispatched: list[tuple[str, dict]] = []

    async def _mcp(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append((tool_name, dict(arguments)))
        return {"tool": tool_name, "ok": True}

    seen_requests: list[list[ModelMessage]] = []

    def _model(script: list[tuple[str, dict]], *, then_fail: bool, answer: str = "Done."):
        n = [0]

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content=answer)])
            seen_requests.append(list(messages))
            i = n[0]
            n[0] += 1
            if i < len(script):
                name, args = script[i]
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            if then_fail:
                raise RuntimeError("openrouter returned an unparseable body")
            return ModelResponse(parts=[TextPart(content=answer)])

        return FunctionModel(fn)

    async def _turn_with(model, frame):
        from backend.api import chat as chat_module

        async def _resolve(model_id, _db):
            return model

        ws = FakeWebSocket()
        async with session_factory() as db:
            with (
                patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
                patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
            ):
                await chat_module._process_turn(ws, user, db, frame)
        await _drain_background_tasks()
        return ws

    failing = _model([("list_items", {}), ("get_balance", {"id": 1})], then_fail=True)
    ws = await _turn_with(failing, {"message": PROMPT, "conversation_id": str(conv.id)})
    [error] = ws.frames_of_type("error")
    assert error["code"] == "internal_error"
    assert error["retryable"] is True and error["can_continue"] is True
    assert dispatched == [("list_items", {}), ("get_balance", {"id": 1})]
    msgs = await _fetch_messages(session_factory, conv.id)
    prompt, failed_reply = msgs
    stored = await _stored_state(session_factory, user.id, failed_reply)
    assert stored is not None and [c.tool_name for c in stored.calls] == [
        "list_items",
        "get_balance",
    ]
    assert stored.persona_id == persona.id

    resumed = _model([("move", {"amount": 5})], then_fail=False, answer="Moved 5.")
    ws = await _turn_with(resumed, _resume_frame(conv.id, prompt.id))
    assert ws.frames_of_type("error") == []
    [response] = ws.frames_of_type("response")
    assert response["content"] == "Moved 5."
    # Only the new call reached the MCP server.
    assert dispatched[2:] == [("move", {"amount": 5})]
    assert len(dispatched) == 3
    # The model was shown the earlier calls as tool messages, then carried on.
    first = seen_requests[-2]  # the resumed run's first request
    kinds = [
        type(p).__name__
        for m in first
        for p in m.parts
        if not type(p).__name__ == "SystemPromptPart"
    ]
    assert kinds == [
        "UserPromptPart",
        "ToolCallPart",
        "ToolReturnPart",
        "ToolCallPart",
        "ToolReturnPart",
        "UserPromptPart",
    ]
    assert isinstance(first[0].parts[-1], UserPromptPart)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant", "assistant"]
    assert await decrypt_msg(session_factory, user.id, msgs[2]) == "Moved 5."
    assert await _stored_state(session_factory, user.id, failed_reply) is None
    async with session_factory() as s:
        # The resumed turn's trace opens with `turn_resumed`.
        rows = (
            await s.execute(
                text(
                    "SELECT event_type FROM audit_trace_events WHERE audit_event_id = :a "
                    "ORDER BY sequence"
                ),
                {"a": msgs[2].audit_event_id},
            )
        ).all()
    assert rows[0][0] == "turn_resumed"


# --- Writes of earlier attempts, resume-state faults, life cycle ------------


def _write_then(inner):
    """Wrap a scripted ``Supervisor.run``: it first dispatches a write."""

    async def _impl(**kwargs):
        turn_dispatched_writes.get().record(WRITE_SERVER_ID, "create_order", "Inventory")
        return await inner(**kwargs)

    return _impl


WRITE_SERVER_ID = uuid.uuid4()
WROTE = ["create_order (Inventory)"]


@pytest.mark.asyncio
async def test_a_failed_continue_still_reports_the_earlier_attempts_writes(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws = await _turn(
        session_factory, user, _frame(conv.id), _write_then(_fail_after(1, _transient()))
    )
    [first] = ws.frames_of_type("error")
    assert first["wrote_tools"] == WROTE
    prompt, first_reply = await _fetch_messages(session_factory, conv.id)
    stored = await _stored_state(session_factory, user.id, first_reply)
    assert stored is not None and [w.label for w in stored.writes] == WROTE

    # The Continue dispatches nothing new and fails: the write is still named,
    # so ↻ Retry asks before re-running it.
    ws = await _turn(
        session_factory,
        user,
        _resume_frame(conv.id, prompt.id),
        _fail_after(0, _transient(), first_index=1),
    )
    [second] = ws.frames_of_type("error")
    assert second["wrote_tools"] == WROTE
    assert second["can_continue"] is True
    # ...and the combined set keeps them for a third attempt.
    second_reply = (await _fetch_messages(session_factory, conv.id))[-1]
    again = await _stored_state(session_factory, user.id, second_reply)
    assert again is not None and [w.label for w in again.writes] == WROTE


@pytest.mark.asyncio
async def test_a_pause_in_a_continue_reports_the_earlier_attempts_writes(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    server = await _oauth_server(session_factory)
    await _turn(session_factory, user, _frame(conv.id), _write_then(_fail_after(1, _transient())))
    prompt = (await _fetch_messages(session_factory, conv.id))[0]

    pause = OAuthConsentRequired(
        mcp_server_id=server.id, mcp_server_name=server.display_name, reason="initial"
    )
    ws = await _turn(session_factory, user, _resume_frame(conv.id, prompt.id), _Recorder(pause))
    [frame] = ws.frames_of_type("needs_consent")
    # The client's automatic resend after consent keys off this: a turn that
    # already wrote is never resent silently.
    assert frame["wrote_tools"] == WROTE
    assert frame["retryable"] is True


@pytest.mark.asyncio
async def test_a_fault_building_the_resume_state_still_stores_the_error_reply(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    with patch("backend.api.chat.resume_storable", side_effect=RuntimeError("cannot build")):
        ws = await _turn(session_factory, user, _frame(conv.id), _fail_after(2, _transient()))
    [error] = ws.frames_of_type("error")
    assert error["code"] == "llm_transient" and not error.get("can_continue")
    prompt, reply = await _fetch_messages(session_factory, conv.id)
    assert reply.role == "assistant" and reply.resume_state is None
    assert error["user_message_id"] == str(prompt.id)


@pytest.mark.asyncio
async def test_a_fault_encrypting_the_resume_state_still_stores_the_error_reply(session_factory):
    from backend.services import _conversations_persistence as persistence

    real = persistence.encrypt_message_content

    async def _encrypt(db, content, user_id):
        if content.startswith('{"v"'):
            raise RuntimeError("cannot encrypt")
        return await real(db, content, user_id)

    with patch.object(persistence, "encrypt_message_content", side_effect=_encrypt):
        user, conv, ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    [error] = ws.frames_of_type("error")
    assert error["code"] == "llm_transient" and not error.get("can_continue")
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[1].resume_state is None


@pytest.mark.asyncio
async def test_continue_is_not_offered_when_a_later_retry_paused_without_a_reply(
    session_factory,
):
    """Attempt 1 fails and keeps its calls; a ↻ Retry then pauses for consent
    (an audit row, no reply). The stored set belongs to attempt 1, not to the
    latest attempt, so Continue is not offered."""
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    prompt = msgs[0]
    server = await _oauth_server(session_factory)
    pause = OAuthConsentRequired(
        mcp_server_id=server.id, mcp_server_name=server.display_name, reason="initial"
    )
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), _Recorder(pause))
    assert ws.frames_of_type("needs_consent")
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry is not None and retry.allowed is True and retry.can_continue is False
    ws = await _turn(session_factory, user, _resume_frame(conv.id, prompt.id), _Recorder())
    assert [f["code"] for f in ws.frames_of_type("error")] == ["resume_not_allowed"]


@pytest.mark.asyncio
async def test_a_new_prompt_drops_the_abandoned_stored_calls(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    failed_reply = msgs[1]
    assert await _stored_state(session_factory, user.id, failed_reply) is not None
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, message="something else"),
        _Recorder(SupervisorResult(response="Sure.")),
    )
    assert ws.frames_of_type("error") == []
    assert await _stored_state(session_factory, user.id, failed_reply) is None
