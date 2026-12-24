"""An answer cut off by the model's output limit, through the chat socket.

Drives the real ``_process_turn`` on committed sessions (the harness of
``test_retry_of.py``): ``Supervisor`` is replaced by a recorder, and for a
Continue turn ``PersonaSubagent.continue_answer`` by a script (its real model
call is covered at the bottom, over a real persona and a ``FunctionModel``).
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.groups.base import ContinuedAnswer
from backend.agents.llm import CutOff, LLMTransientError, _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.constants import CONTINUE_NOT_ALLOWED_DETAIL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.db.models.governance import AuditEvent
from backend.services._conversations_crypto import decrypt_message_content
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
PARTIAL = "The report covers three things: revenue, costs and"
REST = " the outlook for next year."


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _cut(text_: str = PARTIAL) -> SupervisorResult:
    return SupervisorResult(response=text_, cut_off=CutOff(model_name="m", output_tokens=50))


async def _plain(maker, user_id, message: Message) -> str:
    async with maker() as s:
        return await decrypt_message_content(s, message.content, user_id)


class _Continue:
    """Stands in for ``PersonaSubagent``: ``continue_answer`` plays the next
    outcome (text streamed through the turn's chunk callback, an exception to
    raise, or a ``ContinuedAnswer``-shaped ``(text, cut_off)`` pair)."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []
        self.constructed: list[tuple] = []
        self.detail_levels: list[str | None] = []

    def __call__(self, persona_id, skill_id=None, detail_level=None):
        self.constructed.append((persona_id, skill_id))
        self.detail_levels.append(detail_level)
        return self

    async def continue_answer(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        text_, cut = outcome
        cb = _text_chunk_cb.get()
        for piece in (text_[: len(text_) // 2], text_[len(text_) // 2 :]):
            await cb(piece)
        return ContinuedAnswer(text=text_, cut_off=cut, persona_name="Analyst", next_sequence=1)


async def _continue(maker, user, conv_id, message_id, script: _Continue, **extra):
    from backend.api import chat as chat_module

    persona = SimpleNamespace(id=uuid.uuid4(), name="Analyst")
    frame = {
        "message": "",
        "conversation_id": str(conv_id),
        "continue_of": str(message_id),
        **extra,
    }
    ws = FakeWebSocket()
    async with maker() as db:
        with (
            patch("backend.api.chat.PersonaSubagent", script),
            patch(
                "backend.api.chat._supervisor.live_selection",
                AsyncMock(return_value=[persona]),
            ),
        ):
            await chat_module._process_turn(ws, user, db, frame)
    await _drain_background_tasks()
    return ws


async def _cut_off_conversation(maker, *, answer: str = PARTIAL):
    user = await _make_user(maker)
    conv = await _make_conversation(maker, user.id)
    ws = await _turn(maker, user, _frame(conv.id), _Recorder(_cut(answer)))
    msgs = await _fetch_messages(maker, conv.id)
    return user, conv, ws, msgs


# --- the turn that is cut off ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cut_off_answer_is_stored_as_it_is_and_marked(session_factory):
    user, conv, ws, msgs = await _cut_off_conversation(session_factory)
    prompt, answer = msgs
    assert (prompt.cut_off, answer.cut_off) == (False, True)
    assert await _plain(session_factory, user.id, answer) == PARTIAL
    [response] = ws.frames_of_type("response")
    assert response["content"] == PARTIAL
    assert response["cut_off"] is True
    assert response["message_id"] == str(answer.id)
    # What ↻ Retry of the partial needs, as an error frame carries it.
    assert response["user_message_id"] == str(prompt.id)
    assert response["wrote_tools"] == []
    assert ws.frames_of_type("error") == []

    detail = await _get_conversation_detail(user, conv.id)
    assert [m.cut_off for m in detail.messages] == [False, True]


@pytest.mark.asyncio
async def test_a_normal_answer_carries_no_marker(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws = await _turn(
        session_factory, user, _frame(conv.id), _Recorder(SupervisorResult(response="Whole."))
    )
    [response] = ws.frames_of_type("response")
    assert response["cut_off"] is False
    assert response["message_id"] is not None
    assert [m.cut_off for m in await _fetch_messages(session_factory, conv.id)] == [False, False]


# --- ↻ Retry of a cut-off answer ---------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_is_offered_on_a_cut_off_answer_and_reruns_the_prompt(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    prompt, first = msgs
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry is not None and retry.allowed is True and retry.running is False

    recorder = _Recorder(SupervisorResult(response="Complete this time."))
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), recorder)
    assert ws.frames_of_type("error") == []
    # The partial stays stored as the record, like a failed attempt's reply, and
    # stays out of the retried turn's history.
    assert recorder.calls[0]["message_history"] == []
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [(m.role, m.cut_off) for m in msgs] == [
        ("user", False),
        ("assistant", True),
        ("assistant", False),
    ]
    # Answered now: a second retry is refused.
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), _Recorder())
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]


