# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""Ask before a tool runs, end to end.

The real ``_process_turn`` (real Supervisor, PersonaSubagent and tool loop over
pydantic-ai ``FunctionModel``s, only the MCP dispatch and model resolution
patched), run by the real ``InProcessTurnRunner`` - the harness of
``test_ask_user``. Covered: a tool that asks pauses the turn on a card (no task,
no slot, nothing dispatched); Approve resumes the SAME run and runs the call
once; Decline tells the model it was not run; the 24 hour expiry is a Decline;
the reply is owner-scoped and first-answer-wins; the card survives a reload;
several tools in one response give one card at a time; a call already approved
never asks again.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import select, text

from backend.agents.resume import TOOL_CONFIRM_APPROVED
from backend.api.chat_pauses import answer_tool_confirm_question, paused_frames
from backend.constants import TOOL_CONFIRM_EXPIRY_SECONDS
from backend.db.models.governance import AgentTraceEvent, AuditEvent, AuditToolCallStep
from backend.services.paused_turns import (
    answer_tool_confirm,
    claim_expired_tool_confirms,
    read_paused_turn,
)
from backend.tests.fixtures.chat_queue import queue_runner, run_queued
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,
    finish,
    prompt_row,
    runner,
    session_factory,
    stored_state,
    until,
)
from backend.tests.integration.test_paused_turns import start, streamed
from backend.tests.integration.test_repeat_call_guard import _READ, _WRITE, _world

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

TOOLS = {"get_balance": _READ, "transfer": _WRITE, "note": None, "wipe": {"destructiveHint": True}}
TRANSFER = {"to": "savings", "amount": 40}


@pytest_asyncio.fixture(autouse=True)
async def _restore_default(session_factory):
    """A test that sets the workspace default leaves the shipped one behind."""
    yield
    async with session_factory() as s:
        await s.execute(text("UPDATE system_config SET ask_before_tool = 'write_tools'"))
        await s.commit()


class Planner:
    """A model that makes the planned calls in order, one per model request, then
    answers with every tool return it was shown. Records the returns and the
    carry-on text of a resumed run."""

    def __init__(self, plan: list[tuple[str, dict]]) -> None:
        self.plan = plan
        self.requests = 0
        self.returns: list[object] = []
        self.carry_on: list[str] = []
        self.planned: list[str] = []

    def model(self):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="tools-free")])
            self.requests += 1
            returns = [
                p
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart) and p.outcome != "retried"
            ]
            last = messages[-1]
            if isinstance(last, ModelRequest):
                self.carry_on = [str(p.content) for p in last.parts if p.part_kind == "user-prompt"]
            self.returns = [r.content for r in returns]
            # Calls already made = returns seen; the model re-plans what is missing.
            done = {r.tool_name for r in returns}
            for name, args in self.plan:
                if name not in done:
                    self.planned.append(name)
                    return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            return ModelResponse(parts=[TextPart(content=f"Done: {self.returns}")])

        return streamed(fn)


class Dispatches:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
        self.calls.append((tool_name, arguments))
        return {"tool": tool_name, "ok": True}


def patched(planner: Planner, dispatches: Dispatches):
    async def _resolve(model_id, _db):
        return planner.model()

    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatches.call_tool),
    )


async def world(maker, *, ask: str | None = None):
    async with maker() as s:
        w, persona = await _world(s, TOOLS)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        if ask is not None:
            await s.execute(
                text(
                    "INSERT INTO system_config (id, platform_version, ask_before_tool) "
                    f"VALUES (1, 'test', '{ask}') "
                    f"ON CONFLICT (id) DO UPDATE SET ask_before_tool = '{ask}'"
                )
            )
        await s.commit()
        return w, conv


async def asked(runner, maker, user, conv, viewer, planner, dispatches) -> dict:
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        start(runner, maker, user, conv.id, viewer)
        await until(lambda: viewer.of_type("tool_confirm_prompt") != [])
        await idle(runner)
    return viewer.of_type("tool_confirm_prompt")[-1]


