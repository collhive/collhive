# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""The ``ask_user`` built-in tool (decisions 2026-10-29), end to end.

The real ``_process_turn`` (real Supervisor, PersonaSubagent and tool loop over
pydantic-ai ``FunctionModel``s, only the MCP dispatch and model resolution
patched), run by the real ``InProcessTurnRunner`` - the harness of
``test_paused_turns``. Covered: the call pauses the turn like the other pauses
(no task, no slot, no per-user count) and sends the card; the answer resumes the
SAME run (earlier calls replayed, nothing dispatched again, the answer is the
call's result); Skip and the 24 hour expiry resume it with ``{declined: true}``
(time mocked); the limits refuse a bad call back to the model; the answer is
validated server-side, owner-only and first-answer-wins; reattach after a reload;
the trace row and the audit step; storage encrypted; refusal in automations and
consulted runs; the persona-attach gate and security profiles.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import select, text, update

from backend.agents.automation_ctx import automation_ceiling_ctx, consult_nested_ctx
from backend.agents.exceptions import TurnPausedError
from backend.agents.llm import _retry_feedback_of
from backend.agents.resume import ResumeState, TurnGathered, turn_gathered
from backend.api.chat_pauses import (
    answer_user_choice_question,
    paused_frames,
    stop_paused_turn,
)
from backend.builtin_tools.ask_user import CONSULT_REFUSAL, UNATTENDED_REFUSAL, ask_user
from backend.builtin_tools.base import BuiltinToolContext
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import (
    RESUME_USER_CHOICE_ANSWERED_INSTRUCTION,
    RESUME_USER_CHOICE_DECLINED_INSTRUCTION,
    USER_CHOICE_EXPIRY_SECONDS,
)
from backend.db.models.conversations import Message as MessageRow
from backend.db.models.governance import AgentTraceEvent, AuditEvent, AuditToolCallStep
from backend.services import builtin_tools as builtin_svc
from backend.services import conversations as conv_svc
from backend.services._conversations_crypto import decrypt_message_content
from backend.services.paused_turns import (
    answer_user_choice,
    claim_expired_user_choices,
    read_paused_turn,
)
from backend.tests.fixtures.chat_queue import queue_runner, run_queued
from backend.tests.fixtures.persona_access import attach_server, conversation_selecting
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _truncate_after,
    finish,
    prompt_row,
    runner,
    session_factory,
    stored_state,
    turn_body,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _get_conversation_detail,
    _make_user,
)
from backend.tests.integration.test_paused_turns import start, streamed
from backend.tests.integration.test_repeat_call_guard import _READ, _world

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

OPTIONS = [
    {"label": "Contract A", "description": "Signed in March"},
    {"label": "Contract B", "description": "Signed in June"},
    {"label": "Contract C"},
]
ASK = {"question": "Which contract should I update?", "options": OPTIONS}


class Asker:
    """A model that makes one ``get_balance`` call, then asks the user (*args*),
    then - once it holds the ask's result - answers with what it saw. Records
    every tool return it was shown."""

    def __init__(
        self, args: dict | None = None, *, balance_first: bool = True, echo: bool = True
    ) -> None:
        self.echo = echo
        self.args = args if args is not None else ASK
        self.balance_first = balance_first
        self.asks = 0
        self.ask_returns: list[object] = []
        self.requests_with_ask_return = 0
        self.retry_prompts: list[str] = []
        self.carry_on: list[str] = []

    def model(self):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="tools-free")])
            returns = [
                p
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart) and p.outcome != "retried"
            ]
            retries = [
                str(feedback[0])
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if (feedback := _retry_feedback_of(p)) is not None
            ]
            self.retry_prompts = retries
            by_name = {p.tool_name: p for p in returns}
            if "ask_user" in by_name:
                self.requests_with_ask_return += 1
                self.ask_returns.append(by_name["ask_user"].content)
                last = messages[-1]
                if isinstance(last, ModelRequest):
                    self.carry_on.extend(
                        str(p.content) for p in last.parts if p.part_kind == "user-prompt"
                    )
                said = f"Chose: {by_name['ask_user'].content}" if self.echo else "All done."
                return ModelResponse(parts=[TextPart(content=said)])
            if self.balance_first and "get_balance" not in by_name:
                return ModelResponse(parts=[ToolCallPart(tool_name="get_balance", args={"n": 0})])
            self.asks += 1
            return ModelResponse(parts=[ToolCallPart(tool_name="ask_user", args=self.args)])

        return streamed(fn)


class Dispatches:
    def __init__(self) -> None:
        self.args: list[int] = []

    async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
        self.args.append(arguments["n"])
        return {"tool": tool_name, "n": arguments["n"]}


def patched(asker: Asker, dispatches: Dispatches):
    async def _resolve(model_id, _db):
        return asker.model()

    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatches.call_tool),
    )


