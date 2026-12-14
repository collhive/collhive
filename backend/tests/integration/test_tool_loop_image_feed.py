"""Image feed on the persona tool loop (replaces
``test_supervisor_tool_image_feed.py``, whose Supervisor synthesis call no
longer exists).

A tool that returns an image: the loop's model is given the image as
``BinaryContent`` when it declares the image modality, and never the
base64 as prompt text either way. Drives the real ``PersonaSubagent`` tool
loop; only ``resolve_model`` (``FunctionModel``s that record what each
request carried) and the MCP transport are faked.

Scenarios
---------
1. Vision model + tool image -> BinaryContent with the right media type and
   bytes; the tool-return text carries a placeholder, not the base64.
2. Non-vision model + the same image -> no BinaryContent; placeholder only.
3. Text-only tool result -> no BinaryContent, the result as returned.
4. Invalid base64 on a vision model -> skipped, no crash.
5. Disallowed media type (image/svg+xml) on a vision model -> skipped.
6. The vision primary fails, the persona's non-vision backup runs the loop
   -> the backup is never sent the image.
"""

from __future__ import annotations

import base64
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai.exceptions import ModelHTTPError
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
from backend.db.models.providers import LlmModel
from backend.tests.fixtures.persona_access import attach_server, connect
from backend.tests.integration.test_persona_routing import (
    _make_persona,
    _make_provider,
    _make_server,
    _make_user,
)
from backend.tests.integration.test_persona_routing import db as _routing_db

db = _routing_db  # the same per-test transactional session fixture

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
_PNG_B64 = base64.b64encode(_PNG).decode()


def _image_result(data: str = _PNG_B64, mime: str = "image/png") -> dict:
    return {
        "content": [
            {"type": "text", "text": "rendered"},
            {"type": "image", "data": data, "mimeType": mime},
        ]
    }


async def _model_row(db, provider_id, modalities: list[str]) -> LlmModel:
    row = LlmModel(
        provider_id=provider_id,
        model_identifier=f"m-{uuid.uuid4()}",
        display_name="M",
        modalities=modalities,
    )
    db.add(row)
    await db.flush()
    return row


class _Recorder:
    """A tool-loop model: first request calls ``render``; the second records
    what the request carried (binary parts, tool-return text) and answers."""

    def __init__(self) -> None:
        self.n = 0
        self.binary: list[BinaryContent] = []
        self.tool_return_text = ""

    def fn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.n += 1
        if self.n == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="render", args={})])
        last = messages[-1]
        assert isinstance(last, ModelRequest)
        for part in last.parts:
            if isinstance(part, ToolReturnPart):
                self.tool_return_text = part.model_response_str()
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                self.binary.extend(c for c in part.content if isinstance(c, BinaryContent))
        return ModelResponse(parts=[TextPart(content="described")])


async def _run(db, *, modalities: list[str], tool_result: Any, backup_modalities=None):
    provider = await _make_provider(db)
    primary = await _model_row(db, provider.id, modalities)
    backup = (
        await _model_row(db, provider.id, backup_modalities)
        if backup_modalities is not None
        else None
    )
    server = await _make_server(db, "render")
    persona = await _make_persona(
        db,
        primary.id,
        f"img-{uuid.uuid4().hex[:8]}",
        backup_model_id=backup.id if backup is not None else None,
    )
    await attach_server(db, persona.id, server.id, None)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    primary_rec = _Recorder()
    backup_rec = _Recorder()

    def failing(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=500, model_name="primary")

    async def _resolve(model_id, _db):
        if backup is not None and model_id == backup.id:
            return FunctionModel(backup_rec.fn)
        return FunctionModel(failing if backup is not None else primary_rec.fn)

    async def _mcp(*args: Any, **kwargs: Any) -> Any:
        return tool_result

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="render the scene",
            db=db,
        )
    assert result.final_text == "described"
    return backup_rec if backup is not None else primary_rec, result


@pytest.mark.asyncio
async def test_vision_model_is_given_the_tool_image(db):
    rec, result = await _run(db, modalities=["image"], tool_result=_image_result())
    assert len(rec.binary) == 1
    assert rec.binary[0].media_type == "image/png"
    assert rec.binary[0].data == _PNG
    assert _PNG_B64 not in rec.tool_return_text
    assert "image omitted: image/png" in rec.tool_return_text
    # The raw result is untouched for the client's tool_image frame.
    assert result.tool_result == _image_result()


@pytest.mark.asyncio
async def test_non_vision_model_gets_the_placeholder_only(db):
    rec, _ = await _run(db, modalities=[], tool_result=_image_result())
    assert rec.binary == []
    assert _PNG_B64 not in rec.tool_return_text
    assert "image omitted: image/png" in rec.tool_return_text


@pytest.mark.asyncio
async def test_text_only_result_feeds_no_binary(db):
    text_result = {"content": [{"type": "text", "text": "plain"}]}
    rec, _ = await _run(db, modalities=["image"], tool_result=text_result)
    assert rec.binary == []
    assert "plain" in rec.tool_return_text


@pytest.mark.asyncio
async def test_invalid_base64_is_skipped_without_crashing(db):
    rec, _ = await _run(db, modalities=["image"], tool_result=_image_result(data="!!not-b64!!"))
    assert rec.binary == []
    assert "!!not-b64!!" not in rec.tool_return_text


@pytest.mark.asyncio
async def test_disallowed_media_type_is_skipped(db):
    rec, _ = await _run(db, modalities=["image"], tool_result=_image_result(mime="image/svg+xml"))
    assert rec.binary == []
    assert _PNG_B64 not in rec.tool_return_text


@pytest.mark.asyncio
async def test_non_vision_backup_is_never_sent_the_image(db):
    rec, _ = await _run(db, modalities=["image"], tool_result=_image_result(), backup_modalities=[])
    assert rec.n == 2  # the backup ran the loop
    assert rec.binary == []
    assert _PNG_B64 not in rec.tool_return_text
