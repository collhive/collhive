"""A chat turn answered by several personas in turn - the chat layer.

Drives the real ``_process_turn`` on committed sessions with only ``Supervisor.run`` patched (the
harness of ``test_retry_of.py``): each scripted outcome plays one STEP of the turn, and the
test reads back what the chat layer stored, sent and kept: one assistant message per step
(``messages.chain_step``), one set of frames per step under its own turn id, one audit row per
step, the claim kept from step to step, and where a Retry starts again.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.llm import LLMTransientError, _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.conversations import Message
from backend.db.models.governance import AuditEvent
from backend.db.models.platform import SystemConfig
from backend.services._conversations_crypto import decrypt_message_content
from backend.services.chain_steps import load_chain_state
from backend.telemetry.writer import drain_pending_writes, write_trace_event
from backend.tests.fixtures.persona_access import ensure_model_id, make_persona
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
PROMPT = "plan the launch and cost it"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class _Script:
    """A ``Supervisor.run`` stand-in: records each call's kwargs and plays the next scripted
    step."""

    def __init__(self, *steps) -> None:
        self.steps = list(steps)
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return await step(**kwargs)


def answer_as(persona: uuid.UUID, name: str, text: str, *, more: bool = False):
    """A step: the persona writes *text* (streamed, routed trace row written) and ends,
    asking for another step when *more*."""

    async def _step(**kwargs):
        write_trace_event(
            kwargs["audit_event_id"],
            1,
            TraceEventType.GROUP_ROUTED,
            "supervisor",
            {"persona_id": str(persona), "persona_name": name, "reason": "routed"},
        )
        cb = _text_chunk_cb.get()
        if cb is not None:
            await cb(text)
        return SupervisorResult(
            response=text, persona_id=persona, persona_name=name, chain_more=more
        )

    return _step


async def router_done(**kwargs):
    return SupervisorResult(response="No further persona was needed.", chain_done=True)


async def _turn(maker, user, frame: dict, script: _Script) -> FakeWebSocket:
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    mock_sup = MagicMock()

    async def _run(**kwargs):
        return await script(**kwargs)

    mock_sup.run = AsyncMock(side_effect=_run)
    async with maker() as db:
        with patch("backend.api.chat.Supervisor", MagicMock(return_value=mock_sup)):
            await chat_module._process_turn(ws, user, db, frame)
    await _drain_background_tasks()
    await drain_pending_writes()
    return ws


def _frame(conversation_id, **extra) -> dict:
    return {"message": PROMPT, "conversation_id": str(conversation_id), **extra}


async def _set_cap(maker, cap: int) -> None:
    async with maker() as db:
        row = await db.get(SystemConfig, 1)
        if row is None:
            db.add(SystemConfig(id=1, platform_version="t", chat_max_personas_per_turn=cap))
        else:
            row.chat_max_personas_per_turn = cap
        await db.commit()


async def _text(maker, user_id, message: Message) -> str:
    async with maker() as s:
        return await decrypt_message_content(s, message.content, user_id)


async def _prompt_row(maker, conversation_id) -> Message:
    return next(m for m in await _fetch_messages(maker, conversation_id) if m.role == "user")


def _types(ws: FakeWebSocket) -> list[str]:
    return [f["type"] for f in ws.sent if f["type"] in ("text_chunk", "response", "chain_step")]


A, B = uuid.uuid4(), uuid.uuid4()


@pytest_asyncio.fixture(autouse=True)
async def _two_personas(session_factory):
    """Two stored personas for the steps' replies to name (``messages.chain_persona_id``)."""
    global A, B
    async with session_factory() as s:
        model_id = await ensure_model_id(s)
        first = await make_persona(s, model_id=model_id, name=f"Alpha {uuid.uuid4().hex[:6]}")
        second = await make_persona(s, model_id=model_id, name=f"Beta {uuid.uuid4().hex[:6]}")
        await s.commit()
        A, B = first.id, second.id