async def ask_world(maker, *, attach: list[str] | None = ("ask_user",)):
    """A user connected to a persona that attaches ``get_balance`` and (unless
    *attach* is None) the built-in ``ask_user``; a conversation selecting it."""
    async with maker() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        if attach is not None:
            builtin = await builtin_svc.ensure_builtin_server(s)
            await attach_server(s, persona.id, builtin.id, list(attach))
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        return w.user, conv


async def asked(runner, maker, user, conv, viewer, asker, dispatches) -> dict:
    """Run a turn to its ``ask_user`` pause; returns the card's frame."""
    p1, p2 = patched(asker, dispatches)
    with p1, p2:
        start(runner, maker, user, conv.id, viewer)
        await until(lambda: viewer.of_type("user_choice_prompt") != [])
        await idle(runner)
    return viewer.of_type("user_choice_prompt")[0]


def reply(request_id: str, answer=None, other_text=None, declined=False) -> dict:
    return {
        "type": "user_choice_reply",
        "request_id": request_id,
        "answer": answer if answer is not None else [],
        "other_text": other_text,
        "declined": declined,
    }


async def answer(runner, user, frame: dict, viewer, *, as_user=None) -> bool:
    took = await answer_user_choice_question(
        frame, runner=runner, user_id=(as_user or user).id, origin=viewer
    )
    if took:
        await run_queued(runner)
    return took


async def resumed_with(runner, maker, user, frame, asker, dispatches) -> Viewer:
    resumed = Viewer()
    p1, p2 = patched(asker, dispatches)
    with p1, p2:
        assert await answer(runner, user, frame, resumed)
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    return resumed


async def trace_rows(maker, conv_id) -> list[tuple[str, dict]]:
    async with maker() as s:
        rows = (
            await s.execute(
                select(AgentTraceEvent.event_type, AgentTraceEvent.payload, AuditEvent.timestamp)
                .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
                .where(AuditEvent.conversation_id == conv_id)
                .order_by(AuditEvent.timestamp, AgentTraceEvent.sequence)
            )
        ).all()
        return [(r.event_type, r.payload) for r in rows]


# --- the call pauses the turn like every other pause -------------------------------------------


@pytest.mark.asyncio
async def test_the_call_pauses_the_turn_holding_no_task_and_sends_the_card(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)

    await until(lambda: runner._turns == set())
    assert runner.running_count == 0 and runner.running_for(user.id) == 0
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "user_choice"
    assert prompt.heartbeat_ended is True and prompt.turn_paused_at is not None
    assert dispatches.args == [0]  # the earlier call ran; the ask itself dispatched nothing

    assert card["request_id"] == prompt.heartbeat_claim.hex
    assert card["question"] == ASK["question"]
    assert card["options"] == [
        {"label": "Contract A", "description": "Signed in March"},
        {"label": "Contract B", "description": "Signed in June"},
        {"label": "Contract C", "description": None},
    ]
    assert card["multiple"] is False and card["allow_other"] is True
    assert viewer.of_type("turn_state")[-1]["status"] == "paused"
    assert viewer.of_type("turn_state")[-1]["wait_reason"] == "user_choice"
    assert viewer.of_type("response") == []

    # The question lives in the ENCRYPTED checkpoint, with the model's own call.
    assert ASK["question"].encode() not in bytes(prompt.turn_checkpoint)
    state = await stored_state(session_factory, user.id, prompt.turn_checkpoint)
    assert state.pause.kind == "user_choice" and state.pause.choice.question == ASK["question"]
    assert [c.tool_name for c in state.calls] == ["get_balance"]
    assert state.pause.choice.tool_name == "ask_user" and state.pause.choice.tool_call_id

    await finish(runner)
    rows = await trace_rows(session_factory, conv.id)
    assert [p for t, p in rows if t == "turn_paused"] == [
        {"reason": "user_choice", "calls_made": 1}
    ]


# --- the answer resumes the SAME run -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_answer_resumes_the_same_run_with_the_answer_as_the_calls_result(
    session_factory, runner
):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    ask_calls_before = asker.asks

    resumed = await resumed_with(
        runner, session_factory, user, reply(card["request_id"], ["Contract B"]), asker, dispatches
    )

    # The model got the call's result and wrote its answer from it; it was never
    # asked to plan the ask again, and the earlier call was not dispatched again.
    assert asker.asks == ask_calls_before == 1
    assert asker.ask_returns == [{"answer": ["Contract B"]}]
    assert dispatches.args == [0]
    response = resumed.of_type("response")[0]
    assert "Contract B" in response["content"]
    assert response["turn_id"] == card["turn_id"]
    assert [c["outcome"] for c in response["user_choices"]] == ["answered"]
    assert response["user_choices"][0]["answer"] == ["Contract B"]
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.turn_checkpoint is None

    rows = await trace_rows(session_factory, conv.id)
    [choice_row] = [p for t, p in rows if t == "user_choice"]
    assert choice_row["question"] == ASK["question"]
    assert choice_row["outcome"] == "answered" and choice_row["answer"] == ["Contract B"]
    assert [t for t, _p in rows].count("turn_resumed") == 1
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    [ask_step] = [st for st in steps if st.mcp_tool == "ask_user"]
    assert ask_step.status == "success" and ask_step.arguments["question"] == ASK["question"]
    # Like any built-in's step row: the arguments, and the result the model was sent.
    assert "Contract B" in ask_step.response_summary


