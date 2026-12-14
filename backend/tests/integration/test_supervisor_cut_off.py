"""``Supervisor.run`` reports an answer cut off by the model's output limit
``SupervisorResult.cut_off`` is set on the tool-loop path, the
tool-less path and the step-limit summary path, and ``None`` on a normal
answer. The real ``Supervisor`` and ``PersonaSubagent`` over the real test
database, with only model resolution and the MCP transport patched (the
harness of ``test_persona_routing.py`` / ``test_tool_call_limits.py``)."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.tests.fixtures.cut_off_wire import Reply, wire_model
from backend.tests.fixtures.persona_access import attach_server, connect, conversation_selecting
from backend.tests.integration.test_persona_routing import (
    _make_persona,
    _mcp_ok,
    _run,
    _world,
    db,  # noqa: F401 — pytest fixture
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


def _tool_then(reason: str, answer: str = "The report covers revenue and"):
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="t_alpha", args={})])
        return ModelResponse(parts=[TextPart(answer)], finish_reason=reason)

    return fn


async def _persona_world(db, *, attach: bool = True):
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"cut-{uuid.uuid4().hex[:8]}")
    if attach:
        await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)
    return w, persona, conversation


@pytest.mark.asyncio
async def test_a_tool_loop_answer_cut_off_after_a_tool_call_is_reported(db):
    w, _persona, conversation = await _persona_world(db)

    async def _resolve(model_id, _db):
        return FunctionModel(_tool_then("length"))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await _run(db, w, conversation.id)
    assert result.response == "The report covers revenue and"
    assert result.cut_off is not None
    assert result.cut_off.reason == "length"
    assert result.mcp_tool == "t_alpha"


@pytest.mark.asyncio
async def test_a_normal_tool_loop_answer_is_not_cut_off(db):
    w, _persona, conversation = await _persona_world(db)

    async def _resolve(model_id, _db):
        return FunctionModel(_tool_then("stop"))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await _run(db, w, conversation.id)
    assert result.cut_off is None


@pytest.mark.asyncio
async def test_a_tool_less_persona_answer_cut_off_is_reported(db):
    w, _persona, conversation = await _persona_world(db, attach=False)

    async def _resolve(model_id, _db):
        return wire_model("m1", [Reply("Half an answer", "length", 12)], [])

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        result = await _run(db, w, conversation.id)
    assert result.response == "Half an answer"
    assert result.cut_off is not None and result.cut_off.output_tokens == 12


@pytest.mark.asyncio
async def test_a_step_limit_summary_cut_off_is_reported(db):
    """The persona hits its hard limit; the Supervisor summarises what was
    gathered on the persona's model — and that summary ends on the output
    limit."""
    w, persona, conversation = await _persona_world(db)
    persona.tool_call_hard_limit = 2
    await db.flush()
    n = [0]

    def runaway(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        return ModelResponse(parts=[ToolCallPart(tool_name="t_alpha", args={"n": n[0]})])

    resolved = [0]

    async def _resolve(model_id, _db):
        # The first model is the persona's tool loop; the next one is the
        # summary the Supervisor asks for when the loop was stopped.
        resolved[0] += 1
        if resolved[0] == 1:
            return FunctionModel(runaway)
        return wire_model("summariser", [Reply("So far the calls found", "length", 9)], [])

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await _run(db, w, conversation.id)
    assert result.response == "So far the calls found"
    assert result.cut_off is not None
    assert result.cut_off.model_name == "summariser"
