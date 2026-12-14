"""Images in tool results: a result that came with
an image is never stubbed - the image rides in the same request, cannot be read
again through ``read_more``, and a stub must never leave a half-removed result.
Other old results in the same loop are still compacted.

Drives the real ``PersonaSubagent`` loop with a tagged ``FunctionModel`` that
declares the image modality; only ``resolve_model`` and the MCP transport are
faked (the harness of ``test_tool_loop_image_feed.py``).
"""

from __future__ import annotations

import base64
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.groups.base import PersonaSubagent
from backend.providers.labels import ModelLabel, tag_model
from backend.tests.fixtures.persona_access import attach_server, connect
from backend.tests.integration.test_persona_routing import (
    _make_persona,
    _make_provider,
    _make_server,
    _make_user,
)
from backend.tests.integration.test_persona_routing import db as _routing_db
from backend.tests.integration.test_tool_loop_image_feed import _model_row

db = _routing_db

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
_PNG_B64 = base64.b64encode(_PNG).decode()
IMAGE_AT = 2  # the call that returns an image


def _result(n: int) -> dict:
    content: list[dict] = [{"type": "text", "text": f"R{n}-" + "x" * 5000}]
    if n == IMAGE_AT:
        content.append({"type": "image", "data": _PNG_B64, "mimeType": "image/png"})
    return {"content": content}


@pytest.mark.asyncio
async def test_a_result_with_an_image_stays_whole_and_the_others_are_compacted(db):
    provider = await _make_provider(db)
    model_row = await _model_row(db, provider.id, ["image"])
    server = await _make_server(db, "render")
    persona = await _make_persona(db, model_row.id, f"img-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, server.id, None)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    seen: list[list[ModelMessage]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        made = sum(
            1
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        )
        if made < 8:
            return ModelResponse(parts=[ToolCallPart(tool_name="render", args={"n": made})])
        return ModelResponse(parts=[TextPart("described")])

    model = FunctionModel(fn)
    tag_model(model, ModelLabel("m", "m", None, tool_result_chars=8_000, context_window=10_000))
    calls = iter(range(100))

    async def _resolve(model_id, _db):
        return model

    async def _mcp(*args: Any, **kwargs: Any) -> Any:
        return _result(next(calls))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=user.id, audit_event_id=uuid.uuid4(), sequence=1, message="render", db=db
        )
    assert result.final_text == "described"

    final = seen[-1]
    returns = [
        p
        for m in final
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    stubbed = [
        i
        for i, p in enumerate(returns)
        if isinstance(p.content, str) and p.content.startswith("Output of `render`")
    ]
    # Older text-only results were compacted; the image result (index 2) was not.
    assert stubbed and IMAGE_AT not in stubbed
    assert "R2-" in str(returns[IMAGE_AT].content)
    # Its image is still in the request, whole.
    images = [
        c
        for m in final
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart) and not isinstance(p.content, str)
        for c in p.content
        if isinstance(c, BinaryContent)
    ]
    assert [i.data for i in images] == [_PNG]