@pytest.mark.asyncio
async def test_a_multiple_choice_answer_with_other_text_reaches_the_model(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker({**ASK, "multiple": True}), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    assert card["multiple"] is True
    await resumed_with(
        runner,
        session_factory,
        user,
        reply(card["request_id"], ["Contract A", "Contract C"], "  the old one  "),
        asker,
        dispatches,
    )
    assert asker.ask_returns == [
        {"answer": ["Contract A", "Contract C"], "other_text": "the old one"}
    ]


@pytest.mark.asyncio
async def test_skip_resumes_with_declined(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    resumed = await resumed_with(
        runner,
        session_factory,
        user,
        reply(card["request_id"], declined=True),
        asker,
        dispatches,
    )
    assert asker.ask_returns == [{"declined": True}]
    assert resumed.of_type("response")[0]["user_choices"][0]["outcome"] == "skipped"
    rows = await trace_rows(session_factory, conv.id)
    assert [p["outcome"] for t, p in rows if t == "user_choice"] == ["skipped"]


# --- 24 hour expiry (time mocked) --------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unanswered_question_expires_after_24_hours_and_resumes_as_skipped(
    session_factory, runner
):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at

    # Not yet: 23h59m after the pause nothing is claimed ...
    almost = paused_at + timedelta(seconds=USER_CHOICE_EXPIRY_SECONDS - 60)
    assert await claim_expired_user_choices(almost) == []
    assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"

    # ... a minute past 24h the sweep of a chat runner resumes it.
    later = paused_at + timedelta(seconds=USER_CHOICE_EXPIRY_SECONDS + 60)
    resumed = Viewer()
    p1, p2 = patched(asker, dispatches)
    with p1, p2:
        sweeper = queue_runner(runner)
        assert await sweeper.sweep_expired_questions(later) == 1
        await sweeper.claim_available()
        await until(lambda: asker.ask_returns != [])
        await finish(runner)
    assert asker.ask_returns == [{"declined": True}]
    rows = await trace_rows(session_factory, conv.id)
    assert [p["outcome"] for t, p in rows if t == "user_choice"] == ["expired"]
    stored = await _stored_choices(session_factory, user.id, conv.id)
    assert [c["outcome"] for c in stored] == ["expired"]
    assert resumed.frames == []  # nobody was watching; the state is in the database


@pytest.mark.asyncio
async def test_an_answer_that_arrives_after_24_hours_counts_as_expired(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at
    late = paused_at + timedelta(seconds=USER_CHOICE_EXPIRY_SECONDS + 1)
    result = await answer_user_choice(user.id, card["request_id"], answer=["Contract A"], now=late)
    assert result.outcome == "expired" and result.claimed is not None
    # The row is claimed: a second answer finds nothing.
    again = await answer_user_choice(user.id, card["request_id"], answer=["Contract A"])
    assert again.outcome == "refused"


# --- validation, owner-only, first answer wins -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"answer": ["Not offered"]},
        {"answer": []},
        {"answer": ["Contract A", "Contract B"]},  # single choice takes one
        {"answer": ["Contract A"], "other_text": "and this"},  # one selection in all
        {"answer": [], "other_text": "x" * 1001},
        {"answer": ["Contract A", "Contract A"]},
        {"answer": "Contract A"},
        {"answer": [1]},
    ],
)
async def test_an_invalid_answer_is_refused_and_the_question_stays_open(
    session_factory, runner, bad
):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    result = await answer_user_choice(user.id, card["request_id"], **bad)
    assert result.outcome == "refused" and result.claimed is None
    assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"
    # ... and a valid one still works.
    ok = await answer_user_choice(user.id, card["request_id"], answer=["Contract C"])
    assert ok.outcome == "answered"