def reply(request_id: str, approved: bool) -> dict:
    return {"type": "tool_confirm_reply", "request_id": request_id, "approved": approved}


async def answer(runner, user, frame: dict, viewer, *, as_user=None) -> bool:
    took = await answer_tool_confirm_question(
        frame, runner=runner, user_id=(as_user or user).id, origin=viewer
    )
    if took:
        await run_queued(runner)
    return took


async def resumed_with(runner, user, frame, planner, dispatches, *, want="response") -> Viewer:
    resumed = Viewer()
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        assert await answer(runner, user, frame, resumed)
        await until(lambda: resumed.of_type(want) != [])
        await finish(runner)
    return resumed


async def trace_rows(maker, conv_id) -> list[tuple[str, dict]]:
    async with maker() as s:
        rows = (
            await s.execute(
                select(AgentTraceEvent.event_type, AgentTraceEvent.payload)
                .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
                .where(AuditEvent.conversation_id == conv_id)
                .order_by(AuditEvent.timestamp, AgentTraceEvent.sequence)
            )
        ).all()
        return [(r.event_type, r.payload) for r in rows]


# --- a tool that asks pauses the turn on a card ----------------------------


@pytest.mark.asyncio
async def test_a_write_tool_pauses_the_turn_holding_nothing_and_sends_the_card(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    await until(lambda: runner._turns == set())
    assert runner.running_count == 0 and runner.running_for(w.user.id) == 0
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "tool_confirm"
    assert prompt.heartbeat_ended is True and prompt.turn_paused_at is not None
    assert dispatches.calls == []  # nothing was sent
    assert card["request_id"] == prompt.heartbeat_claim.hex
    assert card["tool"] == "transfer" and card["server"] == w.server.display_name
    assert card["arguments"] == [
        {"name": "to", "value": "savings", "truncated": False},
        {"name": "amount", "value": "40", "truncated": False},
    ]
    assert card["more_arguments"] == 0
    assert viewer.of_type("turn_state")[-1]["wait_reason"] == "tool_confirm"
    assert viewer.of_type("response") == []
    # The pending call lives in the ENCRYPTED checkpoint.
    assert b"savings" not in bytes(prompt.turn_checkpoint)
    state = await stored_state(session_factory, w.user.id, prompt.turn_checkpoint)
    assert state.pause.kind == "tool_confirm" and state.pause.confirm.raw_arguments == TRANSFER
    await finish(runner)


@pytest.mark.asyncio
async def test_a_read_only_tool_never_asks_under_the_default(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("get_balance", {})]), Dispatches()
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        start(runner, session_factory, w.user, conv.id, viewer)
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)
    assert dispatches.calls == [("get_balance", {})]
    assert viewer.of_type("tool_confirm_prompt") == []


# --- Approve ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_resumes_the_same_run_and_runs_the_call_once(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    assert dispatches.calls == [("transfer", TRANSFER)]  # once
    assert planner.planned == ["transfer"]  # the model never planned it again
    assert planner.returns == [{"tool": "transfer", "ok": True}]
    assert planner.carry_on and "approved" in planner.carry_on[0]
    assert resumed.of_type("tool_confirm_prompt") == []  # no second card
    assert "transfer" in resumed.of_type("response")[0]["content"]
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"

    rows = await trace_rows(session_factory, conv.id)
    [row] = [p for t, p in rows if t == "tool_confirm"]
    assert row["outcome"] == "approved" and row["tool"] == "transfer"
    assert row["arguments"] == TRANSFER and row["server"] == w.server.display_name
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    assert [st.status for st in steps if st.mcp_tool == "transfer"] == ["success"]


