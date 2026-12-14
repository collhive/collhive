"""The persona's own prompt in the persona subagent's system prompt.

Drives the real dispatch paths — ``PersonaSubagent.run`` (a chat turn) and
``run_library_skill_step`` (an automation's pinned dispatch) — with a
pydantic-ai ``FunctionModel`` that records the system prompt it was sent;
reuses ``test_skill_instructions_prompt``'s world/skill/run helpers so both
slices exercise one harness. Mocks only the true external seams
(``resolve_model``, the MCP call).

The order is fixed for good: persona prompt -> skill instructions ->
tool-use rules. ``personas.prompt`` replaces the legacy framing sentence
("You are a specialist assistant."); an empty prompt keeps it, and the
whole prompt stays byte-identical to the legacy one.
"""

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.constants import MARKDOWN_FORMAT_INSTRUCTION
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.personas import Persona
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_skill_instructions_prompt import (
    BASE_SYSTEM_PROMPT,
    CURRENT_SYSTEM_PROMPT,
    _drain_background_tasks,
    _recording_tool_loop,
    _run_chat_subagent,
    _skill,
    _world,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    """A per-test session rolled back on teardown — same shape as the others."""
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


BASE_FRAMING = "You are a specialist assistant."
TOOL_USE_RULES = BASE_SYSTEM_PROMPT[len(BASE_FRAMING) + 1 :]
PERSONA_PROMPT = "You are Ada, the finance teammate. Be brief and friendly; sign off as Ada."


async def _persona(db, group: Persona, prompt: str) -> Persona:
    """Give the world's persona (``_world``'s ``group`` — skill groups are
    gone) its prompt."""
    group.prompt = prompt
    await db.flush()
    return group


def test_tool_use_rules_slice_is_the_base_prompt_minus_its_framing():
    """Guards the constant the assertions below are built from."""
    assert BASE_SYSTEM_PROMPT == f"{BASE_FRAMING} {TOOL_USE_RULES}"
    assert TOOL_USE_RULES.startswith("Use the available tools")


@pytest.mark.asyncio
async def test_persona_prompt_replaces_the_framing_sentence(db):
    group, server, user = await _world(db)
    await _persona(db, group, PERSONA_PROMPT)
    await _skill(db, group, server, user, "plain")

    prompt = await _run_chat_subagent(db, group, user, "plain")

    assert prompt == f"{PERSONA_PROMPT}\n\n{TOOL_USE_RULES}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    assert BASE_FRAMING not in prompt


@pytest.mark.asyncio
async def test_persona_prompt_comes_before_skill_instructions_before_tool_rules(db):
    group, server, user = await _world(db)
    await _persona(db, group, f"  {PERSONA_PROMPT}\n")
    await _skill(
        db, group, server, user, "invoices", display_name="Invoices", instructions="Use USD."
    )

    prompt = await _run_chat_subagent(db, group, user, "invoices")

    instructions = "Instructions for this task:\nUse USD."
    assert (
        prompt == f"{PERSONA_PROMPT}\n\n{instructions}\n\n"
        f"{TOOL_USE_RULES}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )
    assert (
        prompt.index(PERSONA_PROMPT)
        < prompt.index("Use USD.")
        < prompt.index("Use the available tools")
    )


@pytest.mark.parametrize("empty", ["", "  \n\t "])
@pytest.mark.asyncio
async def test_empty_persona_prompt_leaves_the_prompt_byte_identical(db, empty):
    group, server, user = await _world(db)
    await _persona(db, group, empty)
    await _skill(db, group, server, user, "plain")

    prompt = await _run_chat_subagent(db, group, user, "plain")

    assert prompt == CURRENT_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_persona_created_without_a_prompt_keeps_the_base_prompt(db):
    """A run always has a persona now; one created without
    setting ``prompt`` (the column default) behaves like an empty prompt."""
    group, server, user = await _world(db)
    await _skill(db, group, server, user, "plain")

    prompt = await _run_chat_subagent(db, group, user, "plain")

    assert prompt == CURRENT_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_another_personas_prompt_never_leaks_in(db):
    group, server, user = await _world(db)
    other_group, _, _ = await _world(db)
    await _persona(db, other_group, "OTHER PERSONA PROMPT")
    await _skill(db, group, server, user, "plain")

    prompt = await _run_chat_subagent(db, group, user, "plain")

    assert prompt == CURRENT_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_pinned_dispatch_uses_the_backing_personas_prompt_too(db):
    """An automation's library_skill ai_step (pinned dispatch) builds
    its prompt through the same assembly: persona prompt, then the pinned
    skill's instructions, then the rules."""
    group, server, user = await _world(db)
    await _persona(db, group, PERSONA_PROMPT)
    pinned = await _skill(db, group, server, user, "pinned", instructions="Three bullets.")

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
    assert seen[0] == (
        f"{PERSONA_PROMPT}\n\nInstructions for this task:\nThree bullets.\n\n"
        f"{TOOL_USE_RULES}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )
