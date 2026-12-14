# ruff: noqa: F811 - the shared fixtures are imported by name
"""Ask before a tool runs, at the engine: a consulted persona's nested
run, the checkpoint round trip and the "never asks twice" memory.

Drives the REAL ``PersonaSubagent.run`` tool loop over ``FunctionModel``s with a
turn record that can pause (what ``_process_turn`` sets), the harness of
``test_persona_consult``. A tool inside a consulted persona's run that asks pauses
the WHOLE turn with the outer consult call still open; the resumed attempt runs the
consult again with the nested run's finished calls replayed (nothing it already did
is dispatched twice) and the card's answer applied to its pending call.
"""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from backend.agents.exceptions import TurnPausedError
from backend.agents.groups.base import resume_state_of
from backend.agents.resume import (
    PauseInfo,
    ResumeState,
    TurnGathered,
    complete_tool_confirm,
    turn_gathered,
)
from backend.tests.integration.test_persona_consult import (
    _b,
    _build_world,
    _consult,
    _consultable_for,
    db,  # noqa: F401 - pytest fixture
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


async def _noop() -> None:
    return None


class Mcp:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def call(self, base_url, server_name, tool_name, arguments, **kwargs):
        self.calls.append(tool_name)
        return {"tool": tool_name, "ok": True}


async def _with_read_tool(db, w) -> None:
    """Finance also has a read-only tool, so the nested run can finish a call
    before it hits the one that asks."""
    w.finance_server.capability_manifest = {
        "tools": [
            {
                "name": "finance_read",
                "inputSchema": {"type": "object"},
                "annotations": {"readOnlyHint": True},
            },
            {"name": "finance_tool", "inputSchema": {"type": "object"}},
        ]
    }
    await db.flush()


def _scripts(w, *, nested_plan):
    seen = {"outer_returns": [], "nested_returns": []}

    def outer_fn(messages, info):
        returns = [
            p
            for m in messages
            for p in getattr(m, "parts", [])
            if isinstance(p, ToolReturnPart) and p.outcome != "retried"
        ]
        seen["outer_returns"] = [r.content for r in returns]
        if not returns:
            return _consult(_b(w), "do the finance thing")
        return ModelResponse(parts=[TextPart(f"Outer done: {seen['outer_returns']}")])

    def nested_fn(messages, info):
        returns = [
            p
            for m in messages
            for p in getattr(m, "parts", [])
            if isinstance(p, ToolReturnPart) and p.outcome != "retried"
        ]
        seen["nested_returns"] = [r.content for r in returns]
        done = {r.tool_name for r in returns}
        for name in nested_plan:
            if name not in done:
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args={"k": 1})])
        return ModelResponse(parts=[TextPart("nested done")])

    async def _resolve(model_id, _db):
        return FunctionModel(outer_fn if model_id == w.model_a.id else nested_fn)

    return _resolve, seen


async def _run(db, w, resolve, mcp, *, resume=None, record=None):
    record = record or TurnGathered(can_pause=True, checkpoint_cb=_noop)
    token = turn_gathered.set(record)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        ):
            return await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="finance please",
                db=db,
                consultable=_consultable_for(w),
                resume=resume,
            )
    finally:
        turn_gathered.reset(token)


def _paused_state(w, record, paused: TurnPausedError, outcome: str) -> ResumeState:
    state = resume_state_of(record, allow_empty=True) or ResumeState(
        persona_id=w.persona_a.id, skill_id=w.skill_a.id, calls_made=0, calls=()
    )
    return ResumeState(
        persona_id=state.persona_id,
        skill_id=w.skill_a.id,
        calls_made=paused.calls_made,
        calls=state.calls,
        approvals=state.approvals,
        pause=PauseInfo(kind="tool_confirm", confirm=paused.confirm, outcome=outcome),
    )


async def _pause_in_consult(db, w, mcp, nested_plan):
    resolve, seen = _scripts(w, nested_plan=nested_plan)
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    with pytest.raises(TurnPausedError) as raised:
        await _run(db, w, resolve, mcp, record=record)
    return raised.value, record, resolve, seen


@pytest.mark.asyncio
async def test_a_tool_asking_inside_a_consult_pauses_the_whole_turn(db):
    w = await _build_world(db)
    await _with_read_tool(db, w)
    mcp = Mcp()
    paused, _record, _resolve, _seen = await _pause_in_consult(
        db, w, mcp, ["finance_read", "finance_tool"]
    )
    assert paused.kind == "tool_confirm"
    confirm = paused.confirm
    assert confirm.mcp_tool == "finance_tool" and confirm.raw_arguments == {"k": 1}
    # The consult call the pause sits inside, and what the nested run finished.
    assert confirm.consult is not None
    assert (
        confirm.consult.persona_key == _b(w) and confirm.consult.question == "do the finance thing"
    )
    assert [c.mcp_tool for c in confirm.consult.nested_calls] == ["finance_read"]
    assert mcp.calls == ["finance_read"]  # the asking call was not dispatched


