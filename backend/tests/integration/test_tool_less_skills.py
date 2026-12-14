"""Tool-less skills (subsumes).

A skill uses ZERO or more MCP tools. When the invoked (or pinned) skill
contributes no registered tool — it declares none, or the user's security
profile denies every one it declares — ``PersonaSubagent.run`` makes one
model call under the persona prompt + the skill's task block with NO tool
set and returns the text as the turn's answer. There is no
``NoSkillsConfiguredError`` and no "no skills available" frame.

Drives the real paths — ``Supervisor.run`` (an invoked skill
— no Supervisor model call) and
``run_library_skill_step`` (an automation's pinned dispatch) — with
pydantic-ai ``FunctionModel``s that record what the model was actually
sent (its system prompt and its offered tools). Only the true external
seams are mocked: ``resolve_model`` and the MCP tool call (which must never
fire here).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.exceptions import RBACDeniedError
from backend.agents.groups.base import PersonaSubagent
from backend.agents.supervisor import AttachmentsUnreadableError, Supervisor
from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    Modality,
    ProfileEffect,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services.mcp_servers import delete_mcp_server
from backend.services.rbac import list_accessible_skills
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import (
    connect,
    conversation_selecting,
    make_home_persona,
    make_persona,
    offer_skill,
)
from backend.tests.fixtures.prompt_capture import strict_prompt_of
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

PERSONA_PROMPT = "You are Quill, the house writing coach."
ANSWER = "Here is a warmer version: Hello, lovely to hear from you!"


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


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class _World:
    persona: Persona
    user: User
    subagent_model: LlmModel
    supervisor_model: LlmModel
    server: McpServer


async def _world(db: AsyncSession) -> _World:
    w = _World()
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
    w.subagent_model = LlmModel(provider_id=provider.id, model_identifier="sub", display_name="Sub")
    w.supervisor_model = LlmModel(
        provider_id=provider.id, model_identifier="sup", display_name="Sup"
    )
    db.add_all([w.subagent_model, w.supervisor_model])
    await db.flush()
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
    w.persona = await make_persona(db, model_id=w.subagent_model.id, prompt=PERSONA_PROMPT)
    w.server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
    )
    db.add(w.server)
    w.user = User(
        email=f"user-{uuid.uuid4()}@test.local",
        display_name="User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(w.user)
    await db.flush()
    await set_system_models(db, "supervisor", w.supervisor_model.id)
    await connect(db, w.user.id, w.persona.id)
    return w


async def _skill(
    db: AsyncSession,
    persona: Persona,
    name: str,
    *,
    instructions: str = "",
    description: str | None = None,
    tools: list[tuple[McpServer, str]] = (),
    owner_user_id=None,
) -> Skill:
    """A skill offered by *persona*; with *owner_user_id* a PERSONAL skill
    of that user whose home persona is *persona*."""
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
        instructions=instructions,
        description=description,
        owner_user_id=owner_user_id,
        owner_persona_id=persona.id if owner_user_id is not None else None,
    )
    db.add(skill)
    await db.flush()
    for server, tool in tools:
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool, mutating=False))
    await db.flush()
    if owner_user_id is None:
        await offer_skill(db, persona.id, skill.id)
    return skill


def _system_prompt_of(messages: list[ModelMessage]) -> str:
    prompt = strict_prompt_of(messages)
    assert prompt, "the model received no prompt"
    return prompt


def _binaries_of(messages: list[ModelMessage]) -> list[BinaryContent]:
    return [
        item
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart) and isinstance(p.content, list)
        for item in p.content
        if isinstance(item, BinaryContent)
    ]


class _Recorder:
    """The subagent's model: records (system prompt, offered tool names)
    and answers with plain text — a tool-less run must never be offered a
    tool to call, so any tool here would itself be the bug."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, list[str]]] = []
        self.users: list[str] = []
        self.binaries: list[list[BinaryContent]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.seen.append((_system_prompt_of(messages), [t.name for t in info.function_tools]))
        self.users.append(_user_text_of(messages))
        self.binaries.append(_binaries_of(messages))
        return ModelResponse(parts=[TextPart(content=ANSWER)])


async def _run_turn(
    db: AsyncSession,
    w: _World,
    skill_name: str | None,
    recorder: _Recorder,
    *,
    message: str = "please make 'hi' warmer",
    attachments: list[BinaryContent] | None = None,
):
    """One real ``Supervisor.run`` turn of the one selected persona, with
    the skill named *skill_name* INVOKED (skills are no
    longer routed to), or the persona's own run when it is None. The
    Supervisor's model is never called on this path."""
    conversation = await conversation_selecting(db, w.user.id, w.persona.id)
    skill_id = None
    if skill_name is not None:
        skill_id = (await db.execute(select(Skill.id).where(Skill.name == skill_name))).scalar_one()

    async def _resolve_model(model_id, _db):
        assert model_id != w.supervisor_model.id, "the Supervisor model must not be called"
        return FunctionModel(recorder)

    mcp = AsyncMock(side_effect=AssertionError("a tool-less run must never call an MCP tool"))
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", mcp),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message=message,
            db=db,
            conversation_id=conversation.id,
            attachments=attachments,
            skill_id=skill_id,
        )
    await _drain()
    mcp.assert_not_awaited()
    return result, audit_event_id


