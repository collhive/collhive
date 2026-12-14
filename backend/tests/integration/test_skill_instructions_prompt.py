"""Skill instructions in the persona subagent's system prompt.

Drives the real dispatch paths — ``PersonaSubagent.run`` (a chat turn's
subagent) and ``run_library_skill_step`` (an automation's pinned dispatch)
— with a pydantic-ai ``FunctionModel`` that records the system prompt it was
actually sent. Mocks only the true external seams: ``resolve_model`` and the
MCP tool call.

- every run registers exactly ONE skill — the routed
  one in chat, the pinned one in an automation — so both paths append that
  skill's instructions as the task prompt, and a sibling skill offered by
  the same persona never contributes its instructions.
- A skill whose instructions are empty (or whitespace-only) leaves the
  prompt BYTE-IDENTICAL to the legacy prompt, pinned below as a literal.
"""

import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import ConsultTarget, PersonaSubagent
from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.constants import DEFAULT_PGCRYPTO_KEY, MARKDOWN_FORMAT_INSTRUCTION
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import connect, make_persona, offer_skill
from backend.tests.fixtures.prompt_capture import strict_prompt_of
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

# The persona subagent's system prompt exactly as it was before skill instructions
# (backend/agents/groups/base.py) — a turn whose skills carry no instructions must
# still send precisely this.
BASE_SYSTEM_PROMPT = (
    "You are a specialist assistant. Use the available tools to fulfil the "
    "user's request. You may call more than one tool in sequence when a "
    "prerequisite call is needed (for example, a tool that lists valid values "
    "before the tool that uses them) — you are not limited to one call. Only "
    "call a tool when its use is justified by the user's request; you must use "
    "at least one tool to make progress on the request rather than answering "
    "from your own knowledge. "
    "Once you have what you need, write the answer for the user — never write a "
    "tool/function call, its arguments or raw JSON as text instead of making the "
    "call; use a code block only for actual code or data the answer needs.\n\n"
    "IMPORTANT: When the user's message contains a note such as "
    '"[The user attached N image(s).]", an image IS already attached. '
    "Do NOT request the user to provide an image — call the appropriate tool "
    "and pass the available information as arguments.\n\n"
    "IMPORTANT: If your tool call(s) failed or you were unable to complete the "
    "request, say so honestly in your response. Never claim an action succeeded "
    "(e.g. that something was imported, created, sent, or changed) when the tool "
    "that would have performed it did not succeed."
)
# The prompt's order is fixed for good: framing ->
# skill instructions -> tool-use rules. The instructions block therefore
# now sits BETWEEN the framing sentence and the rules, not after the rules.
BASE_FRAMING = "You are a specialist assistant."
TOOL_USE_RULES = BASE_SYSTEM_PROMPT[len(BASE_FRAMING) + 1 :]
# Every answering prompt now ends with the one fixed Markdown rule,
# so "no persona prompt, no instructions" is the legacy prompt plus that rule.
CURRENT_SYSTEM_PROMPT = f"{BASE_SYSTEM_PROMPT}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"