@pytest.mark.asyncio
async def test_other_text_is_refused_when_the_question_does_not_allow_it(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker({**ASK, "allow_other": False}), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    assert card["allow_other"] is False
    refused = await answer_user_choice(user.id, card["request_id"], other_text="my own")
    assert refused.outcome == "refused"
    refused = await answer_user_choice(
        user.id, card["request_id"], answer=["Contract A"], other_text="my own"
    )
    assert refused.outcome == "refused"
    assert (
        await answer_user_choice(user.id, card["request_id"], answer=["Contract A"])
    ).outcome == "answered"


@pytest.mark.asyncio
async def test_only_the_owner_answers_and_the_first_answer_wins(session_factory, runner):
    user, conv = await ask_world(session_factory)
    stranger = await _make_user(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)

    # Someone else holding the request id answers nothing.
    assert not await answer(
        runner, user, reply(card["request_id"], ["Contract A"]), viewer, as_user=stranger
    )
    assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"

    p1, p2 = patched(asker, dispatches)
    with p1, p2:
        assert await answer(runner, user, reply(card["request_id"], ["Contract A"]), Viewer())
        # A second device answering differently is too late.
        assert not await answer(runner, user, reply(card["request_id"], ["Contract B"]), Viewer())
        await finish(runner)
    assert asker.ask_returns == [{"answer": ["Contract A"]}]


@pytest.mark.asyncio
async def test_a_reply_naming_nothing_is_dropped(session_factory, runner):
    user, _ = await ask_world(session_factory)
    for request_id in ("not-a-uuid", uuid.uuid4().hex, 5):
        assert not await answer_user_choice_question(
            {"request_id": request_id, "answer": ["x"]},
            runner=runner,
            user_id=user.id,
            origin=Viewer(),
        )


# --- reattach and reload -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unanswered_card_comes_back_on_attach_and_in_the_read_api(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    await finish(runner)

    paused = await read_paused_turn(user.id, conv.id)
    state, prompt = paused_frames(paused)
    assert state["status"] == "paused" and state["wait_reason"] == "user_choice"
    assert prompt == card
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.active_turn.status == "paused"
    assert detail.active_turn.wait_reason == "user_choice"
    assert detail.active_turn.choice.request_id == card["request_id"]
    assert [o.label for o in detail.active_turn.choice.options] == [
        "Contract A",
        "Contract B",
        "Contract C",
    ]
    # Another user sees nothing.
    stranger = await _make_user(session_factory)
    assert await read_paused_turn(stranger.id, conv.id) is None


async def _stored_choices(maker, user_id, conv_id) -> list[dict]:
    async with maker() as s:
        from backend.db.models.conversations import Message

        row = (
            await s.execute(
                select(Message.user_choices)
                .where(Message.conversation_id == conv_id, Message.role == "assistant")
                .order_by(Message.sequence.desc())
            )
        ).first()
        if row is None or row.user_choices is None:
            return []
        return json.loads(await decrypt_message_content(s, row.user_choices, user_id))


@pytest.mark.asyncio
async def test_the_answered_card_is_stored_with_the_message_encrypted_and_survives_a_reload(
    session_factory, runner
):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    await resumed_with(
        runner,
        session_factory,
        user,
        reply(card["request_id"], [], "SECRET-OTHER-7f3a"),
        asker,
        dispatches,
    )
    stored = await _stored_choices(session_factory, user.id, conv.id)
    assert stored[0]["other_text"] == "SECRET-OTHER-7f3a" and stored[0]["answer"] == []
    async with session_factory() as s:
        raw = (
            await s.execute(text("SELECT string_agg(user_choices::text, '') FROM messages"))
        ).scalar()
        assert "SECRET-OTHER-7f3a" not in (raw or "")
        assert ASK["question"] not in (raw or "")
        checkpoint_left = (
            await s.execute(text("SELECT count(*) FROM messages WHERE turn_checkpoint IS NOT NULL"))
        ).scalar()
        assert checkpoint_left == 0
    detail = await conv_svc.get_conversation_detail(user.id, conv.id)
    choices = [m.user_choices for m in detail.messages if m.role == "assistant"][0]
    assert choices[0].outcome == "answered" and choices[0].other_text == "SECRET-OTHER-7f3a"
    assert [m.user_choices for m in detail.messages if m.role == "user"] == [[]]


# --- Stop on a pending question ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_ends_a_turn_waiting_on_a_question_like_any_pause(session_factory, runner):
    from backend.services.actor import Actor

    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    frames = await stop_paused_turn(
        runner, Actor(id=user.id, email=user.email, display_name="x", role="user"), conv.id
    )
    assert frames is not None and frames[0]["code"] == "stopped"
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"


# --- the limits are refused back to the model --------------------------------------------------


def _too_few():
    return {"question": "q", "options": [{"label": "only one"}]}


@pytest.mark.parametrize(
    ("arguments", "needle"),
    [
        ({"question": "", "options": OPTIONS}, "question must be a non-empty"),
        ({"question": "q" * 301, "options": OPTIONS}, "at most 300"),
        (_too_few(), "between 2 and 6"),
        ({"question": "q", "options": [{"label": str(i)} for i in range(7)]}, "between 2 and 6"),
        ({"question": "q", "options": "A, B"}, "options must be a list"),
        ({"question": "q", "options": [{"label": "A"}, {"label": ""}]}, "non-empty label"),
        ({"question": "q", "options": [{"label": "A"}, {"label": "b" * 81}]}, "at most 80"),
        (
            {
                "question": "q",
                "options": [{"label": "A"}, {"label": "B", "description": "d" * 201}],
            },
            "at most 200",
        ),
        ({"question": "q", "options": [{"label": "A"}, {"label": "a"}]}, "appears twice"),
        ({"question": "q", "options": [{"label": "A"}, 7]}, "must be an object"),
        ({"question": "q", "options": OPTIONS, "multiple": "yes"}, "true or false"),
    ],
)
def test_a_call_outside_the_limits_is_refused_with_a_sentence(arguments, needle):
    from backend.builtin_tools.ask_user import normalise_question

    with pytest.raises(BuiltinToolError, match=needle):
        normalise_question(arguments)


def test_the_limits_at_their_edges_are_accepted_and_text_is_one_plain_line():
    from backend.builtin_tools.ask_user import normalise_question

    choice = normalise_question(
        {
            "question": "q" * 300,
            "options": [
                {"label": "l" * 80, "description": "d" * 200},
                {"label": " two\n lines  ", "description": "  "},
                "bare string",
            ]
            + [{"label": f"o{i}"} for i in range(3)],
        }
    )
    assert len(choice.options) == 6
    assert choice.options[1] == {"label": "two lines", "description": None}
    assert choice.options[2]["label"] == "bare string"
    assert choice.multiple is False and choice.allow_other is True


@pytest.mark.asyncio
async def test_a_bad_call_goes_back_to_the_model_which_can_retry(session_factory, runner):
    user, conv = await ask_world(session_factory)
    viewer, dispatches = Viewer(), Dispatches()
    asker = Asker({"question": "q", "options": [{"label": "only"}]}, balance_first=False)
    p1, p2 = patched(asker, dispatches)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: asker.asks >= 2)
        # The model reads the sentence, fixes its call, and the turn pauses.
        asker.args = ASK
        await until(lambda: viewer.of_type("user_choice_prompt") != [])
        await finish(runner)
    assert any("between 2 and 6" in r for r in asker.retry_prompts)
    assert viewer.of_type("response") == []


