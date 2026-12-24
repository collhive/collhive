"""Unit tests for image-aware routing (re-keyed onto personas).

The routing call (multi-persona conversations only) is
text-only — no image bytes are passed to it. When a user attaches an image,
a text marker is appended to the message so the model knows an image exists
and does NOT ask for one.

All tests are hermetic: FunctionModel, no live LLM, no database.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.backups import ResolvedModels
from backend.agents.groups.base import SubagentRunResult
from backend.agents.llm import BackupList
from backend.agents.supervisor import Supervisor, _build_route_model
from backend.constants import IMAGE_ATTACHMENT_ROUTING_MARKER


def _persona(name: str) -> Any:
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        description=f"{name} things",
        icon_url=None,
        owner_user_id=None,
        model_id=uuid4(),
        # Read by the Supervisor's effective tool-call limits.
        tool_call_hard_limit=10,
        tool_call_soft_limit=None,
        tool_failure_retry_limit=10,
    )


@contextmanager
def _two_personas(a: Any, b: Any):
    with (
        patch(
            "backend.agents.supervisor._supervisor.live_selection",
            new=AsyncMock(return_value=[a, b]),
        ),
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield


def _routing_message(plain: str, n_images: int) -> str:
    return f"{plain}\n\n{IMAGE_ATTACHMENT_ROUTING_MARKER.format(n_images)}"


def test_image_attachment_routing_marker_format():
    """The marker constant must render correctly for 1 and 3 images."""
    assert IMAGE_ATTACHMENT_ROUTING_MARKER.format(1) == "[The user attached 1 image(s).]"
    assert IMAGE_ATTACHMENT_ROUTING_MARKER.format(3) == "[The user attached 3 image(s).]"


def test_routing_message_marker_reflects_attachment_count():
    """routing_message must embed the exact count of attachments."""
    for n in (1, 2, 5):
        msg = _routing_message("analyse these", n)
        assert IMAGE_ATTACHMENT_ROUTING_MARKER.format(n) in msg


def test_route_model_is_a_closed_enum_over_persona_ids():
    """The route output's ``persona_id`` is a closed enum over the live
    selection's ids — nothing else validates."""
    ids = [str(uuid4()), str(uuid4())]
    model = _build_route_model(ids)
    assert model(persona_id=ids[0]).persona_id == ids[0]
    with pytest.raises(ValueError):
        model(persona_id=str(uuid4()))


@pytest.mark.asyncio
async def test_routing_input_carries_the_marker_and_no_binary_content():
    """Two personas + an image: the routing call sees the text marker and
    no BinaryContent; the persona's run gets the bytes."""
    a, b = _persona("alpha"), _persona("beta")
    seen_prompts: list[list[Any]] = []

    def route_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for m in messages:
            for part in getattr(m, "parts", []):
                if isinstance(part, UserPromptPart):
                    content = part.content
                    seen_prompts.append(content if isinstance(content, list) else [content])
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(b.id)})]
        )

    run_kwargs: dict[str, Any] = {}

    class _FakeSubagent:
        def __init__(self, persona_id: Any, skill_id: Any, detail_level: Any = None) -> None:
            run_kwargs["persona_id"] = persona_id
            run_kwargs["skill_id"] = skill_id

        async def run(self, **kwargs: Any) -> SubagentRunResult:
            run_kwargs.update(kwargs)
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=kwargs["sequence"],
                direct_answer="beta answered",
            )

    image = BinaryContent(data=b"\x89PNG", media_type="image/png")
    with (
        _two_personas(a, b),
        # The Supervisor's model list — read through the shared
        # model-settings service, which this db-less test cannot query.
        patch(
            "backend.agents.supervisor.resolve_system_models",
            new=AsyncMock(
                return_value=ResolvedModels(FunctionModel(route_fn), BackupList(), uuid4())
            ),
        ),
        patch("backend.agents.supervisor.PersonaSubagent", _FakeSubagent),
        patch("backend.agents.supervisor.write_trace_event"),
        # The routing call's own LLM_STEP_MODELS row: a fire-and-forget insert on the
        # app's real engine that strands a connection when the loop closes.
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        result = await Supervisor().run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            message="what is in this picture?",
            db=AsyncMock(),
            conversation_id=uuid4(),
            attachments=[image],
        )

    assert result.response == "beta answered"
    assert run_kwargs["persona_id"] == b.id
    assert run_kwargs["skill_id"] is None
    assert run_kwargs["attachments"] == [image]
    assert IMAGE_ATTACHMENT_ROUTING_MARKER.format(1) in run_kwargs["message"]
    assert seen_prompts, "the routing call never ran"
    flat = [p for prompt in seen_prompts for p in prompt]
    assert not any(isinstance(p, BinaryContent) for p in flat)
    assert any(IMAGE_ATTACHMENT_ROUTING_MARKER.format(1) in str(p) for p in flat)