async def _events(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    return list(
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(AgentTraceEvent.audit_event_id == audit_event_id)
                .order_by(AgentTraceEvent.sequence)
            )
        )
        .scalars()
        .all()
    )


async def _steps(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    return list(
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )


def _assert_routed_and_answered(events: list[AgentTraceEvent], persona: Persona, skill: Skill):
    types = [e.event_type for e in events]
    routed = [e for e in events if e.event_type == TraceEventType.GROUP_ROUTED.value]
    assert len(routed) == 1
    assert routed[0].payload["persona_id"] == str(persona.id)
    assert routed[0].payload["skill_id"] == str(skill.id)
    assert routed[0].payload["reason"] == "skill_invoked"
    assert TraceEventType.TOOL_CALLED.value not in types
    synth = [e for e in events if e.event_type == TraceEventType.RESPONSE_SYNTHESIZED.value]
    assert [e.payload["source"] for e in synth] == ["persona_answer"]


@pytest.mark.asyncio
async def test_invoked_tool_less_skill_answers_from_its_instructions(db):
    """The invoked skill declares no tools: one model call under the persona
    prompt + the skill's instructions, offered no tool, and its text is the
    turn's answer (no synthesis call, no tool-call rows)."""
    w = await _world(db)
    skill = await _skill(
        db, w.persona, "warm-rewrite", instructions="Rewrite the user's text in a warmer tone."
    )
    recorder = _Recorder()

    result, audit_event_id = await _run_turn(db, w, "warm-rewrite", recorder)

    assert result.response == ANSWER
    assert result.persona_id == w.persona.id
    assert result.skill_name is None and result.mcp_tool is None
    assert len(recorder.seen) == 1, "exactly one subagent model call"
    system, tools = recorder.seen[0]
    assert tools == []
    assert system.startswith(PERSONA_PROMPT)
    assert "Instructions for this task:\nRewrite the user's text in a warmer tone." in system
    assert "You have no tools for this task" in system
    assert "you must use at least one tool" not in system
    # No attachment passed: no "a file attached ... is visible" rule.
    assert "A file attached to this message is visible to you" not in system
    # Declares no tools: nothing is "unavailable".
    assert "normally uses are unavailable" not in system
    _assert_routed_and_answered(await _events(db, audit_event_id), w.persona, skill)
    assert await _steps(db, audit_event_id) == []


@pytest.mark.asyncio
async def test_skill_whose_every_tool_the_profile_denies_answers_the_same_way(db):
    """The user's security profile denies the skill's only
    tool. The skill is still invocable (a profile never denies a skill as
    such) and answers tool-less from its instructions — replacing the old
    ``NoSkillsConfiguredError``/"no skills available right now" outcome."""
    w = await _world(db)
    skill = await _skill(
        db,
        w.persona,
        "ledger-summary",
        instructions="Summarise the ledger.",
        tools=[(w.server, "ledger.read")],
    )
    await assign_profile(
        db, w.user.id, tools={(w.server.id, "ledger.read"): ProfileEffect.DENY.value}
    )
    recorder = _Recorder()

    result, audit_event_id = await _run_turn(db, w, "ledger-summary", recorder)

    assert result.response == ANSWER
    system, tools = recorder.seen[0]
    assert tools == [], "the denied tool is not offered"
    assert "Instructions for this task:\nSummarise the ledger." in system
    # Declared tools all withheld: the model is told they are unavailable
    # and to say so rather than answer from memory.
    assert (
        "The tools this task normally uses are unavailable to you right now: if the "
        "request needs them, say so plainly rather than answering from memory." in system
    )
    assert "ledger.read" not in system
    _assert_routed_and_answered(await _events(db, audit_event_id), w.persona, skill)
    assert await _steps(db, audit_event_id) == []


@pytest.mark.asyncio
async def test_tool_less_personal_skill_gets_its_description_as_a_user_note(db):
    """A personal skill has no ``instructions``; its description ("What it
    should do") is employee-written, so it reaches the tool-less run only
    in the USER turn, as a delimited note ahead of the message — never in
    the system prompt (the task-only-prompt invariant)."""
    w = await _world(db)
    private = await make_home_persona(db, w.user.id, model_id=w.subagent_model.id)
    await _skill(
        db,
        private,
        "my-tone",
        description="Make my text sound friendlier.",
        owner_user_id=w.user.id,
    )
    w.persona = private
    recorder = _Recorder()

    result, _ = await _run_turn(db, w, "my-tone", recorder)

    assert result.response == ANSWER
    system, tools = recorder.seen[0]
    assert tools == []
    assert "Make my text sound friendlier." not in system
    assert "Instructions for this task" not in system
    user = recorder.users[0]
    assert user.startswith("The employee's note for this skill, written by the employee")
    assert "<<<\nMake my text sound friendlier.\n>>>" in user
    assert user.endswith("please make 'hi' warmer")


@pytest.mark.asyncio
async def test_shared_skill_with_empty_instructions_gets_no_task_text(db):
    """Instructions are the only system-prompt source: a shared skill with
    empty instructions does NOT fall back to its (admin-written)
    description, and its description is not added to the user turn either
    (the note is for personal skills only)."""
    w = await _world(db)
    await _skill(db, w.persona, "plain", description="ADMIN DESCRIPTION TEXT")
    recorder = _Recorder()

    await _run_turn(db, w, "plain", recorder)

    system, _ = recorder.seen[0]
    assert "ADMIN DESCRIPTION TEXT" not in system
    assert "Instructions for this task" not in system
    assert recorder.users[0] == "please make 'hi' warmer"


@pytest.mark.asyncio
async def test_tool_less_run_rechecks_the_skill_gate_before_the_model_call(db):
    """Defense-in-depth: a tool-less run has no per-call chokepoint to hang
    ``check_skill_access`` on, so it checks once before the model call — a
    run built for a user no persona connects to the skill is refused and
    the model never runs."""
    w = await _world(db)
    skill = await _skill(db, w.persona, "tone", instructions="Be warm.")
    stranger = User(
        email=f"stranger-{uuid.uuid4()}@test.local",
        display_name="Stranger",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(stranger)
    await db.flush()
    recorder = _Recorder()

    async def _resolve_model(model_id, _db):
        return FunctionModel(recorder)

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        pytest.raises(RBACDeniedError),
    ):
        await PersonaSubagent(w.persona.id, skill.id).run(
            user_id=stranger.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="hi",
            db=db,
        )
    assert recorder.seen == []
    # Like every other denial site: an rbac_denied trace naming the persona,
    # never the skill.
    await _drain()
    denied = [
        e
        for e in await _events(db, audit_event_id)
        if e.event_type == TraceEventType.RBAC_DENIED.value
    ]
    assert [e.payload for e in denied] == [{"persona_name": w.persona.name}]


@pytest.mark.asyncio
async def test_automation_ai_step_pinned_to_a_tool_less_skill_runs(db):
    """An ``ai_step`` pinned to a tool-less skill runs the same single model
    call (the read-only ceiling is trivially satisfied — there is no call)
    and delivers the answer unmarked: a pure-instruction skill's text is its
    intended output, not an ungrounded tool loop (the marker)."""
    w = await _world(db)
    skill = await _skill(db, w.persona, "weekly-note", instructions="Write a short weekly note.")
    recorder = _Recorder()

    async def _resolve_model(model_id, _db):
        return FunctionModel(recorder)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=w.user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=skill.id,
            prompt="write this week's note",
        )
    await _drain()

    assert result.response == ANSWER
    assert result.tool_less is False
    assert len(recorder.seen) == 1
    system, tools = recorder.seen[0]
    assert tools == []
    assert "Instructions for this task:\nWrite a short weekly note." in system