# --- not available where nobody can answer -----------------------------------------------------


def _ctx(**kw):
    return BuiltinToolContext(user_id=uuid.uuid4(), settings=None, collector=None, **kw)


@pytest.mark.asyncio
async def test_the_handler_is_refused_in_automations_consults_and_outside_a_pausable_turn():
    token = turn_gathered.set(TurnGathered(can_pause=True))
    try:
        t1 = automation_ceiling_ctx.set("read_only")
        try:
            with pytest.raises(BuiltinToolError) as err:
                await ask_user(_ctx(), ASK)
            assert str(err.value) == UNATTENDED_REFUSAL and "Decide yourself" in UNATTENDED_REFUSAL
        finally:
            automation_ceiling_ctx.reset(t1)
        t2 = consult_nested_ctx.set(True)
        try:
            with pytest.raises(BuiltinToolError) as err:
                await ask_user(_ctx(), ASK)
            assert str(err.value) == CONSULT_REFUSAL
        finally:
            consult_nested_ctx.reset(t2)
        # In a pausable turn the same call pauses.
        with pytest.raises(TurnPausedError) as paused:
            await ask_user(_ctx(), ASK)
        assert (
            paused.value.kind == "user_choice" and paused.value.choice.question == ASK["question"]
        )
    finally:
        turn_gathered.reset(token)
    with pytest.raises(BuiltinToolError, match="cannot be asked"):  # no turn record at all
        await ask_user(_ctx(), ASK)
    token = turn_gathered.set(TurnGathered(can_pause=False))
    try:
        with pytest.raises(BuiltinToolError, match="cannot be asked"):
            await ask_user(_ctx(), ASK)
    finally:
        turn_gathered.reset(token)


# --- attached per persona, like the other built-ins --------------------------------------------


@pytest.mark.asyncio
async def test_a_persona_that_does_not_attach_the_tool_is_never_offered_it(session_factory, runner):
    user, conv = await ask_world(session_factory, attach=None)
    offered: list[str] = []

    def fn(messages, info: AgentInfo):
        offered.extend(t.name for t in info.function_tools)
        return ModelResponse(parts=[TextPart(content="no tools needed")])

    from backend.tests.integration.test_paused_turns import streamed as _streamed

    async def _resolve(model_id, _db):
        return _streamed(fn)

    viewer = Viewer()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)
    assert "get_balance" in offered and "ask_user" not in offered