@pytest.mark.asyncio
async def test_approve_in_a_consult_runs_the_call_once_and_replays_the_nested_calls(db):
    w = await _build_world(db)
    await _with_read_tool(db, w)
    mcp = Mcp()
    paused, record, resolve, seen = await _pause_in_consult(
        db, w, mcp, ["finance_read", "finance_tool"]
    )
    state, rec = complete_tool_confirm(_paused_state(w, record, paused, "approved"))
    assert rec["outcome"] == "approved" and state.settle is not None

    result = await _run(db, w, resolve, mcp, resume=state)
    # finance_read ran once in all (replayed, not repeated); finance_tool ran once.
    assert mcp.calls == ["finance_read", "finance_tool"]
    assert "nested done" in result.final_text
    assert any("nested done" in str(r) for r in seen["outer_returns"])
    assert state.approvals  # remembered: it will not ask again


@pytest.mark.asyncio
async def test_decline_in_a_consult_tells_the_nested_persona_and_runs_nothing(db):
    w = await _build_world(db)
    await _with_read_tool(db, w)
    mcp = Mcp()
    paused, record, resolve, seen = await _pause_in_consult(
        db, w, mcp, ["finance_read", "finance_tool"]
    )
    state, _ = complete_tool_confirm(_paused_state(w, record, paused, "declined"))
    await _run(db, w, resolve, mcp, resume=state)
    assert mcp.calls == ["finance_read"]  # still only the read
    declined = [r for r in seen["nested_returns"] if isinstance(r, dict) and r.get("declined")]
    assert len(declined) == 1 and "NOT run" in declined[0]["content"][0]["text"]


@pytest.mark.asyncio
async def test_an_approved_call_never_asks_again_after_a_rerun(db):
    """A backup / retry re-run of the loop re-plans the same call: its approval is
    remembered (``TurnGathered.approved``), so no second card and no second pause."""
    w = await _build_world(db)
    mcp = Mcp()
    paused, record, resolve, _seen = await _pause_in_consult(db, w, mcp, ["finance_tool"])
    state, _ = complete_tool_confirm(_paused_state(w, record, paused, "approved"))
    # Re-run the SAME resumed state again on a fresh record (a requeued attempt).
    await _run(db, w, resolve, mcp, resume=state)
    assert mcp.calls == ["finance_tool"]
    # And the approvals the checkpoint holds make a later identical call pass the gate.
    fresh = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    fresh.approved.update(state.approvals)
    await _run(db, w, resolve, mcp, record=fresh)
    assert mcp.calls == ["finance_tool", "finance_tool"]


# --- the turn's own call (no consult) -------------------------------------------------------------


def _direct_script(plan):
    """A model for persona B's own run: makes the planned (tool, args) calls in order
    (one per request, repeating one whose return it has not seen yet), then answers."""
    seen = {"returns": [], "requests": 0}

    def fn(messages, info):
        seen["requests"] += 1
        returns = [
            p
            for m in messages
            for p in getattr(m, "parts", [])
            if isinstance(p, ToolReturnPart) and p.outcome != "retried"
        ]
        seen["returns"] = [r.content for r in returns]
        if seen["requests"] <= len(plan):
            name, args = plan[seen["requests"] - 1]
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
        return ModelResponse(parts=[TextPart("direct done")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    return _resolve, seen


async def _run_direct(db, w, resolve, mcp, *, resume=None, record=None):
    from backend.agents.groups.base import PersonaSubagent

    record = record or TurnGathered(can_pause=True, checkpoint_cb=_noop)
    token = turn_gathered.set(record)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        ):
            return await PersonaSubagent(w.persona_b.id, None).run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="do it",
                db=db,
                resume=resume,
            )
    finally:
        turn_gathered.reset(token)


@pytest.mark.asyncio
async def test_a_replanned_identical_call_after_approval_neither_asks_nor_runs_twice(db):
    """A backup or retry re-run of the loop re-plans the call it already made: the
    repeat-call guard (which runs BEFORE the gate) refuses the write, so there is no
    second card and no second dispatch."""
    w = await _build_world(db)
    mcp = Mcp()
    plan = [("finance_tool", {"k": 1})]
    resolve, _seen = _direct_script(plan)
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    with pytest.raises(TurnPausedError) as raised:
        await _run_direct(db, w, resolve, mcp, record=record)
    state = ResumeState(
        persona_id=w.persona_b.id,
        skill_id=None,
        calls_made=raised.value.calls_made,
        calls=(),
        pause=PauseInfo(kind="tool_confirm", confirm=raised.value.confirm, outcome="approved"),
    )
    state, _ = complete_tool_confirm(state)
    # The resumed model plans the SAME call again before it answers.
    resolve2, seen2 = _direct_script([("finance_tool", {"k": 1})])
    result = await _run_direct(db, w, resolve2, mcp, resume=state)
    assert mcp.calls == ["finance_tool"]  # once: settled on resume, the re-plan was refused
    assert "direct done" in result.final_text
    assert any("You already called" in str(r) for r in seen2["returns"])