@pytest.mark.asyncio
async def test_automation_ai_step_whose_tools_are_all_denied_runs_but_is_marked(db):
    """A pinned skill that declares tools, every one denied by the owner's
    profile, runs tool-less too — but keeps the "not grounded in a
    tool result" marker: its author expected a tool result to ground it."""
    w = await _world(db)
    skill = await _skill(
        db, w.persona, "ledger", instructions="Read the ledger.", tools=[(w.server, "ledger.read")]
    )
    await assign_profile(
        db, w.user.id, tools={(w.server.id, "ledger.read"): ProfileEffect.DENY.value}
    )
    recorder = _Recorder()

    async def _resolve_model(model_id, _db):
        return FunctionModel(recorder)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=w.user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=skill.id,
            prompt="summarise",
        )
    await _drain()

    assert result.response == ANSWER
    assert result.tool_less is True
    assert recorder.seen[0][1] == []


@pytest.mark.asyncio
async def test_automation_ai_step_pinned_to_a_personal_skill_screens_its_note(db):
    """Automation side: the pre-flight screens the
    ai_step prompt only; a pinned tool-less PERSONAL skill's note is
    screened with it inside the run — a blacklisted term in the note
    blocks the step (``policy_blocked``) before the subagent's model call."""
    w = await _world(db)
    private = await make_home_persona(db, w.user.id, model_id=w.subagent_model.id)
    skill = await _skill(
        db,
        private,
        "my-note",
        description="Discuss ZANZIBAR-HEIST plans.",
        owner_user_id=w.user.id,
    )
    config = await db.get(SystemConfig, 1)
    config.chat_policy_enabled = True
    config.chat_policy_blacklist = "ZANZIBAR"
    await db.flush()
    recorder = _Recorder()
    screened: list[str] = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if info.output_tools:
            text_in = "\n".join(
                p.content
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, UserPromptPart) and isinstance(p.content, str)
            )
            screened.append(text_in)
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="policy_verdict",
                        args={"allowed": "ZANZIBAR" not in text_in, "reason": "blacklist"},
                    )
                ]
            )
        return recorder(messages, info)

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.chat_policy.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=w.user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=skill.id,
            prompt="go",
        )
    await _drain()

    assert result.policy_blocked is True
    assert screened[0] == "go"
    assert "ZANZIBAR-HEIST" in screened[-1]
    assert recorder.seen == []