@pytest.mark.asyncio
async def test_a_continued_answer_is_an_answer_and_no_longer_retryable(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    prompt, answer = msgs
    await _continue(session_factory, user, conv.id, answer.id, _Continue((REST, None)))
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.cut_off for m in detail.messages] == [False, False]
    assert [m.retry for m in detail.messages if m.role == "user"][-1].allowed is False
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), _Recorder())
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]


# --- Continue ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_continue_appends_to_the_same_message_and_clears_the_marker(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    script = _Continue((REST, None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)

    assert ws.frames_of_type("error") == []
    chunks = "".join(f["content"] for f in ws.frames_of_type("text_chunk"))
    assert chunks == REST
    [response] = ws.frames_of_type("response")
    assert response["content"] == PARTIAL + REST
    assert response["message_id"] == str(answer.id)
    assert response["cut_off"] is False
    assert response["user_message_id"] is None and response["wrote_tools"] == []

    after = await _fetch_messages(session_factory, conv.id)
    assert len(after) == 2  # one answer, no new message
    assert after[1].id == answer.id and after[1].cut_off is False
    assert await _plain(session_factory, user.id, after[1]) == PARTIAL + REST
    # Re-encrypted whole: the plaintext is nowhere at rest.
    async with session_factory() as db:
        raw = (
            await db.execute(text("SELECT string_agg(content::text, '') FROM messages"))
        ).scalar()
    assert "outlook for next year" not in (raw or "")

    # The model got the conversation as stored — the partial last, as its own turn.
    [call] = script.calls
    assert [m["role"] for m in call["message_history"]] == ["user", "assistant"]
    assert call["message_history"][-1]["content"] == PARTIAL
    # Detail: one combined bubble; the conversation's message count did not grow.
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.content for m in detail.messages][-1] == PARTIAL + REST
    assert detail.message_count == 2


@pytest.mark.asyncio
async def test_a_continuation_that_is_cut_off_again_keeps_the_marker(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    again = CutOff(model_name="m", output_tokens=40)
    ws = await _continue(session_factory, user, conv.id, answer.id, _Continue((REST, again)))
    [response] = ws.frames_of_type("response")
    assert response["cut_off"] is True and response["content"] == PARTIAL + REST
    after = (await _fetch_messages(session_factory, conv.id))[1]
    assert after.cut_off is True
    # And can be continued again, from the combined text.
    script = _Continue((" Done.", None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)
    assert script.calls[0]["message_history"][-1]["content"] == PARTIAL + REST
    assert ws.frames_of_type("response")[0]["content"] == PARTIAL + REST + " Done."
    assert (await _fetch_messages(session_factory, conv.id))[1].cut_off is False


@pytest.mark.asyncio
async def test_continue_writes_its_own_audit_row(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    await _continue(session_factory, user, conv.id, answer.id, _Continue((REST, None)))
    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AuditEvent)
                    .where(AuditEvent.conversation_id == conv.id)
                    .order_by(AuditEvent.timestamp)
                )
            )
            .scalars()
            .all()
        )
    # The original turn's row (the stub wrote none) or two: the Continue's is last.
    last = rows[-1]
    assert last.status == "success" and last.skill_group == "Analyst"
    assert last.response_summary == REST