@pytest.mark.asyncio
async def test_a_security_profile_denying_the_tool_hides_it(session_factory, runner):
    from backend.db.models.security_profiles import SecurityProfile, SecurityProfileTool

    user, conv = await ask_world(session_factory)
    async with session_factory() as s:
        builtin = await builtin_svc.ensure_builtin_server(s)
        profile = SecurityProfile(name=f"p-{uuid.uuid4().hex[:6]}")
        s.add(profile)
        await s.flush()
        s.add(
            SecurityProfileTool(
                profile_id=profile.id, mcp_server_id=builtin.id, mcp_tool="ask_user", effect="deny"
            )
        )
        from backend.db.models.identity import User

        (await s.get(User, user.id)).security_profile_id = profile.id
        await s.commit()
    offered: list[str] = []

    def fn(messages, info: AgentInfo):
        offered.extend(t.name for t in info.function_tools)
        return ModelResponse(parts=[TextPart(content="ok")])

    async def _resolve(model_id, _db):
        return streamed(fn)

    viewer = Viewer()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)
    assert "ask_user" not in offered


def test_the_pause_state_round_trips_through_the_checkpoint_json():
    from backend.agents.resume import ChoiceReply, PauseInfo, PendingChoice

    choice = PendingChoice(
        question="q",
        options=({"label": "A", "description": None}, {"label": "B", "description": "d"}),
        multiple=True,
        allow_other=False,
        tool_call_id="c1",
        tool_name="ask_user",
        mcp_server_id=uuid.uuid4(),
        mcp_server_name="Built-in tools",
        mcp_tool="ask_user",
        position=3,
        arguments={"question": "q"},
        repeat_digest="abc",
    )
    state = ResumeState(
        persona_id=uuid.uuid4(),
        skill_id=None,
        calls_made=3,
        calls=(),
        pause=PauseInfo(
            kind="user_choice",
            turn_id="t",
            calls_made=3,
            choice=choice,
            reply=ChoiceReply(("A",), None),
        ),
        choices=({"question": "earlier", "outcome": "skipped"},),
    )
    again = ResumeState.loads(state.dumps())
    assert again.pause == state.pause and again.choices == state.choices


# --- privacy, the carry-on instruction, guards, requeue -------------------------

SENTINEL = "SECRET-OTHER-9c41e7"


async def _all_audit_text(maker) -> str:
    async with maker() as s:
        parts = []
        for table in ("audit_trace_events", "audit_tool_call_steps", "audit_tool_calls"):
            parts.append(
                (
                    await s.execute(
                        text(f"SELECT coalesce(string_agg(t::text, ''), '') FROM {table} t")
                    )
                ).scalar()
            )
        return "".join(parts)


@pytest.mark.asyncio
async def test_what_the_employee_typed_is_recorded_as_its_length_only(session_factory, runner):
    from backend.db.models.governance import AuditEvent as _AE  # noqa: F401

    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(echo=False), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    await resumed_with(
        runner,
        session_factory,
        user,
        reply(card["request_id"], [], SENTINEL),
        asker,
        dispatches,
    )
    # The model got the full text ...
    assert asker.ask_returns == [{"answer": [], "other_text": SENTINEL}]
    # ... but no audit table holds it.
    assert SENTINEL not in await _all_audit_text(session_factory)
    rows = await trace_rows(session_factory, conv.id)
    [payload] = [p for t, p in rows if t == "user_choice"]
    assert payload["other_text_chars"] == len(SENTINEL) and "other_text" not in payload
    assert payload["answer"] == []
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    [ask_step] = [st for st in steps if st.mcp_tool == "ask_user"]
    assert "other_text_chars" in ask_step.response_summary
    # It stays in full in the stored answer card.
    assert (await _stored_choices(session_factory, user.id, conv.id))[0]["other_text"] == SENTINEL


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["answered", "skipped", "expired"])
async def test_the_carry_on_turn_after_a_question_does_not_claim_an_error(
    session_factory, runner, how
):
    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    if how == "expired":
        paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at
        later = paused_at + timedelta(seconds=USER_CHOICE_EXPIRY_SECONDS + 60)
        p1, p2 = patched(asker, dispatches)
        with p1, p2:
            sweeper = queue_runner(runner)
            assert await sweeper.sweep_expired_questions(later) == 1
            await sweeper.claim_available()
            await until(lambda: asker.carry_on != [])
            await finish(runner)
    else:
        frame = (
            reply(card["request_id"], ["Contract A"])
            if how == "answered"
            else reply(card["request_id"], declined=True)
        )
        await resumed_with(runner, session_factory, user, frame, asker, dispatches)
    [prompt] = asker.carry_on
    expected = (
        RESUME_USER_CHOICE_ANSWERED_INSTRUCTION
        if how == "answered"
        else RESUME_USER_CHOICE_DECLINED_INSTRUCTION
    )
    assert prompt == expected
    assert "error" not in prompt.lower()


async def _age(maker, conv_id, hours: int, reason: str | None = None) -> None:
    async with maker() as s:
        values = {
            "turn_paused_at": (await prompt_row(maker, conv_id)).turn_paused_at
            - timedelta(hours=hours)
        }
        if reason is not None:
            values["turn_wait_reason"] = reason
        await s.execute(
            update(MessageRow)
            .where(MessageRow.conversation_id == conv_id, MessageRow.role == "user")
            .values(**values)
        )
        await s.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["tool_limit", "desktop"])