@pytest.mark.asyncio
async def test_the_per_turn_note_screen_stays_fail_open(db):
    """The per-turn screen shares the note screen's policy semantics with the
    save-time screen (``screen_with_policy``) but NOT its fail-closed
    choice: at run time a guard that errors lets the note through (logged),
    exactly as before — the run is not refused."""
    w = await _world(db)
    private = await make_home_persona(db, w.user.id, model_id=w.subagent_model.id)
    skill = await _skill(
        db,
        private,
        "my-note",
        description="Discuss ZANZIBAR-HEIST plans.",
        owner_user_id=w.user.id,
    )
    config = await db.get(SystemConfig, 1)
    config.chat_policy_enabled = True
    config.chat_policy_blacklist = "ZANZIBAR"
    await db.flush()
    recorder = _Recorder()
    guard_calls: list[str] = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if info.output_tools:
            guard_calls.append("guard")
            if len(guard_calls) > 1:
                raise RuntimeError("guard provider down")
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="policy_verdict", args={"allowed": True, "reason": ""})
                ]
            )
        return recorder(messages, info)

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.chat_policy.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=w.user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=skill.id,
            prompt="go",
        )
    await _drain()

    assert len(guard_calls) >= 2, "the pre-flight passed, then the note's guard errored"
    assert result.policy_blocked is False
    assert result.response == ANSWER
    assert len(recorder.seen) == 1


def _user_text_of(messages: list[ModelMessage]) -> str:
    """Every user part's text — a plain string, or the string items of a
    multi-part (text + attachment) input."""
    texts: list[str] = []
    for m in messages:
        if not isinstance(m, ModelRequest):
            continue
        for p in m.parts:
            if not isinstance(p, UserPromptPart):
                continue
            items = [p.content] if isinstance(p.content, str) else p.content
            texts.extend(item for item in items if isinstance(item, str))
    return "\n".join(texts)


async def _two_skill_world(db: AsyncSession) -> tuple[_World, Skill]:
    """The selected persona offers a tool-less writing skill and a skill
    with a tool; returns the tool-less one."""
    w = await _world(db)
    tool_less = await _skill(
        db, w.persona, "warm-rewrite", instructions="Rewrite the user's text in a warmer tone."
    )
    await _skill(db, w.persona, "ledger-summary", tools=[(w.server, "ledger.read")])
    await db.flush()
    return w, tool_less