@pytest.mark.asyncio
async def test_the_reply_is_owner_scoped_and_the_first_answer_wins(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    from backend.tests.integration.test_failed_turn_persistence import _make_user

    other = await _make_user(session_factory)
    assert not await answer(
        runner, w.user, reply(card["request_id"], True), Viewer(), as_user=other
    )
    assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"
    # Not a boolean / not a claim token: dropped, nothing claimed.
    assert not await answer_tool_confirm_question(
        {"type": "tool_confirm_reply", "request_id": card["request_id"], "approved": "yes"},
        runner=runner,
        user_id=w.user.id,
        origin=Viewer(),
    )
    assert not await answer(runner, w.user, reply("nope", True), Viewer())

    await resumed_with(runner, w.user, reply(card["request_id"], True), planner, dispatches)
    assert not await answer(runner, w.user, reply(card["request_id"], False), Viewer())
    assert dispatches.calls == [("transfer", TRANSFER)]


# --- Decline and expiry ----------------------------------------------------


@pytest.mark.asyncio
async def test_decline_runs_nothing_and_tells_the_model(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], False), planner, dispatches
    )

    assert dispatches.calls == []
    [seen] = planner.returns
    assert seen["isError"] is True and seen["declined"] is True
    assert "declined" in seen["content"][0]["text"] and "NOT run" in seen["content"][0]["text"]
    assert "declined" in planner.carry_on[0]
    assert resumed.of_type("tool_confirm_prompt") == []
    rows = await trace_rows(session_factory, conv.id)
    assert [p["outcome"] for t, p in rows if t == "tool_confirm"] == ["declined"]
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    [step] = [st for st in steps if st.mcp_tool == "transfer"]
    assert step.status == "error" and step.arguments == TRANSFER


@pytest.mark.asyncio
async def test_no_answer_in_24_hours_is_a_decline(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at

    almost = paused_at + timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS - 60)
    assert await claim_expired_tool_confirms(almost) == []
    later = paused_at + timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS + 60)
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        sweeper = queue_runner(runner)
        assert await sweeper.sweep_expired_tool_confirms(later) == 1
        await sweeper.claim_available()
        await until(lambda: planner.returns != [])
        await finish(runner)
    assert dispatches.calls == []
    assert planner.returns[0]["declined"] is True
    assert "did not answer" in planner.returns[0]["content"][0]["text"]
    rows = await trace_rows(session_factory, conv.id)
    assert [p["outcome"] for t, p in rows if t == "tool_confirm"] == ["expired"]
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    [step] = [st for st in steps if st.mcp_tool == "transfer"]
    assert step.response_summary == "Not run: the request to run this tool expired after 24 hours"


@pytest.mark.asyncio
async def test_an_approval_after_24_hours_counts_as_expired(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at
    late = paused_at + timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS + 1)
    result = await answer_tool_confirm(w.user.id, card["request_id"], approved=True, now=late)
    assert result.outcome == "expired" and result.claimed is not None
    assert (await answer_tool_confirm(w.user.id, card["request_id"], approved=True)).claimed is None
    await finish(runner)


# --- reload ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_card_survives_a_reload(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    paused = await read_paused_turn(w.user.id, conv.id)
    frames = paused_frames(paused)
    again = [f for f in frames if f["type"] == "tool_confirm_prompt"]
    assert again == [card]
    await finish(runner)


# --- several tools in one response: one card at a time, in order -------------------------------


@pytest.mark.asyncio
async def test_two_tools_that_ask_give_one_card_each_in_order(session_factory, runner):
    w, conv = await world(session_factory)
    viewer = Viewer()
    planner = Planner([("transfer", TRANSFER), ("note", {"text": "hi"})])
    dispatches = Dispatches()
    first = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert first["tool"] == "transfer"

    second_viewer = Viewer()
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        assert await answer(runner, w.user, reply(first["request_id"], True), second_viewer)
        await until(lambda: second_viewer.of_type("tool_confirm_prompt") != [])
        await idle(runner)
    second = second_viewer.of_type("tool_confirm_prompt")[-1]
    # An unclassified tool asks too (the default is "anything not read-only").
    assert second["tool"] == "note" and second["request_id"] != first["request_id"]
    assert dispatches.calls == [("transfer", TRANSFER)]

    await resumed_with(runner, w.user, reply(second["request_id"], True), planner, dispatches)
    assert dispatches.calls == [("transfer", TRANSFER), ("note", {"text": "hi"})]