@pytest.mark.asyncio
async def test_other_arguments_are_a_new_call_and_ask_again(db):
    w = await _build_world(db)
    mcp = Mcp()
    resolve, _ = _direct_script([("finance_tool", {"k": 1})])
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    with pytest.raises(TurnPausedError) as first:
        await _run_direct(db, w, resolve, mcp, record=record)
    record.approved.add(first.value.confirm.approval_key)
    resolve2, _ = _direct_script([("finance_tool", {"k": 2})])
    with pytest.raises(TurnPausedError) as second:
        await _run_direct(db, w, resolve2, mcp, record=record)
    assert second.value.confirm.raw_arguments == {"k": 2}
    assert mcp.calls == []


@pytest.mark.asyncio
async def test_the_checkpoint_round_trips_the_card_and_the_approvals(db):
    w = await _build_world(db)
    mcp = Mcp()
    resolve, _ = _direct_script([("finance_tool", {"k": "x" * 500, "n": 3})])
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    with pytest.raises(TurnPausedError) as raised:
        await _run_direct(db, w, resolve, mcp, record=record)
    confirm = raised.value.confirm
    state = ResumeState(
        persona_id=w.persona_b.id,
        skill_id=None,
        calls_made=0,
        calls=(),
        approvals=(("s", "t", "d"),),
        pause=PauseInfo(kind="tool_confirm", confirm=confirm, outcome="approved"),
    )
    back = ResumeState.loads(state.dumps())
    assert back.approvals == (("s", "t", "d"),)
    assert back.pause.confirm == confirm and back.pause.outcome == "approved"
    rows, more = confirm.card_arguments()
    assert more == 0
    assert rows[0]["truncated"] is True and len(rows[0]["value"]) == 200
    assert rows[1] == {"name": "n", "value": "3", "truncated": False}


@pytest.mark.asyncio
async def test_a_read_only_call_inside_a_consult_never_pauses(db):
    w = await _build_world(db)
    await _with_read_tool(db, w)
    mcp = Mcp()
    resolve, seen = _scripts(w, nested_plan=["finance_read"])
    result = await _run(db, w, resolve, mcp)
    assert mcp.calls == ["finance_read"] and "nested done" in result.final_text
    assert seen["nested_returns"]


@pytest.mark.asyncio
async def test_a_continue_of_a_failed_attempt_does_not_ask_about_an_approved_call(db):
    """Continue / a requeued resume replays the stored state: the approvals it holds
    seed the turn's record, so a call the employee approved earlier (whose attempt
    then failed before the call finished) runs without a second card."""
    w = await _build_world(db)
    mcp = Mcp()
    resolve, _ = _direct_script([("finance_tool", {"k": 1})])
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    with pytest.raises(TurnPausedError) as raised:
        await _run_direct(db, w, resolve, mcp, record=record)
    key = raised.value.confirm.approval_key
    # What the failed attempt's checkpoint would hold: no calls, one approval.
    stored = ResumeState(
        persona_id=w.persona_b.id, skill_id=None, calls_made=0, calls=(), approvals=(key,)
    )
    resumed = ResumeState.loads(stored.dumps())
    fresh = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    resolve2, _ = _direct_script([("finance_tool", {"k": 1})])
    result = await _run_direct(db, w, resolve2, mcp, resume=resumed, record=fresh)
    assert mcp.calls == ["finance_tool"] and "direct done" in result.final_text
    assert key in fresh.approved


def test_raw_arguments_are_stored_only_when_they_differ():
    from uuid import uuid4

    from backend.agents.resume import PendingConfirm

    def make(arguments, raw):
        return PendingConfirm(
            tool_call_id="c",
            tool_name="t",
            mcp_server_id=uuid4(),
            mcp_server_name="s",
            mcp_tool="t",
            tool_label="t",
            position=0,
            arguments=arguments,
            raw_arguments=raw,
        )

    same = make({"a": 1}, {"a": 1})
    assert same.to_json()["raw_arguments"] is None
    assert PendingConfirm.from_json(same.to_json()).raw_arguments == {"a": 1}
    redacted = make({"n_chars": 3}, {"name": "abc"})
    assert redacted.to_json()["raw_arguments"] == {"name": "abc"}
    assert PendingConfirm.from_json(redacted.to_json()).raw_arguments == {"name": "abc"}