async def test_the_sweep_never_claims_a_pause_that_is_not_a_question(
    session_factory, runner, reason
):
    from backend.tests.integration.test_paused_turns import Dispatches as PD
    from backend.tests.integration.test_paused_turns import Loop, soft_world
    from backend.tests.integration.test_paused_turns import paused as soft_paused

    user, conv = await soft_world(session_factory)
    await soft_paused(runner, session_factory, user, conv, Viewer(), Loop(), PD())
    await finish(runner)
    await _age(session_factory, conv.id, 48, None if reason == "tool_limit" else "desktop")
    assert await claim_expired_user_choices() == []
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "paused" and row.turn_wait_reason == reason


@pytest.mark.asyncio
async def test_answering_one_question_leaves_another_users_paused_turn_untouched(
    session_factory, runner
):
    from backend.db.models.personas import Persona
    from backend.tests.fixtures.persona_access import connect

    u1, c1 = await ask_world(session_factory)
    u2 = await _make_user(session_factory)
    async with session_factory() as s:
        persona_id = (await s.execute(select(Persona.id))).scalars().first()
        await connect(s, u2.id, persona_id)
        c2 = await conversation_selecting(s, u2.id, persona_id)
        await s.commit()
    asker, dispatches = Asker(), Dispatches()
    card1 = await asked(runner, session_factory, u1, c1, Viewer(), asker, dispatches)
    await finish(runner)
    await asked(runner, session_factory, u2, c2, Viewer(), asker, dispatches)
    await finish(runner)
    before = await prompt_row(session_factory, c2.id)
    result = await answer_user_choice(u1.id, card1["request_id"], answer=["Contract A"])
    assert result.outcome == "answered"
    after = await prompt_row(session_factory, c2.id)
    assert after.turn_status == "paused" and after.heartbeat_claim == before.heartbeat_claim
    assert bytes(after.turn_checkpoint) == bytes(before.turn_checkpoint)
    assert (await prompt_row(session_factory, c1.id)).turn_status == "queued"