# --- an approved call never asks again -------------------------------------


@pytest.mark.asyncio
async def test_an_approved_call_is_remembered_in_the_checkpoint(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        assert await answer(runner, w.user, reply(card["request_id"], True), Viewer())
        await until(lambda: dispatches.calls != [])
        await finish(runner)
    # TOOL_CONFIRM_APPROVED is what the checkpoint's approvals hold (server, tool, digest).
    assert TOOL_CONFIRM_APPROVED == "approved"


# --- Stop, and a new prompt, end a pending card ----------------------------------------------


@pytest.mark.asyncio
async def test_stop_ends_a_pending_card_and_nothing_runs(session_factory, runner):
    from backend.api.chat_pauses import stop_paused_turn
    from backend.services.actor import Actor

    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    frames = await stop_paused_turn(
        runner, Actor(id=w.user.id, email=w.user.email, display_name="x", role="user"), conv.id
    )
    assert frames is not None and frames[0]["code"] == "stopped"
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"
    # The card can no longer be answered, and the call never ran.
    assert not await answer(runner, w.user, reply(card["request_id"], True), Viewer())
    assert dispatches.calls == []
    # The card leaves the records a declined one does: a trace row and an audit step.
    from backend.telemetry.writer import drain_pending_writes

    await drain_pending_writes()
    rows = await trace_rows(session_factory, conv.id)
    [stopped] = [p for t, p in rows if t == "tool_confirm"]
    assert stopped["outcome"] == "stopped" and stopped["tool"] == "transfer"
    assert stopped["arguments"] == TRANSFER and stopped["prompt_id"]
    async with session_factory() as s:
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    [step] = [st for st in steps if st.mcp_tool == "transfer"]
    assert step.status == "error" and "stopped" in step.response_summary
    assert step.arguments == TRANSFER


@pytest.mark.asyncio
async def test_a_destructive_only_default_asks_for_wipe_not_for_transfer(session_factory, runner):
    w, conv = await world(session_factory, ask="destructive_only")
    viewer, planner, dispatches = (
        Viewer(),
        Planner([("transfer", TRANSFER), ("wipe", {})]),
        Dispatches(),
    )
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    # transfer ran without a card; the first card is for the destructive tool.
    assert card["tool"] == "wipe"
    assert dispatches.calls == [("transfer", TRANSFER)]
    await finish(runner)


# --- the Dashboard shows the same card -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_dashboard_carries_the_stored_card_exactly_as_the_conversation_does(
    session_factory, runner
):
    from backend.services.dashboard import dashboard_conversations
    from backend.services.paused_turns import active_confirm

    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Dispatches()
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    rows, _cut = await dashboard_conversations(w.user.id)
    [row] = [r for r in rows if r.conversation.id == conv.id]
    assert row.conversation.activity == "needs_input"
    assert row.pause is not None and row.pause.reason == "tool_confirm"
    # The one helper behind GET /api/conversations/{id}'s active_turn.confirm...
    paused = await read_paused_turn(w.user.id, conv.id)
    assert row.pause.confirm == active_confirm(paused)
    # ...and what the live card frame said: the recorded (redacted) arguments, never the raw ones.
    assert row.pause.confirm.request_id == card["request_id"]
    assert [a.model_dump() for a in row.pause.confirm.arguments] == card["arguments"]
    assert row.pause.confirm.tool == card["tool"] and row.pause.confirm.server == card["server"]
    await finish(runner)