@pytest.mark.asyncio
async def test_continue_is_refused_when_the_message_is_not_the_latest(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    await _turn(
        session_factory,
        user,
        _frame(conv.id, message="and another thing"),
        _Recorder(SupervisorResult(response="Sure.")),
    )
    script = _Continue((REST, None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)
    [error] = ws.frames_of_type("error")
    assert (error["code"], error["detail"]) == ("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
    assert error["retryable"] is False
    assert script.calls == [] and ws.frames_of_type("response") == []
    assert (await _fetch_messages(session_factory, conv.id))[1].cut_off is True


@pytest.mark.asyncio
async def test_continue_is_refused_when_not_cut_off_or_not_an_answer_or_not_yours(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _turn(
        session_factory, user, _frame(conv.id), _Recorder(SupervisorResult(response="Whole."))
    )
    prompt, whole = await _fetch_messages(session_factory, conv.id)
    for target, who in ((whole.id, user), (prompt.id, user), (uuid.uuid4(), user)):
        script = _Continue((REST, None))
        ws = await _continue(session_factory, who, conv.id, target, script)
        assert [f["code"] for f in ws.frames_of_type("error")] == ["continue_not_allowed"]
        assert script.calls == []

    # Another user's conversation: not found, nothing called.
    other_user, other_conv, _ws, msgs = await _cut_off_conversation(session_factory)
    script = _Continue((REST, None))
    ws = await _continue(session_factory, user, other_conv.id, msgs[1].id, script)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["not_found"]
    assert script.calls == []
    assert (await _fetch_messages(session_factory, other_conv.id))[1].cut_off is True
    # No conversation id at all.
    ws = FakeWebSocket()
    from backend.api import chat as chat_module

    async with session_factory() as db:
        await chat_module._process_turn(
            ws, other_user, db, {"message": "", "continue_of": str(msgs[1].id)}
        )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["continue_not_allowed"]


@pytest.mark.asyncio
async def test_a_failed_continue_changes_nothing_and_can_be_tried_again(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    failing = _Continue(LLMTransientError("gpt-x", status_code=503, attempts=2))
    ws = await _continue(session_factory, user, conv.id, answer.id, failing)
    [error] = ws.frames_of_type("error")
    assert error["code"] == "llm_transient" and error["retryable"] is True
    assert "user_message_id" in error and error["user_message_id"] is None
    assert ws.frames_of_type("response") == []
    after = await _fetch_messages(session_factory, conv.id)
    assert len(after) == 2 and after[1].cut_off is True
    assert await _plain(session_factory, user.id, after[1]) == PARTIAL
    # The prompt's ↻ Retry decision is untouched by the failed Continue.
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.retry for m in detail.messages if m.role == "user"][-1].allowed is True

    ws = await _continue(session_factory, user, conv.id, answer.id, _Continue((REST, None)))
    assert ws.frames_of_type("response")[0]["content"] == PARTIAL + REST


@pytest.mark.asyncio
async def test_two_concurrent_continues_never_append_twice(session_factory):
    """The second Continue to finish finds the answer already changed."""
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    again = CutOff(model_name="m", output_tokens=1)

    class _Racing(_Continue):
        async def continue_answer(self, **kwargs):
            # While this model call runs, another tab's Continue lands (cut off again).
            if not self.calls:
                await _continue(
                    session_factory, user, conv.id, answer.id, _Continue((" first", again))
                )
            return await super().continue_answer(**kwargs)

    ws = await _continue(session_factory, user, conv.id, answer.id, _Racing((" second", None)))
    assert [f["code"] for f in ws.frames_of_type("error")] == ["continue_not_allowed"]
    after = (await _fetch_messages(session_factory, conv.id))[1]
    assert await _plain(session_factory, user.id, after) == PARTIAL + " first"
    assert after.cut_off is True


@pytest.mark.asyncio
async def test_continue_runs_as_the_persona_and_skill_that_wrote_the_answer(session_factory):
    from backend.db.constants import TraceEventType
    from backend.db.models.governance import AgentTraceEvent

    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    persona_id, skill_id, audit_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with session_factory() as db:
        db.add(
            AuditEvent(
                id=audit_id,
                user_id=user.id,
                user_role="user",
                status="success",
                conversation_id=conv.id,
            )
        )
        await db.flush()
        db.add(
            AgentTraceEvent(
                audit_event_id=audit_id,
                sequence=0,
                event_type=TraceEventType.GROUP_ROUTED.value,
                actor="supervisor",
                payload={
                    "persona_id": str(persona_id),
                    "persona_name": "Analyst",
                    "reason": "skill_invoked",
                    "skill_id": str(skill_id),
                },
            )
        )
        msg = await db.get(Message, answer.id)
        msg.audit_event_id = audit_id
        await db.commit()

    from backend.api import chat as chat_module

    script = _Continue((REST, None))
    ws = FakeWebSocket()
    async with session_factory() as db:
        with (
            patch("backend.api.chat.PersonaSubagent", script),
            patch(
                "backend.api.chat._supervisor.live_selection",
                AsyncMock(return_value=[SimpleNamespace(id=persona_id, name="Analyst")]),
            ),
        ):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": "", "conversation_id": str(conv.id), "continue_of": str(answer.id)},
            )
    await _drain_background_tasks()
    assert script.constructed == [(persona_id, skill_id)]
    assert ws.frames_of_type("error") == []

    # The persona dropped out of the conversation's selection: refused, nothing called.
    await _cut_off_marker(session_factory, answer.id, True)
    script = _Continue((REST, None))
    ws = FakeWebSocket()
    async with session_factory() as db:
        with (
            patch("backend.api.chat.PersonaSubagent", script),
            patch(
                "backend.api.chat._supervisor.live_selection",
                AsyncMock(return_value=[SimpleNamespace(id=uuid.uuid4(), name="Other")]),
            ),
            patch("backend.api.chat.selection_state", AsyncMock(return_value="dropped_out")),
        ):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": "", "conversation_id": str(conv.id), "continue_of": str(answer.id)},
            )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["persona_required"]
    assert script.calls == []


async def _cut_off_marker(maker, message_id, value: bool) -> None:
    async with maker() as db:
        (await db.get(Message, message_id)).cut_off = value
        await db.commit()


# --- Grounding, the join, the reasons, the suggestion, Retry -----------------


@pytest.mark.asyncio
async def test_continue_re_attaches_the_prompts_stored_files(session_factory):
    from backend.tests.integration.test_retry_of import PNG, _png_attachment, _uploaded

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, _png_attachment())),
        _Recorder(_cut()),
    )
    _prompt, answer = await _fetch_messages(session_factory, conv.id)
    script = _Continue((REST, None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)
    assert ws.frames_of_type("error") == []
    [call] = script.calls
    assert [(a.data, a.media_type) for a in call["attachments"]] == [(PNG, "image/png")]


@pytest.mark.asyncio
async def test_a_continue_with_no_files_passes_none(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    script = _Continue((REST, None))
    await _continue(session_factory, user, conv.id, msgs[1].id, script)
    assert script.calls[0]["attachments"] is None


@pytest.mark.asyncio
async def test_a_continue_whose_file_can_no_longer_be_read_is_refused(session_factory):
    from backend.tests.integration.test_retry_of import _png_attachment, _uploaded

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, _png_attachment())),
        _Recorder(_cut()),
    )
    _prompt, answer = await _fetch_messages(session_factory, conv.id)
    script = _Continue((REST, None))
    with patch(
        "backend.services._conversations_persistence.read_attachment_plaintext",
        AsyncMock(side_effect=OSError("blob gone")),
    ):
        ws = await _continue(session_factory, user, conv.id, answer.id, script)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["continue_not_allowed"]
    assert script.calls == []