@pytest.mark.asyncio
async def test_two_personas_answer_in_two_bubbles_under_their_own_turn_ids(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    script = _Script(
        answer_as(A, "Alpha", "alpha part", more=True), answer_as(B, "Beta", "beta part")
    )
    ws = await _turn(session_factory, user, _frame(conv.id), script)

    messages = [m for m in await _fetch_messages(session_factory, conv.id)]
    assert [m.role for m in messages] == ["user", "assistant", "assistant"]
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    assert [await _text(session_factory, user.id, m) for m in messages[1:]] == [
        "alpha part",
        "beta part",
    ]
    # Frames: the first bubble completes, then a new one begins and completes.
    assert _types(ws) == ["text_chunk", "response", "chain_step", "text_chunk", "response"]
    first, second = ws.frames_of_type("response")
    step = ws.frames_of_type("chain_step")[0]
    assert step["step"] == 1 and step["user_message_id"] == str(messages[0].id)
    assert first["turn_id"] != second["turn_id"] == step["turn_id"]
    assert ws.frames_of_type("text_chunk")[1]["turn_id"] == step["turn_id"]
    # The second step was told where the chain stands.
    first_call, second_call = script.calls
    assert first_call["chain"].step == 0 and first_call["chain_cap"] == 3
    assert second_call["chain"].step == 1
    assert [a.text for a in second_call["chain"].answers] == ["alpha part"]
    assert second_call["chain"].answers[0].persona_id == A
    assert second_call["prompt_sequence"] == messages[0].sequence
    # One audit row per step; the prompt's attempt ended once, at the end.
    async with session_factory() as s:
        audits = (
            (await s.execute(select(AuditEvent).where(AuditEvent.conversation_id == conv.id)))
            .scalars()
            .all()
        )
    assert len(audits) == 2 and {a.id for a in audits} == {m.audit_event_id for m in messages[1:]}
    # The persona of each step is stored on its reply, not read back from the trace.
    assert [m.chain_persona_id for m in messages[1:]] == [A, B]
    prompt = await _prompt_row(session_factory, conv.id)
    assert prompt.heartbeat_ended is True


@pytest.mark.asyncio
async def test_the_router_saying_done_ends_the_turn_with_the_bubbles_already_written(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    script = _Script(answer_as(A, "Alpha", "alpha part", more=True), router_done)
    ws = await _turn(session_factory, user, _frame(conv.id), script)

    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in messages] == ["user", "assistant"]
    assert _types(ws) == ["text_chunk", "response", "chain_step"]
    assert ws.frames_of_type("chain_done")[0]["type"] == "chain_done"
    assert len(ws.frames_of_type("response")) == 1
    assert ws.frames_of_type("error") == []
    prompt = await _prompt_row(session_factory, conv.id)
    assert prompt.heartbeat_ended is True


@pytest.mark.asyncio
async def test_a_turn_with_no_more_to_ask_stores_exactly_what_it_always_did(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    script = _Script(answer_as(A, "Alpha", "only answer"))
    ws = await _turn(session_factory, user, _frame(conv.id), script)
    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.chain_step for m in messages] == [None, None]
    assert _types(ws) == ["text_chunk", "response"]
    assert len(script.calls) == 1


@pytest.mark.asyncio
async def test_a_failed_step_keeps_the_earlier_bubble_and_a_retry_runs_that_step_only(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def fails_after_routing(**kwargs):
        write_trace_event(
            kwargs["audit_event_id"],
            1,
            TraceEventType.GROUP_ROUTED,
            "supervisor",
            {"persona_id": str(B), "persona_name": "Beta", "reason": "chained"},
        )
        kwargs["chain"].picked_persona_id = B
        raise LLMTransientError("busy", error_kind="transient")

    script = _Script(answer_as(A, "Alpha", "alpha part", more=True), fails_after_routing)
    ws = await _turn(session_factory, user, _frame(conv.id), script)

    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    error = ws.frames_of_type("error")[0]
    assert error["retryable"] is True and error["user_message_id"] == str(messages[0].id)
    # The chain stands at step 1 with the failed step's persona remembered.
    async with session_factory() as s:
        state = await load_chain_state(s, conv.id, messages[0], user.id)
    assert state.step == 1 and state.failed_persona_id == B
    assert [a.text for a in state.answers] == ["alpha part"]

    # Retry: only step 1 runs again (the first persona is not asked), as the same persona.
    retry = _Script(answer_as(B, "Beta", "beta part"))
    ws2 = await _turn(session_factory, user, _frame(conv.id, retry_of=str(messages[0].id)), retry)
    assert len(retry.calls) == 1
    chain = retry.calls[0]["chain"]
    assert chain.step == 1 and chain.forced_persona_id == B
    assert [a.text for a in chain.answers] == ["alpha part"]
    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1, 1]
    # No chain_step frame for a retry: the client's retry already opened its bubble.
    assert ws2.frames_of_type("chain_step") == []
    assert ws2.frames_of_type("response")[0]["content"] == "beta part"
    async with session_factory() as s:
        done = await load_chain_state(s, conv.id, messages[0], user.id)
    assert done.step == 2
    assert [a.text for a in done.answers] == ["alpha part", "beta part"]


@pytest.mark.asyncio
async def test_retry_after_a_chain_that_ended_normally_is_refused(session_factory):
    from backend.api import chat as chat_module  # noqa: F401  (the module under test)

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    script = _Script(answer_as(A, "Alpha", "a", more=True), answer_as(B, "Beta", "b"))
    await _turn(session_factory, user, _frame(conv.id), script)
    prompt = await _prompt_row(session_factory, conv.id)
    retry = _Script()
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=str(prompt.id)), retry)
    assert ws.frames_of_type("error")[0]["code"] == "retry_not_allowed"
    assert retry.calls == []