def _with_instructions(block: str) -> str:
    return f"{BASE_FRAMING}\n\n{block}\n\n{TOOL_USE_RULES}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _world(db: AsyncSession) -> tuple[Persona, McpServer, User]:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": KEY},
    )
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
    # The persona the skills are offered by (skill groups are gone; the local name `group` is kept
    # so the tests read unchanged).
    group = await make_persona(db, model_id=model.id)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    await set_system_models(db, "supervisor", model.id)
    user = User(
        email=f"user-{uuid.uuid4()}@test.local",
        display_name="User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return group, server, user


async def _skill(
    db: AsyncSession,
    group: Persona,
    server: McpServer,
    user: User,
    name: str,
    *,
    display_name: str | None = None,
    instructions: str = "",
) -> Skill:
    skill = Skill(
        name=name,
        display_name=display_name or name,
        enabled=True,
        instructions=instructions,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t", mutating=False))
    await db.flush()
    # The persona offers the skill and the user is connected to it.
    await offer_skill(db, group.id, skill.id)
    await connect(db, user.id, group.id)
    return skill


def _system_prompt_of(messages: list[ModelMessage]) -> str:
    prompt = strict_prompt_of(messages)
    assert prompt, "the model received no prompt"
    return prompt


def _recording_tool_loop(call_tool: str | None, seen: list[str]):
    """Records the system prompt; calls *call_tool* once (``None``: never)."""
    n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(_system_prompt_of(messages))
        n[0] += 1
        if n[0] == 1 and call_tool is not None:
            return ModelResponse(parts=[ToolCallPart(tool_name=call_tool, args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    return model_fn


async def _run_chat_subagent(
    db: AsyncSession,
    group: Persona,
    user: User,
    call: str,
    *,
    consultable: tuple[ConsultTarget, ...] = (),
    tool_call: bool = True,
) -> str:
    """Run the persona subagent for the routed skill named *call* (issue
    one skill per run) and return the system prompt it sent."""
    persona = group
    skill_id = (await db.execute(select(Skill.id).where(Skill.name == call))).scalar_one()
    seen: list[str] = []
    model_fn = _recording_tool_loop(call if tool_call else None, seen)

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    async def _mcp_result(*args, **kwargs):
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        await PersonaSubagent(persona.id, skill_id).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="please help",
            db=db,
            consultable=consultable,
        )
    await _drain_background_tasks()
    assert seen, "the tool-loop model was never invoked"
    assert len(set(seen)) == 1, "the system prompt must not change between loop iterations"
    return seen[0]


@pytest.mark.asyncio
async def test_chat_turn_appends_only_the_routed_skills_instructions(db):
    """A chat turn runs the ONE routed skill, so its
    instructions are the task prompt; a sibling skill the same persona
    offers (non-empty instructions) never appears."""
    group, server, user = await _world(db)
    await _skill(
        db,
        group,
        server,
        user,
        "invoices",
        display_name="Invoices",
        instructions="Always report totals in USD.",
    )
    await _skill(db, group, server, user, "plain", display_name="Plain", instructions="PLAIN RULES")

    prompt = await _run_chat_subagent(db, group, user, "invoices")

    assert prompt.startswith(BASE_FRAMING), "the framing must stay in front"
    assert prompt == _with_instructions("Instructions for this task:\nAlways report totals in USD.")
    assert "PLAIN RULES" not in prompt


@pytest.mark.asyncio
async def test_empty_or_whitespace_instructions_leave_the_prompt_byte_identical(db):
    group, server, user = await _world(db)
    await _skill(db, group, server, user, "empty-one")
    await _skill(db, group, server, user, "blank-one", instructions="  \n\t ")

    assert await _run_chat_subagent(db, group, user, "empty-one") == CURRENT_SYSTEM_PROMPT
    assert await _run_chat_subagent(db, group, user, "blank-one") == CURRENT_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_pinned_dispatch_appends_only_the_pinned_skills_instructions(db):
    """An automation's library_skill ai_step (pinned dispatch): the
    pinned skill's instructions are appended as the task prompt, and a
    sibling skill's instructions — though non-empty — never appear."""
    group, server, user = await _world(db)
    pinned = await _skill(
        db, group, server, user, "pinned", instructions="Summarise in three bullets."
    )
    await _skill(db, group, server, user, "sibling", instructions="SIBLING-ONLY RULES")

    seen: list[str] = []
    tool_loop_fn = _recording_tool_loop("pinned", seen)
    calls = {"n": 0}

    def synth_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised"

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_fn)
        return FunctionModel(synth_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=pinned.id,
            prompt="do the thing",
        )
    await _drain_background_tasks()

    assert result.skill_name == "pinned"
    assert seen, "the tool-loop model was never invoked"
    assert seen[0] == _with_instructions("Instructions for this task:\nSummarise in three bullets.")
    assert "SIBLING-ONLY RULES" not in seen[0]


@pytest.mark.asyncio
async def test_skill_whose_only_tools_are_on_a_disabled_server_runs_tool_less(db):
    """A skill whose every declared tool sits on a disabled server registers
    no tool this turn. It runs tool-less: its instructions
    ARE the task block, under the tool-less rules (not the tool-use rules),
    with no tool offered — ``consult_persona`` included, even with a consult
    target. (Before, its instructions were dropped and only a consult
    target kept the run alive.)"""
    group, server, user = await _world(db)
    disabled = McpServer(
        display_name=f"Disabled Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp-off",
        enabled=False,
        auth_type="none",
    )
    db.add(disabled)
    await db.flush()
    await _skill(db, group, server, user, "live", display_name="Live", instructions="LIVE RULES")
    await _skill(
        db, group, disabled, user, "offline", display_name="Offline", instructions="OFFLINE RULES"
    )
    persona = group
    target = ConsultTarget(
        persona_id=persona.id,
        persona_name=persona.name,
        description="live things",
    )

    prompt = await _run_chat_subagent(
        db, group, user, "offline", consultable=(target,), tool_call=False
    )

    assert prompt.startswith(f"{BASE_FRAMING}\n\nInstructions for this task:\nOFFLINE RULES\n\n")
    assert "LIVE RULES" not in prompt
    assert "consult_persona" not in prompt
    assert TOOL_USE_RULES not in prompt
    assert "You have no tools for this task" in prompt


@pytest.mark.asyncio
async def test_pinned_dispatch_with_empty_instructions_is_byte_identical(db):
    """A pinned run whose skill has no instructions sends exactly the legacy
    prompt — a sibling's non-empty instructions don't leak in."""
    group, server, user = await _world(db)
    pinned = await _skill(db, group, server, user, "pinned-empty")
    await _skill(db, group, server, user, "sibling", instructions="SIBLING-ONLY RULES")

    seen: list[str] = []
    tool_loop_fn = _recording_tool_loop("pinned-empty", seen)
    calls = {"n": 0}

    def synth_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised"

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_fn)
        return FunctionModel(synth_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=pinned.id,
            prompt="do the thing",
        )
    await _drain_background_tasks()

    assert seen, "the tool-loop model was never invoked"
    assert seen[0] == CURRENT_SYSTEM_PROMPT