def test_the_join_rule():
    from backend.services._conversations_persistence import join_continuation as join

    assert join("The outlook is", "bright") == "The outlook is bright"  # new word, no space
    assert join("The outlook is", " bright") == "The outlook is bright"  # model kept the space
    assert join("The outlook is ", "bright") == "The outlook is bright"  # partial ended on one
    assert join("The outlook is\n", "Next") == "The outlook is\nNext"
    assert join("Costs rose", ", then fell") == "Costs rose, then fell"  # punctuation: no space
    assert join("Costs rose.", "\n\nNext") == "Costs rose.\n\nNext"
    assert join("", "Start") == "Start" and join("End", "") == "End"
    assert join("Done.", "1. First") == "Done. 1. First"  # a digit starts a new item
    assert join("你好", "世界") == "你好世界"  # CJK is written without spaces
    assert join("see (", "figure") == "see (figure"  # an opening bracket
    assert join("a well-", "known") == "a well-known"  # a hyphenated word
    assert join("**bold", "** text") == "**bold** text"  # a markdown mark
    assert join("Привет", "мир") == "Привет мир" and join("Café", "ouvert") == "Café ouvert"


@pytest.mark.asyncio
async def test_a_continuation_without_its_leading_space_is_joined_with_one(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    ws = await _continue(
        session_factory, user, conv.id, answer.id, _Continue(("outlook for next year.", None))
    )
    [response] = ws.frames_of_type("response")
    assert response["content"] == PARTIAL + " outlook for next year."
    after = (await _fetch_messages(session_factory, conv.id))[1]
    assert await _plain(session_factory, user.id, after) == PARTIAL + " outlook for next year."


@pytest.mark.asyncio
async def test_a_context_window_cut_off_is_stored_with_its_reason_and_cannot_be_continued(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ctx = SupervisorResult(
        response=PARTIAL,
        cut_off=CutOff(model_name="m", output_tokens=5, reason="context_window"),
    )
    ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(ctx))
    [response] = ws.frames_of_type("response")
    assert (response["cut_off"], response["cut_off_reason"]) == (True, "context_window")
    prompt, answer = await _fetch_messages(session_factory, conv.id)
    assert (answer.cut_off, answer.cut_off_reason) == (True, "context_window")
    detail = await _get_conversation_detail(user, conv.id)
    assert [(m.cut_off, m.cut_off_reason) for m in detail.messages] == [
        (False, None),
        (True, "context_window"),
    ]
    # Retry stays available; Continue is refused, nothing called.
    assert [m.retry for m in detail.messages if m.role == "user"][-1].allowed is True
    script = _Continue((REST, None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["continue_not_allowed"]
    assert script.calls == []

    # A normal length cut-off carries `length`.
    user2, conv2, ws2, msgs2 = await _cut_off_conversation(session_factory)
    assert ws2.frames_of_type("response")[0]["cut_off_reason"] == "length"
    assert msgs2[1].cut_off_reason == "length"


@pytest.mark.asyncio
async def test_a_continue_clears_the_stored_suggested_prompt(session_factory):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    async with session_factory() as db:
        from backend.services._conversations_crypto import encrypt_message_content

        row = await db.get(Message, answer.id)
        row.suggested_prompt = await encrypt_message_content(db, "Ask about costs", user.id)
        await db.commit()
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.messages[-1].suggested_prompt == "Ask about costs"

    ws = await _continue(session_factory, user, conv.id, answer.id, _Continue((REST, None)))
    assert ws.frames_of_type("response")[0]["suggested_prompt"] is None
    assert (await _fetch_messages(session_factory, conv.id))[1].suggested_prompt is None
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.messages[-1].suggested_prompt is None


@pytest.mark.asyncio
async def test_a_refused_continue_does_not_decide_the_prompts_retry(session_factory):
    """A Continue's audit row is not an attempt of the prompt: one refused for
    access (`rbac_denied`) must not make ↻ Retry look refused."""
    from backend.agents.exceptions import RBACDeniedError

    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    denied = _Continue(RBACDeniedError("gone", persona_name="Analyst", skill_name=None))
    ws = await _continue(session_factory, user, conv.id, answer.id, denied)
    assert [f["code"] for f in ws.frames_of_type("error")]
    async with session_factory() as db:
        last = (
            (
                await db.execute(
                    select(AuditEvent)
                    .where(AuditEvent.conversation_id == conv.id)
                    .order_by(AuditEvent.timestamp.desc())
                )
            )
            .scalars()
            .first()
        )
        assert last.status == "rbac_denied"  # the Continue's own row
    # And it says how it failed (a Continue never routes).
    assert (last.error_code, last.error_phase, last.error_type) == (
        "rbac_denied",
        "tool",
        "RBACDeniedError",
    )
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.retry for m in detail.messages if m.role == "user"][-1].allowed is True


# --- the answer detail level reaches the turn and its Continue -------------------------


async def _set_levels(maker, user, *, own: str | None, group: str | None):
    """Commit *own* on the user and *group* on a group they are in (None = not set)."""
    from sqlalchemy import update

    from backend.db.models.groups import Group, GroupMember
    from backend.db.models.identity import User

    async with maker() as s:
        await s.execute(update(User).where(User.id == user.id).values(detail_level=own))
        g = Group(
            name=f"levels-{uuid.uuid4()}",
            profile_precedence=5_000_000 + uuid.uuid4().int % 10**6,
            detail_level=group,
        )
        s.add(g)
        await s.flush()
        s.add(GroupMember(group_id=g.id, user_id=user.id))
        await s.commit()
    async with maker() as s:
        return await s.get(User, user.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("own", "group", "expected"),
    [("technical", "plain", "technical"), (None, "plain", "plain"), (None, None, None)],
)
async def test_a_turn_and_its_continue_get_the_askers_effective_detail_level(
    session_factory, own, group, expected
):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    _prompt, answer = msgs
    user = await _set_levels(session_factory, user, own=own, group=group)

    # A Continue is only allowed on the latest answer, so it goes before the next turn.
    script = _Continue((REST, None))
    await _continue(session_factory, user, conv.id, answer.id, script)
    assert script.detail_levels == [expected]

    recorder = _Recorder(_cut("The report covers"))
    await _turn(session_factory, user, _frame(conv.id), recorder)
    assert recorder.calls[-1]["detail_level"] == expected