async def _deactivate(maker, user_id) -> None:
    from backend.db.models.identity import User

    async with maker() as s:
        row = await s.get(User, user_id)
        row.active = False
        await s.commit()


@pytest.mark.asyncio
async def test_a_step_that_leaves_before_it_starts_does_not_leak_the_claim(session_factory):
    from unittest.mock import AsyncMock

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    # Every persona is disconnected while the first one answers: the next step is refused
    # (persona_required) before it holds anything.
    answers = iter(["live", "dropped_out"])
    script = _Script(answer_as(A, "Alpha", "alpha part", more=True))
    with patch(
        "backend.api.chat.selection_state",
        AsyncMock(side_effect=lambda *_a, **_k: next(answers, "dropped_out")),
    ):
        ws = await _turn(session_factory, user, _frame(conv.id), script)

    assert [f["code"] for f in ws.frames_of_type("error")] == ["persona_required"]
    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in messages] == ["user", "assistant"]
    prompt = await _prompt_row(session_factory, conv.id)
    assert prompt.heartbeat_ended is True and prompt.turn_status == "ended"


@pytest.mark.asyncio
async def test_no_new_step_starts_once_the_turn_has_run_past_the_chain_limit(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    script = _Script(answer_as(A, "Alpha", "alpha part", more=True))
    with patch("backend.api.chat.CHAT_CHAIN_MAX_SECONDS", -1):
        ws = await _turn(session_factory, user, _frame(conv.id), script)
    assert len(script.calls) == 1
    assert ws.frames_of_type("chain_step") == [] and ws.frames_of_type("error") == []
    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in messages] == ["user", "assistant"]
    prompt = await _prompt_row(session_factory, conv.id)
    assert prompt.heartbeat_ended is True and prompt.turn_status == "ended"


@pytest.mark.asyncio
async def test_an_employee_deactivated_between_steps_gets_no_further_answer(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    inner = answer_as(A, "Alpha", "alpha part", more=True)

    async def answer_then_leave(**kwargs):
        result = await inner(**kwargs)
        await _deactivate(session_factory, user.id)
        return result

    script = _Script(answer_then_leave)
    await _turn(session_factory, user, _frame(conv.id), script)
    assert len(script.calls) == 1
    prompt = await _prompt_row(session_factory, conv.id)
    assert prompt.heartbeat_ended is True and prompt.turn_status == "ended"


@pytest.mark.asyncio
async def test_a_retried_step_the_router_ends_is_closed_and_offers_no_retry_again(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def fails(**kwargs):
        kwargs["chain"].picked_persona_id = B
        raise LLMTransientError("busy", error_kind="transient")

    await _turn(
        session_factory,
        user,
        _frame(conv.id),
        _Script(answer_as(A, "Alpha", "alpha part", more=True), fails),
    )
    prompt = await _prompt_row(session_factory, conv.id)

    # The retry: B left the selection meanwhile and the router finds nobody else.
    ws = await _turn(
        session_factory, user, _frame(conv.id, retry_of=str(prompt.id)), _Script(router_done)
    )
    assert ws.frames_of_type("chain_done") and ws.frames_of_type("response") == []
    messages = await _fetch_messages(session_factory, conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1, 1]
    assert await _text(session_factory, user.id, messages[-1]) == ""
    detail = await _get_conversation_detail(user, conv.id)
    assert [m for m in detail.messages if m.role == "user"][-1].retry.allowed is False
    # The audit row of the closed step says what happened, never an empty summary.
    async with session_factory() as s:
        audit = await s.get(AuditEvent, messages[-1].audit_event_id)
    assert audit.status == "success" and audit.response_summary == "No further persona was needed."
    # And a second Retry is refused.
    again = _Script()
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=str(prompt.id)), again)
    assert ws.frames_of_type("error")[0]["code"] == "retry_not_allowed" and again.calls == []
