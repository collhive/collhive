"""Every agent's per-run prompt reaches the model on EVERY request.

pydantic-ai adds an agent's ``system_prompt`` parts only when the run's
``message_history`` is empty, so from a conversation's second turn on a
``system_prompt=`` prompt (the persona's prompt, an invoked skill's
instructions, the tool rules) was silently dropped. ``instructions=`` is sent
on every request. These tests run each agent purpose on a SECOND turn (a
non-empty history) and assert the prompt is in what the model received.
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.chat_policy import EffectivePolicy, run_policy_guard
from backend.agents.groups.base import PersonaSubagent, SubagentToolCall
from backend.agents.supervisor import Supervisor, _Clarify, synthesise_tool_calls
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import Skill
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import attach_server, connect, offer_skill
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_admin_agent_tool_loop import (
    _make_admin_user,
    _make_provider_and_model,
)
from backend.tests.integration.test_persona_routing import (
    _make_persona,
    _mcp_ok,
    _world,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

PERSONA_PROMPT = "PERSONA-PROMPT-6 you are the finance persona."
SKILL_TEXT = "SKILL-INSTRUCTIONS-6 answer in bullet points."
HISTORY = [
    {"role": "user", "content": "first question"},
    {"role": "assistant", "content": "first answer"},
]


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


def _recorder(prompts: list[str], *, call_tool: str | None = None, answer: str = "done"):
    """A FunctionModel fn recording the prompt of every request; optionally
    calls *call_tool* once first."""
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts.append(prompt_of(messages))
        n[0] += 1
        if n[0] == 1 and call_tool is not None:
            return ModelResponse(parts=[ToolCallPart(tool_name=call_tool, args={})])
        return ModelResponse(parts=[TextPart(content=answer)])

    return fn


async def _skill(db, persona) -> Skill:
    skill = Skill(
        name=f"s-{uuid.uuid4().hex[:8]}",
        display_name="S",
        enabled=True,
        instructions=SKILL_TEXT,
    )
    db.add(skill)
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    return skill


async def _run_persona(db, w, persona, skill, fn, **kwargs):
    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        return await PersonaSubagent(persona.id, skill.id if skill else None).run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="second question",
            message_history=HISTORY,
            db=db,
            **kwargs,
        )


@pytest.mark.asyncio
async def test_tool_loop_sends_persona_prompt_and_skill_instructions_on_a_second_turn(db):
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"p-{uuid.uuid4().hex[:8]}")
    persona.prompt = PERSONA_PROMPT
    await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    await connect(db, w.user.id, persona.id)
    skill = await _skill(db, persona)

    prompts: list[str] = []
    result = await _run_persona(db, w, persona, skill, _recorder(prompts, call_tool="t_alpha"))

    assert result.final_text == "done"
    assert len(prompts) == 2  # the call round and the final answer, both with history
    for prompt in prompts:
        assert PERSONA_PROMPT in prompt
        assert SKILL_TEXT in prompt


@pytest.mark.asyncio
async def test_tool_less_run_sends_persona_prompt_and_skill_instructions_on_a_second_turn(db):
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"p-{uuid.uuid4().hex[:8]}")
    persona.prompt = PERSONA_PROMPT
    await connect(db, w.user.id, persona.id)
    skill = await _skill(db, persona)  # offers no tool: the run is tool-less

    prompts: list[str] = []
    result = await _run_persona(db, w, persona, skill, _recorder(prompts, answer="tool-less"))

    assert result.direct_answer == "tool-less"
    assert len(prompts) == 1
    assert PERSONA_PROMPT in prompts[0]
    assert SKILL_TEXT in prompts[0]
    assert "You have no tools for this task" in prompts[0]


@pytest.mark.asyncio
async def test_answer_from_gathered_sends_the_prompt_on_a_second_turn(db):
    """The tools-free final call, with history."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"p-{uuid.uuid4().hex[:8]}")
    persona.prompt = PERSONA_PROMPT
    skill = await _skill(db, persona)

    prompts: list[str] = []
    answer, _streamed = await PersonaSubagent(persona.id, skill.id)._answer_from_gathered(
        persona=persona,
        skill=skill,
        model=FunctionModel(_recorder(prompts, answer="gathered")),
        backups=[],
        streamer=None,
        attachments=[],
        message="second question",
        calls=[],
        failed_calls=[],
        audit_event_id=uuid.uuid4(),
        seq_ref=[1],
        message_history=HISTORY,
        usage_out=None,
        hard_limit=5,
    )

    assert answer == "gathered"
    assert PERSONA_PROMPT in prompts[0]
    assert SKILL_TEXT in prompts[0]


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_synthesis_sends_its_prompt_on_a_second_turn():
    prompts: list[str] = []
    call = SubagentToolCall(
        skill_name="skill-a",
        mcp_server_name="srv",
        mcp_tool="t",
        arguments={},
        tool_result="RESULT-6",
    )

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        prompts.append(prompt_of(messages))
        yield "synth"

    answer = await synthesise_tool_calls(
        FunctionModel(_recorder([], answer="synth"), stream_function=stream_fn),
        "second question",
        [call],
        message_history=HISTORY,
        audit_event_id=None,
        seq=[0],
    )

    assert answer == "synth"
    assert prompts, "the synthesis model was never called"
    assert "ground" in prompts[0].lower() or "tool call" in prompts[0].lower()


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_supervisor_routing_sends_its_prompt_on_a_second_turn():
    first = SimpleNamespace(id=uuid.uuid4(), name="Finance", description="Money questions")
    second = SimpleNamespace(id=uuid.uuid4(), name="Legal", description="Contracts")
    prompts: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts.append(prompt_of(messages))
        return ModelResponse(
            parts=[ToolCallPart(tool_name="clarify", args={"question": "Which one?"})]
        )

    routed = await Supervisor()._route(
        FunctionModel(fn),
        "second question",
        [first, second],
        message_history=HISTORY,
        audit_event_id=None,
        seq=[0],
    )

    assert isinstance(routed, _Clarify)
    assert "You are a routing assistant" in prompts[0]
    assert "Money questions" in prompts[0]


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_policy_guard_construction_sends_its_prompt():
    # Construction only: the guard is never given message history, so it was
    # never affected; it moved to instructions= for consistency.
    prompts: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts.append(prompt_of(messages))
        return ModelResponse(
            parts=[
                ToolCallPart(tool_name="policy_verdict", args={"allowed": True, "reason": "fine"})
            ]
        )

    policy = EffectivePolicy(
        enabled=True,
        whitelist="WHITELIST-6 finance topics",
        blacklist=None,
        refusal_message="no",
    )
    await run_policy_guard(
        "second question", policy, FunctionModel(fn), audit_event_id=None, seq=None
    )

    assert "WHITELIST-6" in prompts[0]


@pytest.mark.asyncio
async def test_admin_assistant_sends_its_prompt_on_a_second_turn(db):
    from backend.admin_agent.agent import AdminAgent

    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    prompts: list[str] = []

    async def _resolve_model(model_id, _db):
        return FunctionModel(_recorder(prompts, answer="admin answer"))

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="second question",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor=admin,
            message_history=HISTORY,
        )

    assert result.text == "admin answer"
    assert "Admin Control tools" in prompts[0]