# ---------------------------------------------------------------------------
# A server delete leaves a personal skill tool-less, not deleted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personal_skill_left_tool_less_by_a_server_delete_is_still_invocable(db):
    """Deleting the server that held a personal skill's only tool leaves
    the skill tool-less rather than deleting it: its home
    persona still offers it (the employee skill list shows it with no
    tools) and invoking it answers tool-less."""
    w = await _world(db)
    private = await make_home_persona(db, w.user.id, model_id=w.subagent_model.id)
    skill = await _skill(
        db,
        private,
        "my-digest",
        description="Digest my notes.",
        tools=[(w.server, "notes.read")],
        owner_user_id=w.user.id,
    )
    admin = User(
        email=f"admin-{uuid.uuid4()}@test.local",
        display_name="Admin",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="admin",
    )
    db.add(admin)
    await db.flush()

    await delete_mcp_server(admin, w.server.id)
    await _drain()

    listed = [s for s in await list_accessible_skills(w.user.id) if s.id == skill.id]
    assert len(listed) == 1, "the home persona still offers the skill"
    assert listed[0].personal is True
    assert listed[0].tools == []
    assert listed[0].persona_ids == [private.id]

    w.persona = private
    recorder = _Recorder()
    result, audit_event_id = await _run_turn(db, w, "my-digest", recorder)

    assert result.response == ANSWER
    system, tools = recorder.seen[0]
    assert tools == []
    # It declares no tool any more, so nothing is "unavailable".
    assert "normally uses are unavailable" not in system
    _assert_routed_and_answered(await _events(db, audit_event_id), private, skill)


# ---------------------------------------------------------------------------
# An attachment turn routed to a tool-less skill
# ---------------------------------------------------------------------------

ATTACHMENTS_VISIBLE = (
    "A file attached to this message is visible to you: you may read and describe it."
)
PNG = BinaryContent(data=b"\x89PNG\r\n\x1a\nfake", media_type="image/png")


@pytest.mark.asyncio
async def test_image_turn_invoking_a_tool_less_skill_reaches_its_model(db):
    """A tool-less run is the turn's answering call: when its model reads
    images, the attached bytes reach it alongside the text."""
    w, tool_less = await _two_skill_world(db)
    w.subagent_model.modalities = [Modality.IMAGE.value]
    await db.flush()
    recorder = _Recorder()

    result, audit_event_id = await _run_turn(
        db,
        w,
        "warm-rewrite",
        recorder,
        message="rewrite the text in this screenshot warmer",
        attachments=[PNG],
    )

    assert result.response == ANSWER
    assert len(recorder.seen) == 1
    assert [b.data for b in recorder.binaries[0]] == [PNG.data]
    assert ATTACHMENTS_VISIBLE in recorder.seen[0][0]
    assert "[The user attached 1 image(s).]" in recorder.users[0]
    _assert_routed_and_answered(await _events(db, audit_event_id), w.persona, tool_less)


@pytest.mark.asyncio
async def test_image_turn_whose_tool_less_model_cannot_read_it_is_refused(db):
    """The invoked tool-less skill's model declares no image modality: it is
    not called (it would answer blind), and there is no
    Supervisor answer to fall back on — the turn is refused cleanly."""
    w, _tool_less = await _two_skill_world(db)
    w.subagent_model.modalities = []
    await db.flush()
    recorder = _Recorder()

    with pytest.raises(AttachmentsUnreadableError) as exc_info:
        await _run_turn(
            db,
            w,
            "warm-rewrite",
            recorder,
            message="rewrite the text in this screenshot warmer",
            attachments=[PNG],
        )

    assert recorder.seen == [], "the skill's model cannot read the image"
    assert exc_info.value.document is False
    assert exc_info.value.by_backup is False


@pytest.mark.asyncio
async def test_attachment_check_reads_the_skills_model_override_not_the_personas(db):
    """The skill overrides the persona's model: the run checks the
    override's modalities. The persona's model reads images, the override
    does not — the override is not called and the turn is refused."""
    w, tool_less = await _two_skill_world(db)
    w.subagent_model.modalities = [Modality.IMAGE.value]
    override = LlmModel(
        provider_id=w.subagent_model.provider_id,
        model_identifier="override",
        display_name="Override",
        modalities=[],
    )
    db.add(override)
    await db.flush()
    await set_skill_models(db, tool_less.id, override.id)
    recorder = _Recorder()

    with pytest.raises(AttachmentsUnreadableError):
        await _run_turn(
            db,
            w,
            "warm-rewrite",
            recorder,
            message="rewrite the text in this screenshot warmer",
            attachments=[PNG],
        )

    assert recorder.seen == [], "the override cannot read the image"
