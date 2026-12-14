"""The step-limit synthesis prompt (``synthesise_tool_calls``) is a live
answering path: no plain-prose / no-code-fence rule, and the Markdown rule last (after
the consult relay rule when the turn consulted someone)."""

import uuid
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents._history import LoadedHistory
from backend.agents.groups.base import CONSULT_RELAY_RULE, SubagentToolCall
from backend.agents.supervisor import synthesise_tool_calls
from backend.constants import CONSULT_PERSONA_TOOL_NAME, MARKDOWN_FORMAT_INSTRUCTION
from backend.providers.labels import ModelLabel, tag_model


async def _synthesis_instructions(tool_name: str) -> str:
    seen: list[str] = []

    async def sfn(messages: list[ModelMessage], info: AgentInfo):
        seen.append(info.instructions or "")
        yield "answer"

    def fn(messages: list[ModelMessage], info: AgentInfo):  # pragma: no cover - streaming only
        raise AssertionError("not used")

    model = FunctionModel(fn, stream_function=sfn)
    tag_model(model, ModelLabel("m", "m", context_window=100_000, max_output_tokens=1000))
    call = SubagentToolCall(
        skill_name=tool_name,
        mcp_server_name="srv",
        mcp_tool=tool_name,
        arguments={},
        tool_result="ok",
    )
    with patch("backend.agents.llm.write_trace_event"):
        await synthesise_tool_calls(
            model,
            "question",
            [call],
            message_history=LoadedHistory(),
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )
    return seen[0]


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_synthesis_prompt_ends_with_the_markdown_rule_and_has_no_plain_prose_rule():
    prompt = await _synthesis_instructions("t")
    assert prompt.endswith(f" {MARKDOWN_FORMAT_INSTRUCTION}")
    assert "plain natural-language prose" not in prompt
    assert "code fences" not in prompt
    assert "use a code block only for actual code or data the answer needs" in prompt
    assert CONSULT_RELAY_RULE not in prompt


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_synthesis_prompt_puts_the_markdown_rule_after_the_consult_relay_rule():
    prompt = await _synthesis_instructions(CONSULT_PERSONA_TOOL_NAME)
    assert prompt.endswith(f"{CONSULT_RELAY_RULE} {MARKDOWN_FORMAT_INSTRUCTION}")