@pytest.mark.asyncio
async def test_the_owner_filter_itself_keeps_a_strangers_hands_off_the_row(session_factory, runner):
    from backend.services import paused_turns as pt

    user, conv = await ask_world(session_factory)
    stranger = await _make_user(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    await finish(runner)
    before = await prompt_row(session_factory, conv.id)

    # The row is never even selected for the stranger: nothing is decrypted.
    reads: list[object] = []
    real = pt._read_state

    async def spy(db, user_id, checkpoint):
        reads.append(user_id)
        return await real(db, user_id, checkpoint)

    with patch.object(pt, "_read_state", spy):
        result = await answer_user_choice(stranger.id, card["request_id"], answer=["Contract A"])
    assert result.outcome == "refused" and reads == []

    # And the claiming UPDATE has its own owner filter.
    async with session_factory() as s:
        hit = (
            await s.execute(
                pt._claim_statement(stranger.id).where(
                    MessageRow.heartbeat_claim == before.heartbeat_claim
                )
            )
        ).first()
        await s.rollback()
    assert hit is None
    after = await prompt_row(session_factory, conv.id)
    assert after.turn_status == "paused" and after.heartbeat_claim == before.heartbeat_claim
    assert bytes(after.turn_checkpoint) == bytes(before.turn_checkpoint)

    # The owner's own answer builds its claiming UPDATE for the owner, not for everyone.
    scopes: list[object] = []
    real_claim = pt._claim_statement

    def claim_spy(scope):
        scopes.append(scope)
        return real_claim(scope)

    with patch.object(pt, "_claim_statement", claim_spy):
        ok = await answer_user_choice(user.id, card["request_id"], answer=["Contract A"])
    assert ok.outcome == "answered" and scopes == [user.id]


@pytest.mark.asyncio
async def test_the_outcome_is_stored_with_the_claim_so_a_requeue_keeps_expired(
    session_factory, runner
):
    from dataclasses import replace

    from backend.agents.resume import complete_user_choice

    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    await finish(runner)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at
    later = paused_at + timedelta(seconds=USER_CHOICE_EXPIRY_SECONDS + 60)
    [(_, claimed)] = await claim_expired_user_choices(later)
    row = await prompt_row(session_factory, conv.id)
    state = await stored_state(session_factory, user.id, row.turn_checkpoint)
    assert state.pause.outcome == "expired"
    # A requeued attempt whose request says "answered" still resumes as expired.
    done, record = complete_user_choice(replace(state, pause_answer="answered"))
    assert record["outcome"] == "expired" and done.resumed_from_choice == "expired"
    assert claimed.pause.outcome == "expired"


@pytest.mark.asyncio
async def test_a_requeued_resumed_attempt_writes_the_trace_row_and_audit_step_once(
    session_factory, runner
):
    from backend.services.turn_queue import enqueue_attempt

    user, conv = await ask_world(session_factory)
    viewer, asker, dispatches = Viewer(), Asker(), Dispatches()
    card = await asked(runner, session_factory, user, conv, viewer, asker, dispatches)
    await finish(runner)
    p1, p2 = patched(asker, dispatches)
    with p1, p2:
        assert await answer_user_choice_question(
            reply(card["request_id"], ["Contract B"]),
            runner=runner,
            user_id=user.id,
            origin=Viewer(),
        )
        claimed_row = await prompt_row(session_factory, conv.id)
        saved, claim = bytes(claimed_row.turn_checkpoint), claimed_row.heartbeat_claim
        await run_queued(runner)
        await until(lambda: asker.ask_returns != [])
        await finish(runner)
        # The runner died before the first checkpoint rewrite: the same attempt
        # goes back on the queue from the claim-time checkpoint.
        new_claim = uuid.uuid4()
        async with session_factory() as s:
            await s.execute(
                update(MessageRow)
                .where(MessageRow.id == claimed_row.id)
                .values(
                    turn_status="queued",
                    turn_checkpoint=saved,
                    heartbeat_ended=False,
                    heartbeat_claim=new_claim,
                    turn_runner_id=None,
                )
            )
            await s.commit()
        assert await enqueue_attempt(
            claimed_row.id,
            new_claim,
            {
                "kind": "paused",
                "detailed_view": False,
                "debug": False,
                "skill_id": None,
                "client_turn_id": card["turn_id"],
                "answer": "answered",
            },
        )
        assert claim != new_claim
        await run_queued(runner)
        await until(lambda: len(asker.ask_returns) >= 2)
        await finish(runner)
    rows = await trace_rows(session_factory, conv.id)
    assert [t for t, _ in rows].count("user_choice") == 1
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    assert len([st for st in steps if st.mcp_tool == "ask_user"]) == 1


@pytest.mark.asyncio
async def test_answering_one_of_a_users_questions_leaves_their_other_one_untouched(
    session_factory, runner
):
    """Same user, two conversations, each paused on a question: only the claim
    token tells them apart (the owner filter matches both)."""
    from backend.db.models.personas import Persona

    user, c1 = await ask_world(session_factory)
    async with session_factory() as s:
        persona_id = (await s.execute(select(Persona.id))).scalars().first()
        c2 = await conversation_selecting(s, user.id, persona_id)
        await s.commit()
    asker, dispatches = Asker(), Dispatches()
    card1 = await asked(runner, session_factory, user, c1, Viewer(), asker, dispatches)
    await finish(runner)
    await asked(runner, session_factory, user, c2, Viewer(), asker, dispatches)
    await finish(runner)
    before = await prompt_row(session_factory, c2.id)
    assert before.turn_status == "paused"

    result = await answer_user_choice(user.id, card1["request_id"], answer=["Contract A"])
    assert result.outcome == "answered"
    assert result.claimed.conversation_id == c1.id
    after = await prompt_row(session_factory, c2.id)
    assert after.turn_status == "paused" and after.heartbeat_claim == before.heartbeat_claim
    assert bytes(after.turn_checkpoint) == bytes(before.turn_checkpoint)
    assert (await prompt_row(session_factory, c1.id)).turn_status == "queued"


@pytest.mark.asyncio
async def test_a_reused_call_id_in_a_later_turn_does_not_suppress_that_questions_record(
    session_factory,
):
    from backend.db.models.governance import AgentTraceEvent
    from backend.services.user_choices import choice_recorded, trace_payload

    user, conv = await ask_world(session_factory)
    record = {
        "call_id": "call_1",
        "question": "Q?",
        "options": [{"label": "A", "description": None}, {"label": "B", "description": None}],
        "multiple": False,
        "allow_other": True,
        "outcome": "skipped",
        "answer": [],
        "other_text": None,
    }
    turn_a, turn_b = uuid.uuid4(), uuid.uuid4()
    async with session_factory() as s:
        audit = AuditEvent(
            id=uuid.uuid4(), user_id=user.id, user_role="user", status="success",
            conversation_id=conv.id, response_summary="x", latency_ms=1,
        )  # fmt: skip
        s.add(audit)
        await s.flush()
        s.add(
            AgentTraceEvent(
                audit_event_id=audit.id,
                sequence=1,
                event_type="user_choice",
                actor="supervisor",
                payload=trace_payload(record, turn_a),
            )
        )
        await s.commit()
    async with session_factory() as s:
        assert await choice_recorded(s, conv.id, "call_1", turn_a) is True
        # The provider reused the call id in a LATER turn: its question is not recorded yet.
        assert await choice_recorded(s, conv.id, "call_1", turn_b) is False
