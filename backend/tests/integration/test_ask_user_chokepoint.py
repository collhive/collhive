# ruff: noqa: F811 - the `db` fixture is imported from test_builtin_tools by name
"""``ask_user`` at the chokepoint without a chat turn: the
read-only ceiling of an automation lets the call through to the handler (the tool
changes nothing), which refuses it with a sentence the model reads - the run goes
on, nothing pauses - and the built-in manifest lists the tool as read-only, so a
persona attaches it explicitly like every other built-in."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select

from backend.agents.automation_ctx import ceiling_context
from backend.agents.llm import _retry_feedback_of
from backend.builtin_tools.ask_user import UNATTENDED_REFUSAL
from backend.builtin_tools.registry import builtin_manifest
from backend.db.constants import TraceEventType
from backend.db.models.governance import AgentTraceEvent
from backend.tests.integration.test_builtin_tools import _turn, _world, db  # noqa: F401
from backend.tests.integration.test_environment_sessions_persona import _call, _script

pytestmark = pytest.mark.asyncio

ASK = {"question": "Which one?", "options": [{"label": "A"}, {"label": "B"}]}


async def test_in_an_automation_the_call_is_refused_back_to_the_model_with_a_sentence(db):
    w = await _world(db, attach=["ask_user"])
    model, seen = _script(_call("ask_user", **ASK), ModelResponse(parts=[TextPart("I decided: A")]))
    async with ceiling_context("read_only"):
        result, audit_id, _ = await _turn(db, w, model)

    assert "ask_user" in {t.name for t in seen[0][1].function_tools}
    # The model's second request carries the refusal as its retry prompt.
    retry_texts = [
        str(feedback[0])
        for m in seen[1][0]
        for p in getattr(m, "parts", [])
        if (feedback := _retry_feedback_of(p)) is not None
    ]
    assert any(UNATTENDED_REFUSAL in t for t in retry_texts)
    # Not a hard denial: no autonomy_denied row, and the run finished.
    events = (
        (
            await db.execute(
                select(AgentTraceEvent.event_type).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert TraceEventType.AUTONOMY_DENIED not in events
    assert result is not None


async def test_the_manifest_lists_the_tool_as_read_only_with_the_documented_schema():
    [tool] = [t for t in builtin_manifest()["tools"] if t["name"] == "ask_user"]
    assert tool["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    schema = tool["inputSchema"]
    assert schema["required"] == ["question", "options"]
    assert schema["properties"]["options"]["minItems"] == 2
    assert schema["properties"]["options"]["maxItems"] == 6
    assert schema["properties"]["allow_other"]["default"] is True
    assert schema["properties"]["multiple"]["default"] is False
