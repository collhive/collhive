"""Every automation AI step
runs as "persona P invokes skill S" — one run shape, no opt-in.

- An admin blueprint: P is the persona through which the owner reaches it
  (``persona_automations``), not "the first persona offering the skill";
  it gets P's attached tools; P's own model writes the output (the
  Supervisor model is never called); the read-only ceiling blocks an
  ATTACHED mutating tool; a P that does not offer a step's skill refuses the
  run at start (``status='error'``, the owner's message naming P only).
- An employee's own automation: P is the owner's first connected,
  usable persona offering the step's skill — now WITH P's tools, under the
  same ceiling and profile, P's model writing the output — never more than
  the owner could reach by invoking the skill under P in chat.
- The pair check at attach / graph save / publish (422); the retired
  ``persona_tools`` field refused by name.
- The write preview: per offering persona on the admin side (each tool
  named with its persona), for the persona each step runs as on the
  employee side.
- The admin-control tools.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.agents.automation_ctx import ceiling_context
from backend.agents.exceptions import PersonaDoesNotOfferSkillError
from backend.agents.groups.base import AutonomyCeilingError
from backend.automations.ai_step_dispatch import run_free_prompt_step, run_library_skill_step
from backend.automations.graph_runner import run_graph
from backend.automations.runner import _execute_ai_step
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    MaxAutonomy,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationStep,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaServer
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    offer_automation,
    offer_skill,
    persona_model_id,
    set_persona_models,
)
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_automation_blueprints_admin_api import _make_app

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_DISPATCH = "backend.automations.ai_step_dispatch"
_BASE = "backend.agents.groups.base"
_RUNNER = "backend.automations.runner"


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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

_T0 = datetime(2020, 1, 1, tzinfo=UTC)


async def _model(db: AsyncSession, label: str) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{label}-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier=label, display_name=label)
    db.add(model)
    await db.flush()
    return model


async def _set_supervisor(db: AsyncSession, model_id: uuid.UUID) -> None:
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
    else:
        config.chat_policy_enabled = False
    await db.flush()
    await set_system_models(db, "supervisor", model_id)


async def _server(db: AsyncSession, tools: dict[str, bool | None]) -> McpServer:
    """A native server whose manifest publishes *tools* — ``{name:
    read_only}``: True annotates ``readOnlyHint: true`` (infer_mutating ->
    False), False ``readOnlyHint: false`` (-> True, mutating), None no
    annotation at all (-> None, unclassified)."""
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest={
            "tools": [
                {
                    "name": name,
                    "description": f"{name} tool",
                    "inputSchema": {"type": "object"},
                    **({} if read_only is None else {"annotations": {"readOnlyHint": read_only}}),
                }
                for name, read_only in tools.items()
            ]
        },
    )
    db.add(server)
    await db.flush()
    return server


async def _skill(db: AsyncSession, server_id: uuid.UUID, tool: str, *, mutating: bool | None):
    skill = Skill(name=f"skill-{uuid.uuid4().hex[:8]}", display_name="Invoice Check", enabled=True)
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool=tool, mutating=mutating))
    await db.flush()
    return skill


async def _persona(db: AsyncSession, model_id: uuid.UUID, name: str, minutes: int) -> Persona:
    persona = Persona(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        created_at=_T0 + timedelta(minutes=minutes),
    )
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model_id)
    return persona


async def _user(db: AsyncSession, role: str = "user") -> User:
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="Owner",
        sso_subject=f"sub-{uuid.uuid4()}",
        role=role,
    )
    db.add(user)
    await db.flush()
    return user


async def _ai_block(
    db: AsyncSession, *, skill_id: uuid.UUID | None, gate_skill: bool = True
) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype=AutomationBlockSubtype.AI_STEP,
        display_name=f"Check invoices {uuid.uuid4().hex[:4]}",
        config={"prompt_template": "Check the invoices."},
        parameter_schema={},
        caps={},
        max_autonomy=MaxAutonomy.READ_ONLY,
        source=AiStepSource.LIBRARY_SKILL if skill_id else AiStepSource.FREE_PROMPT,
        source_skill_id=skill_id,
        required_skill_id=skill_id if gate_skill else None,
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


async def _blueprint_graph(
    db: AsyncSession,
    *,
    skill_id: uuid.UUID | None,
    gate_skill: bool = True,
    owner_id: uuid.UUID | None = None,
) -> tuple[Automation, AutomationStep, AutomationStep]:
    """An admin blueprint (or, with *owner_id*, that user's own automation):
    trigger -> ai_step (library_skill *skill_id*, or free_prompt) ->
    delivery/chat. Returns (automation, trigger, ai step)."""
    blueprint = Automation(
        user_id=owner_id,
        display_name=f"Invoices {uuid.uuid4().hex[:4]}",
        published=owner_id is None,
    )
    db.add(blueprint)
    await db.flush()
    trigger_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype=AutomationBlockSubtype.SCHEDULED,
        display_name=f"trigger-{uuid.uuid4().hex[:4]}",
        config={},
        parameter_schema={},
        caps={},
        enabled=True,
    )
    delivery_block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
        display_name=f"delivery-{uuid.uuid4().hex[:4]}",
        config={},
        parameter_schema={},
        caps={},
        enabled=True,
    )
    db.add_all([trigger_block, delivery_block])
    await db.flush()
    ai_block = await _ai_block(db, skill_id=skill_id, gate_skill=gate_skill)
    trigger = AutomationStep(
        automation_id=blueprint.id, block_id=trigger_block.id, role=StepRole.TRIGGER, position=0
    )
    ai_step = AutomationStep(
        automation_id=blueprint.id, block_id=ai_block.id, role=StepRole.ACTION, position=1
    )
    delivery = AutomationStep(
        automation_id=blueprint.id, block_id=delivery_block.id, role=StepRole.DELIVERY, position=2
    )
    db.add_all([trigger, ai_step, delivery])
    await db.flush()
    db.add_all(
        [
            AutomationEdge(
                automation_id=blueprint.id, from_step_id=trigger.id, to_step_id=ai_step.id
            ),
            AutomationEdge(
                automation_id=blueprint.id, from_step_id=ai_step.id, to_step_id=delivery.id
            ),
        ]
    )
    await db.flush()
    return blueprint, trigger, ai_step


async def _instance(db: AsyncSession, blueprint: Automation, user: User) -> AutomationInstance:
    instance = AutomationInstance(
        blueprint_id=blueprint.id, user_id=user.id, status=AutomationStatus.ACTIVE, enabled=True
    )
    db.add(instance)
    await db.flush()
    steps = (
        (
            await db.execute(
                select(AutomationStep).where(AutomationStep.automation_id == blueprint.id)
            )
        )
        .scalars()
        .all()
    )
    for step in steps:
        db.add(AutomationInstanceStep(instance_id=instance.id, step_id=step.id, params=step.params))
    await db.flush()
    return instance


class _Models:
    """``resolve_model`` by model id: every model records the tool names it
    was offered and the order it was called in. A persona's model calls
    *first_call* once, then answers ``"<label> ANSWER"``; the Supervisor
    model answers ``SUPERVISOR SYNTH`` (streamed too — synthesis streams)."""

    def __init__(self) -> None:
        self.by_id: dict[uuid.UUID, FunctionModel] = {}
        self.calls: list[str] = []
        self.offered: dict[str, list[list[str]]] = {}

    def persona(self, model_id: uuid.UUID, label: str, first_call: str | None) -> None:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls.append(label)
            self.offered.setdefault(label, []).append(sorted(t.name for t in info.function_tools))
            returned = any(
                isinstance(part, ToolReturnPart)
                for m in messages
                if isinstance(m, ModelRequest)
                for part in m.parts
            )
            if first_call is not None and not returned:
                return ModelResponse(parts=[ToolCallPart(tool_name=first_call, args={})])
            return ModelResponse(parts=[TextPart(content=f"{label} ANSWER")])

        self.by_id[model_id] = FunctionModel(fn)

    def supervisor(self, model_id: uuid.UUID) -> None:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls.append("supervisor")
            return ModelResponse(parts=[TextPart(content="SUPERVISOR SYNTH")])

        async def stream(messages: list[ModelMessage], info: AgentInfo):
            self.calls.append("supervisor")
            yield "SUPERVISOR SYNTH"

        self.by_id[model_id] = FunctionModel(fn, stream_function=stream)

    async def resolve(self, model_id, _db):
        return self.by_id[model_id]


def _patched(models: _Models, mcp_calls: list[str], *, tool_error: str | None = None):
    """The patches of a run. With *tool_error* every tool call raises an
    ``McpCallError`` of that text, and a failed call ends the run (the
    ``terminate`` policy) - the failed-step row."""

    async def _call_tool(*args, **kwargs):
        mcp_calls.append(str(kwargs.get("tool_name") or (args[2] if len(args) > 2 else args)))
        if tool_error is not None:
            from backend.mcp_client.client import McpCallError

            raise McpCallError(tool_error, status_code=502)
        return "tool result"

    patches = (
        patch(f"{_BASE}.resolve_model", side_effect=models.resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=models.resolve),
        patch(f"{_BASE}.mcp_client.call_tool", side_effect=_call_tool),
    )
    if tool_error is None:
        return patches
    from types import SimpleNamespace

    return (
        *patches[:2],
        patches[2],
        patch(
            f"{_BASE}._group_subagent.get_system_config",
            AsyncMock(return_value=SimpleNamespace(tool_error_policy="terminate")),
        ),
    )


# ---------------------------------------------------------------------------
# The run — through run_graph (committed sessions)
# ---------------------------------------------------------------------------


async def _run_scenario(
    session_factory,
    *,
    run_persona_offers_skill: bool = True,
    own_automation: bool = False,
    tool_error: str | None = None,
):
    """Owner connected to A (older, offers the skill, does NOT offer the
    blueprint, attaches `t_write`) and B (newer, offers the blueprint,
    attaches `t_read`, and offers the skill unless told not to). An admin
    blueprint runs as B (the one offering it); the owner's OWN automation
    (*own_automation*) as A (the first offering the step's skill)."""
    async with session_factory() as s:
        sup, model_a, model_b = await _model(s, "sup"), await _model(s, "a"), await _model(s, "b")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_skill": True, "t_read": True, "t_write": False})
        skill = await _skill(s, server.id, "t_skill", mutating=False)
        owner = await _user(s)
        persona_a = await _persona(s, model_a.id, "A", 0)
        persona_b = await _persona(s, model_b.id, "B", 10)
        await offer_skill(s, persona_a.id, skill.id)
        if run_persona_offers_skill:
            await offer_skill(s, persona_b.id, skill.id)
        await attach_server(s, persona_a.id, server.id, ["t_write"])
        await attach_server(s, persona_b.id, server.id, ["t_read"])
        await connect(s, owner.id, persona_a.id)
        await connect(s, owner.id, persona_b.id)
        blueprint, trigger, _ai = await _blueprint_graph(
            s, skill_id=skill.id, owner_id=owner.id if own_automation else None
        )
        if not own_automation:
            await offer_automation(s, persona_b.id, blueprint.id)
        instance = await _instance(s, blueprint, owner)
        await s.commit()
        ids = {
            "sup": sup.id,
            "a": model_a.id,
            "b": model_b.id,
            "skill_name": skill.name,
            "persona_a": persona_a.name,
            "persona_b": persona_b.name,
            "blueprint": blueprint.id,
            "instance": instance.id,
            "trigger": trigger.id,
        }

    models = _Models()
    models.supervisor(ids["sup"])
    models.persona(ids["a"], "A", "t_write" if own_automation else ids["skill_name"])
    models.persona(ids["b"], "B", "t_read")
    mcp_calls: list[str] = []
    patches = _patched(models, mcp_calls, tool_error=tool_error)
    async with session_factory() as s:
        blueprint = await s.get(Automation, ids["blueprint"])
        instance = await s.get(AutomationInstance, ids["instance"])
        trigger = await s.get(AutomationStep, ids["trigger"])
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            await run_graph(s, blueprint, instance, trigger, trigger=AutomationTrigger.SCHEDULED)
        run = (
            await s.execute(
                select(AutomationRun).where(AutomationRun.instance_id == ids["instance"])
            )
        ).scalar_one()
        audit = (
            (
                await s.execute(
                    select(AuditEvent).where(AuditEvent.automation_id == ids["blueprint"])
                )
            )
            .scalars()
            .all()
        )
        await s.refresh(instance)
    return ids, models, mcp_calls, run, audit, instance


@pytest.mark.asyncio
async def test_own_automation_runs_as_the_first_offering_persona_with_its_tools(session_factory):
    """The owner's OWN automation runs the step
    as A — the first of their personas offering the skill (not B) — offered
    the skill's tool AND A's attached `t_write`, under the read-only
    ceiling: A calls `t_write` (mutating) and is refused before dispatch —
    an automation never reaches what the owner could not reach in chat, and
    reaches less. The Supervisor model is never called. Was the flag-off
    regression pin (the pinned skill's declared tool only, synthesis on the
    Supervisor model)."""
    ids, models, mcp_calls, run, audit, instance = await _run_scenario(
        session_factory, own_automation=True
    )
    assert "B" not in models.calls
    assert "supervisor" not in models.calls, models.calls
    assert models.offered["A"][0] == sorted([ids["skill_name"], "t_write"])
    assert mcp_calls == []
    assert instance.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_own_automation_persona_answer_is_the_output(session_factory):
    """The owner's own automation, A calling its attached tool: A's own
    final text is the step's output (the audit row's summary), no
    Supervisor synthesis — the run succeeds."""
    async with session_factory() as s:
        sup, model_a = await _model(s, "sup"), await _model(s, "a")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_skill": True, "t_read": True})
        skill = await _skill(s, server.id, "t_skill", mutating=False)
        owner = await _user(s)
        persona_a = await _persona(s, model_a.id, "A", 0)
        await offer_skill(s, persona_a.id, skill.id)
        await attach_server(s, persona_a.id, server.id, ["t_read"])
        await connect(s, owner.id, persona_a.id)
        automation, trigger, _ai = await _blueprint_graph(s, skill_id=skill.id, owner_id=owner.id)
        instance = await _instance(s, automation, owner)
        await s.commit()
        ids = (sup.id, model_a.id, automation.id, instance.id, trigger.id, persona_a.name)

    models = _Models()
    models.supervisor(ids[0])
    models.persona(ids[1], "A", "t_read")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    async with session_factory() as s:
        automation = await s.get(Automation, ids[2])
        instance = await s.get(AutomationInstance, ids[3])
        trigger = await s.get(AutomationStep, ids[4])
        with p1, p2, p3:
            await run_graph(s, automation, instance, trigger, trigger=AutomationTrigger.SCHEDULED)
        run = (
            await s.execute(select(AutomationRun).where(AutomationRun.instance_id == ids[3]))
        ).scalar_one()
        (row,) = (
            (await s.execute(select(AuditEvent).where(AuditEvent.automation_id == ids[2])))
            .scalars()
            .all()
        )
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert "supervisor" not in models.calls
    assert len(mcp_calls) == 1
    assert row.skill_group == ids[5]
    assert row.mcp_tool == "t_read"
    assert row.response_summary == "A ANSWER"


@pytest.mark.asyncio
@pytest.mark.parametrize("in_admin_group", [False, True])
async def test_run_audit_records_the_owners_effective_role(session_factory, in_admin_group):
    """The audit row's `user_role` is the owner's EFFECTIVE role, the same
    rule a chat turn records - `admin` through a members-are-admins group, `user` without."""
    import uuid

    from backend.db.models.groups import Group, GroupMember

    async with session_factory() as s:
        sup, model_a = await _model(s, "sup"), await _model(s, "a")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_skill": True, "t_read": True})
        skill = await _skill(s, server.id, "t_skill", mutating=False)
        owner = await _user(s)
        persona_a = await _persona(s, model_a.id, "A", 0)
        await offer_skill(s, persona_a.id, skill.id)
        await attach_server(s, persona_a.id, server.id, ["t_read"])
        await connect(s, owner.id, persona_a.id)
        if in_admin_group:
            group = Group(
                name=f"g-{uuid.uuid4().hex[:10]}",
                profile_precedence=uuid.uuid4().int % 10**9 + 10**6,
                members_are_admins=True,
            )
            s.add(group)
            await s.flush()
            s.add(GroupMember(group_id=group.id, user_id=owner.id))
        automation, trigger, _ai = await _blueprint_graph(s, skill_id=skill.id, owner_id=owner.id)
        instance = await _instance(s, automation, owner)
        await s.commit()
        ids = (sup.id, model_a.id, automation.id, instance.id, trigger.id)

    models = _Models()
    models.supervisor(ids[0])
    models.persona(ids[1], "A", "t_read")
    p1, p2, p3 = _patched(models, [])
    async with session_factory() as s:
        automation = await s.get(Automation, ids[2])
        instance = await s.get(AutomationInstance, ids[3])
        trigger = await s.get(AutomationStep, ids[4])
        with p1, p2, p3:
            await run_graph(s, automation, instance, trigger, trigger=AutomationTrigger.SCHEDULED)
        (row,) = (
            (await s.execute(select(AuditEvent).where(AuditEvent.automation_id == ids[2])))
            .scalars()
            .all()
        )
    assert row.user_role == ("admin" if in_admin_group else "user")


@pytest.mark.asyncio
async def test_blueprint_runs_as_the_persona_offering_it_with_its_tools(session_factory):
    """An admin blueprint: the run persona is B — the one through which the
    owner reaches the blueprint — not A (older, also offers the skill). B is
    offered the skill's tool AND its attached `t_read`, calls `t_read`, and
    its own model writes the output: the Supervisor model is never called."""
    ids, models, mcp_calls, run, audit, _instance = await _run_scenario(session_factory)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert "A" not in models.calls
    assert "supervisor" not in models.calls, models.calls
    assert models.offered["B"][0] == sorted([ids["skill_name"], "t_read"])
    (row,) = audit
    assert row.skill_group == ids["persona_b"]
    assert row.mcp_tool == "t_read"
    assert row.response_summary == "B ANSWER"


@pytest.mark.asyncio
async def test_mismatched_blueprint_refuses_at_run_start_naming_the_persona(session_factory):
    """B (the run persona) does not offer the step's skill — even though A
    does (a blueprint migration 0118 switched without a check): the run is
    refused before any model call (`persona_does_not_offer_skill`), closed
    rbac_denied, the instance goes to error naming the persona — never the
    skill (the employee-facing redaction rule)."""
    ids, models, mcp_calls, run, audit, instance = await _run_scenario(
        session_factory, run_persona_offers_skill=False
    )
    assert models.calls == []
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert instance.status == AutomationStatus.ERROR
    assert ids["persona_b"] in (instance.last_error or "")
    assert "one of the skills its steps use" in (instance.last_error or "")
    assert "Invoice Check" not in (instance.last_error or "")
    assert ids["skill_name"] not in (instance.last_error or "")


# ---------------------------------------------------------------------------
# The dispatch — transactional session
# ---------------------------------------------------------------------------


async def _dispatch_setup(db: AsyncSession, *, attached: list[str]):
    sup, model = await _model(db, "sup"), await _model(db, "p")
    await _set_supervisor(db, sup.id)
    server = await _server(db, {"t_skill": True, "t_read": True, "t_write": False})
    skill = await _skill(db, server.id, "t_skill", mutating=False)
    owner = await _user(db)
    persona = await _persona(db, model.id, "P", 0)
    await offer_skill(db, persona.id, skill.id)
    await attach_server(db, persona.id, server.id, attached)
    await connect(db, owner.id, persona.id)
    return sup, model, skill, owner, persona


@pytest.mark.asyncio
async def test_ceiling_blocks_a_mutating_tool_the_persona_attaches(db):
    """`read_only` ceiling: the persona attaches `t_write` (readOnlyHint
    false); the model calls it — refused before dispatch, whichever way the
    tool was reached."""
    sup, model, skill, owner, persona = await _dispatch_setup(db, attached=["t_write"])
    models = _Models()
    models.supervisor(sup.id)
    models.persona(model.id, "P", "t_write")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    with p1, p2, p3, pytest.raises(AutonomyCeilingError):
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            await run_library_skill_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=persona.id,
                skill_id=skill.id,
                prompt="check",
            )
    assert mcp_calls == []
    assert models.offered["P"][0] == sorted([skill.name, "t_write"])


@pytest.mark.asyncio
async def test_skill_step_never_calls_supervisor_synthesis(db):
    """The persona's own final text is the output; `synthesise_tool_calls`
    is never called and the Supervisor model never resolved for it."""
    sup, model, skill, owner, persona = await _dispatch_setup(db, attached=["t_read"])
    models = _Models()
    models.supervisor(sup.id)
    models.persona(model.id, "P", "t_read")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    synth = AsyncMock(return_value="SHOULD NOT BE USED")
    with p1, p2, p3, patch(f"{_DISPATCH}.synthesise_tool_calls", synth):
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            result = await run_library_skill_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=persona.id,
                skill_id=skill.id,
                prompt="check",
            )
    assert result.response == "P ANSWER"
    assert result.persona_id == persona.id
    synth.assert_not_called()
    assert "supervisor" not in models.calls


@pytest.mark.asyncio
async def test_skill_step_refuses_a_run_persona_that_does_not_offer_the_skill(db):
    sup, model, skill, owner, persona = await _dispatch_setup(db, attached=["t_read"])
    other = await _skill(db, (await _server(db, {"x": True})).id, "x", mutating=False)
    models = _Models()
    models.persona(model.id, "P", None)
    p1, p2, p3 = _patched(models, [])
    with p1, p2, p3, pytest.raises(PersonaDoesNotOfferSkillError) as exc:
        await run_library_skill_step(
            db,
            owner_id=owner.id,
            audit_event_id=uuid.uuid4(),
            persona_id=persona.id,
            skill_id=other.id,
            prompt="check",
        )
    assert exc.value.reason == "persona_does_not_offer_skill"
    assert models.calls == []


@pytest.mark.asyncio
async def test_free_prompt_step_runs_as_the_persona_with_its_tools(db):
    """A `free_prompt` step of an admin blueprint is a persona turn: the
    run persona's attached tools, its model, its own text — no Supervisor."""
    sup, model, _skill_row, owner, persona = await _dispatch_setup(db, attached=["t_read"])
    models = _Models()
    models.supervisor(sup.id)
    models.persona(model.id, "P", "t_read")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    with p1, p2, p3:
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            result = await run_free_prompt_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=persona.id,
                prompt="summarise",
            )
    assert models.offered["P"][0] == ["t_read"]
    assert result.response == "P ANSWER"
    assert "supervisor" not in models.calls
    assert len(mcp_calls) == 1


class _FakeAutomation:
    def __init__(self) -> None:
        self.id = uuid.uuid4()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [AiStepSource.LIBRARY_SKILL, AiStepSource.FREE_PROMPT])
@pytest.mark.parametrize("run_persona", [None, "given"])
async def test_execute_ai_step_hands_the_run_persona_to_the_one_helper_per_source(
    db, source, run_persona
):
    """One run shape: `_execute_ai_step` calls the Source's
    helper with `persona_id` — `run_graph`'s pick for an admin blueprint,
    None for the owner's own automation (the helper picks)."""
    from backend.agents.supervisor import SupervisorResult

    persona_id = uuid.uuid4() if run_persona else None
    skill_helper = AsyncMock(return_value=SupervisorResult(response="skill"))
    free_helper = AsyncMock(return_value=SupervisorResult(response="free"))
    with (
        patch(f"{_RUNNER}.run_library_skill_step", skill_helper),
        patch(f"{_RUNNER}.run_free_prompt_step", free_helper),
        patch(f"{_RUNNER}.persist_user_message", AsyncMock()),
        patch(f"{_RUNNER}._deliver_message", AsyncMock()),
        patch(f"{_RUNNER}.write_audit_event"),
    ):
        result = await _execute_ai_step(
            db,
            automation=_FakeAutomation(),
            automation_instance_id=uuid.uuid4(),
            owner_id=uuid.uuid4(),
            user_role_name="user",
            conversation=AsyncMock(),
            ceiling=MaxAutonomy.READ_ONLY,
            prompt="p",
            automation_run_id=uuid.uuid4(),
            trigger="scheduled",
            source=source,
            source_skill_id=uuid.uuid4() if source == AiStepSource.LIBRARY_SKILL else None,
            run_persona_id=persona_id,
        )
    called, idle = (
        (skill_helper, free_helper)
        if source == AiStepSource.LIBRARY_SKILL
        else (free_helper, skill_helper)
    )
    assert result == ("skill" if source == AiStepSource.LIBRARY_SKILL else "free")
    assert called.await_args.kwargs["persona_id"] == persona_id
    idle.assert_not_called()


@pytest.mark.asyncio
async def test_own_automation_step_offers_the_persona_tools_under_the_ceiling(db):
    """The employee path in isolation
    (`persona_id=None`): the owner's persona attaches a mutating `t_write`;
    the step is offered it (with the skill's tool) and the model calls it —
    refused by the `read_only` ceiling before dispatch."""
    sup, model, skill, owner, persona = await _dispatch_setup(db, attached=["t_write"])
    models = _Models()
    models.supervisor(sup.id)
    models.persona(model.id, "P", "t_write")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    with p1, p2, p3, pytest.raises(AutonomyCeilingError):
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            await run_library_skill_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=None,
                skill_id=skill.id,
                prompt="check",
            )
    assert models.offered["P"][0] == sorted([skill.name, "t_write"])
    assert mcp_calls == []


@pytest.mark.asyncio
async def test_own_automation_step_honours_the_owners_profile_denial(db):
    """The owner's security profile denies the persona's attached `t_read`:
    the employee-path step is never offered it — only the skill's tool —
    exactly as in chat."""
    sup, model, skill, owner, persona = await _dispatch_setup(db, attached=["t_read"])
    server_id = (
        await db.execute(select(SkillTool.mcp_server_id).where(SkillTool.skill_id == skill.id))
    ).scalar_one()
    await assign_profile(db, owner.id, tools={(server_id, "t_read"): "deny"})
    models = _Models()
    models.supervisor(sup.id)
    models.persona(model.id, "P", None)
    p1, p2, p3 = _patched(models, [])
    with p1, p2, p3:
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            result = await run_library_skill_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=None,
                skill_id=skill.id,
                prompt="check",
            )
    assert models.offered["P"][0] == [skill.name]
    assert result.response == "P ANSWER"


@pytest.mark.asyncio
async def test_own_automation_free_prompt_runs_as_the_first_persona_with_its_tools(db):
    """A `free_prompt` step of the owner's own automation (`persona_id`
    None): their first connected, usable persona, its attached tools, its
    model, its own text."""
    sup, model, _skill_row, owner, persona = await _dispatch_setup(db, attached=["t_read"])
    models = _Models()
    models.supervisor(sup.id)
    models.persona(model.id, "P", "t_read")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    with p1, p2, p3:
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            result = await run_free_prompt_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=None,
                prompt="summarise",
            )
    assert models.offered["P"][0] == ["t_read"]
    assert result.response == "P ANSWER"
    assert result.persona_id == persona.id
    assert "supervisor" not in models.calls


# ---------------------------------------------------------------------------
# The pair check — attach / graph save / publish (admin API)
# ---------------------------------------------------------------------------


async def _admin_setup(db: AsyncSession):
    admin = await _user(db, role="admin")
    model = await _model(db, "m")
    server = await _server(db, {"t_skill": True, "t_write": False})
    skill = await _skill(db, server.id, "t_skill", mutating=False)
    offering = await _persona(db, model.id, "Offers", 0)
    lacking = await _persona(db, model.id, "Lacks", 5)
    await offer_skill(db, offering.id, skill.id)
    blueprint, _trigger, ai_step = await _blueprint_graph(db, skill_id=skill.id)
    blueprint.published = False
    await db.flush()
    return admin, server, skill, offering, lacking, blueprint, ai_step


@pytest.mark.asyncio
async def test_attach_to_a_persona_lacking_a_steps_skill_is_422(db):
    admin, _server_row, skill, offering, lacking, blueprint, _ai = await _admin_setup(db)
    await db.commit()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bad = await client.post(f"/api/admin/personas/{lacking.id}/automations/{blueprint.id}")
        good = await client.post(f"/api/admin/personas/{offering.id}/automations/{blueprint.id}")
    assert bad.status_code == 422, bad.text
    assert "Invoice Check" in bad.json()["detail"]
    assert "Step 2" in bad.json()["detail"]
    assert lacking.name in bad.json()["detail"]
    assert good.status_code == 200, good.text


def _graph_body(blueprint: Automation, steps: list[AutomationStep]) -> dict:
    return {
        "version": blueprint.updated_at.isoformat(),
        "steps": [
            {
                "id": str(s.id),
                "block_id": str(s.block_id),
                "role": s.role,
                "position": s.position,
                "params": {"interval_seconds": 3600} if s.role == StepRole.TRIGGER else {},
            }
            for s in steps
        ],
        "edges": [
            {"from_step_id": str(steps[0].id), "to_step_id": str(steps[1].id)},
            {"from_step_id": str(steps[1].id), "to_step_id": str(steps[2].id)},
        ],
        "paths": [],
    }


@pytest.mark.asyncio
async def test_graph_save_validate_and_publish_are_422_for_a_lacking_attached_persona(db):
    admin, _s, _skill_row, _offering, lacking, blueprint, ai_step = await _admin_setup(db)
    await offer_automation(db, lacking.id, blueprint.id)
    await db.commit()
    steps = list(
        (
            await db.execute(
                select(AutomationStep)
                .where(AutomationStep.automation_id == blueprint.id)
                .order_by(AutomationStep.position)
            )
        )
        .scalars()
        .all()
    )
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Attached behind the API's back (e.g. a skill detached from the
        # persona later): save, validate and publish all re-check.
        save = await client.put(
            f"/api/admin/automation-blueprints/{blueprint.id}/graph",
            json=_graph_body(blueprint, steps),
        )
        validate = await client.post(
            f"/api/admin/automation-blueprints/{blueprint.id}/graph/validate",
            json=_graph_body(blueprint, steps),
        )
        publish = await client.post(f"/api/admin/automation-blueprints/{blueprint.id}/publish")
    assert save.status_code == 422, save.text
    assert save.json()["detail"][0]["code"] == "persona_does_not_offer_skill"
    assert save.json()["detail"][0]["step_id"] == str(ai_step.id)
    assert "Invoice Check" in save.json()["detail"][0]["message"]
    assert [i["code"] for i in validate.json()["issues"]] == ["persona_does_not_offer_skill"]
    assert publish.status_code == 422, publish.text
    await db.refresh(blueprint)
    assert blueprint.published is False


@pytest.mark.asyncio
async def test_create_and_patch_refuse_the_retired_persona_tools_field(db):
    """Migration 0118: `persona_tools` is gone — a body still
    carrying it (true, false or null) is refused by name, nothing written;
    a body without it is accepted."""
    admin = await _user(db, role="admin")
    await db.commit()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post(
            "/api/admin/automation-blueprints",
            json={"display_name": "Legacy", "persona_tools": True},
        )
        created = await client.post(
            "/api/admin/automation-blueprints", json={"display_name": "Plain"}
        )
        patches = [
            await client.patch(
                f"/api/admin/automation-blueprints/{created.json()['id']}",
                json={"persona_tools": value},
            )
            for value in (True, False, None)
        ]
    assert refused.status_code == 422
    assert "persona_tools was removed" in refused.text
    assert created.status_code == 201, created.text
    assert "persona_tools" not in created.json()
    assert created.json()["persona_skill_readiness"] == {"ready": True, "issues": []}
    assert [p.status_code for p in patches] == [422, 422, 422]
    names = (
        (await db.execute(select(Automation.display_name).where(Automation.user_id.is_(None))))
        .scalars()
        .all()
    )
    assert "Legacy" not in names


# ---------------------------------------------------------------------------
# The write preview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_preview_names_each_attached_personas_blocked_tools(db):
    """Admin side: every persona the blueprint is attached to counts (the
    worst case) and each persona tool is named with its persona."""
    admin, server, _skill_row, offering, _lacking, blueprint, ai_step = await _admin_setup(db)
    second = await _persona(db, await persona_model_id(db, offering.id), "Second", 9)
    await attach_server(db, offering.id, server.id, ["t_write"])
    await attach_server(db, second.id, server.id, None)
    await offer_automation(db, offering.id, blueprint.id)
    await offer_automation(db, second.id, blueprint.id)
    await db.commit()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        on = await client.get(f"/api/admin/automation-blueprints/{blueprint.id}")
    step = next(s for s in on.json()["steps"] if s["id"] == str(ai_step.id))
    assert "blocked_write_skill" not in step
    assert _bare(step["blocked_write_tools"]) == [
        {
            "server": server.display_name,
            "tool": "t_write",
            "via": "persona",
            "persona_name": offering.name,
        },
        {
            "server": server.display_name,
            "tool": "t_write",
            "via": "persona",
            "persona_name": second.name,
        },
    ]


def _bare(tools: list[dict]) -> list[dict]:
    """A preview without the write-approval fields (the server id, the approval state), which
    test_write_automations.py covers."""
    return [{k: v for k, v in t.items() if k not in ("mcp_server_id", "approval")} for t in tools]


@pytest.mark.asyncio
async def test_employee_preview_counts_the_owners_run_persona(db):
    """Employee side: the instance's preview counts the tools of the persona
    the owner runs the blueprint as — and a declared mutating skill tool is
    named `via: skill`."""
    owner = await _user(db)
    model = await _model(db, "m")
    server = await _server(db, {"t_skill": True, "t_write": False, "t_other": False})
    skill = await _skill(db, server.id, "t_skill", mutating=True)
    persona = await _persona(db, model.id, "Run", 0)
    unrelated = await _persona(db, model.id, "Unrelated", 1)
    await offer_skill(db, persona.id, skill.id)
    await attach_server(db, persona.id, server.id, ["t_write", "t_skill"])
    await attach_server(db, unrelated.id, server.id, ["t_other"])
    await connect(db, owner.id, persona.id)
    await connect(db, owner.id, unrelated.id)
    blueprint, _t, ai_step = await _blueprint_graph(db, skill_id=skill.id)
    await offer_automation(db, persona.id, blueprint.id)
    await _instance(db, blueprint, owner)
    await db.commit()
    app = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        on = await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")
        listed = await client.get("/api/automations/blueprints")
    step = next(s for s in on.json()["steps"] if s["id"] == str(ai_step.id))
    assert _bare(step["blocked_write_tools"]) == [
        {"server": server.display_name, "tool": "t_skill", "via": "skill", "persona_name": None},
        {
            "server": server.display_name,
            "tool": "t_write",
            "via": "persona",
            "persona_name": persona.name,
        },
    ]
    row = next(b for b in listed.json() if b["id"] == str(blueprint.id))
    listed_step = next(s for s in row["steps"] if s["id"] == str(ai_step.id))
    assert listed_step["blocked_write_tools"] == step["blocked_write_tools"]


@pytest.mark.asyncio
async def test_own_automation_preview_counts_the_persona_each_step_runs_as(db):
    """The owner's OWN automation runs EVERY AI step as its one
    persona (Run — not the owner's older Unrelated, which does not own the
    automation), so both the library_skill and the free_prompt step count
    Run's attached tools."""
    owner = await _user(db)
    model = await _model(db, "m")
    server = await _server(db, {"t_skill": True, "t_write": False, "t_other": False})
    skill = await _skill(db, server.id, "t_skill", mutating=False)
    unrelated = await _persona(db, model.id, "Unrelated", 0)
    persona = await _persona(db, model.id, "Run", 5)
    await offer_skill(db, persona.id, skill.id)
    await attach_server(db, persona.id, server.id, ["t_write"])
    await attach_server(db, unrelated.id, server.id, ["t_other"])
    await connect(db, owner.id, persona.id)
    await connect(db, owner.id, unrelated.id)
    automation, _t, ai_step = await _blueprint_graph(db, skill_id=skill.id, owner_id=owner.id)
    automation.persona_id = persona.id
    await db.flush()
    free_block = await _ai_block(db, skill_id=None)
    free_step = AutomationStep(
        automation_id=automation.id, block_id=free_block.id, role=StepRole.ACTION, position=3
    )
    db.add(free_step)
    await _instance(db, automation, owner)
    await db.commit()
    app = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        got = await client.get(f"/api/automations/{automation.id}")
    assert got.status_code == 200, got.text
    steps = {s["id"]: s for s in got.json()["steps"]}
    run_tool = {
        "server": server.display_name,
        "tool": "t_write",
        "via": "persona",
        "persona_name": persona.name,
    }
    assert _bare(steps[str(ai_step.id)]["blocked_write_tools"]) == [run_tool]
    assert _bare(steps[str(free_step.id)]["blocked_write_tools"]) == [run_tool]


# ---------------------------------------------------------------------------
# Admin-control tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_tools_surface_the_pair_check(db):
    admin, _s, _skill_row, offering, lacking, blueprint, _ai = await _admin_setup(db)
    await db.commit()
    actor = make_actor(admin)

    async def _run(name: str, args: dict):
        return await run_admin_tool(
            get_admin_tool(name),
            args,
            actor=actor,
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )

    legacy = await _run(
        "update_blueprint", {"blueprint_id": str(blueprint.id), "persona_tools": True}
    )
    assert legacy.status == "error"
    assert "persona_tools was removed" in (legacy.error or "")

    refused = await _run(
        "attach_automation_to_persona",
        {"persona_id": str(lacking.id), "blueprint_id": str(blueprint.id)},
    )
    assert refused.status == "error"
    assert "Invoice Check" in refused.error and lacking.name in refused.error

    attached = await _run(
        "attach_automation_to_persona",
        {"persona_id": str(offering.id), "blueprint_id": str(blueprint.id)},
    )
    assert attached.status == "success", attached.error

    # Attached to a lacking persona behind the tool's back: publish names it.
    await offer_automation(db, lacking.id, blueprint.id)
    await db.commit()
    published = await _run("publish_blueprint", {"blueprint_id": str(blueprint.id)})
    assert published.status == "error"
    assert "Invoice Check" in published.error and lacking.name in published.error


# ---------------------------------------------------------------------------
# Enable and the listing's `enableable` use the pair with the run persona
# ---------------------------------------------------------------------------


async def _enable_scenario(db: AsyncSession, *, run_persona_offers: bool):
    """Owner connected to A (older, offers the skill, NOT the blueprint) and
    B (offers the blueprint — the run persona — and the skill only when
    told). "Any connected persona offers the skill" holds either way."""
    owner = await _user(db)
    model = await _model(db, "m")
    server = await _server(db, {"t_skill": True})
    skill = await _skill(db, server.id, "t_skill", mutating=False)
    persona_a = await _persona(db, model.id, "A", 0)
    persona_b = await _persona(db, model.id, "B", 10)
    await offer_skill(db, persona_a.id, skill.id)
    if run_persona_offers:
        await offer_skill(db, persona_b.id, skill.id)
    await connect(db, owner.id, persona_a.id)
    await connect(db, owner.id, persona_b.id)
    blueprint, _t, _ai = await _blueprint_graph(db, skill_id=skill.id)
    await offer_automation(db, persona_b.id, blueprint.id)
    await db.commit()
    return owner, blueprint, persona_b


async def _list_and_enable(owner: User, blueprint: Automation):
    app = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/api/automations/blueprints")
        row = next(b for b in listed.json() if b["id"] == str(blueprint.id))
        enabled = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    return row, enabled


@pytest.mark.asyncio
async def test_enable_refused_when_the_run_persona_lacks_the_skill(db):
    owner, blueprint, persona_b = await _enable_scenario(db, run_persona_offers=False)
    row, enabled = await _list_and_enable(owner, blueprint)
    assert row["enableable"] is False
    assert persona_b.name in row["enableable_reason"]
    assert "one of the skills its steps use" in row["enableable_reason"]
    assert "Invoice Check" not in row["enableable_reason"]
    assert enabled.status_code == 409, enabled.text
    assert persona_b.name in enabled.json()["detail"]
    assert "one of the skills its steps use" in enabled.json()["detail"]
    assert "Invoice Check" not in enabled.json()["detail"]
    instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
        )
    ).scalar_one_or_none()
    assert instance is None


@pytest.mark.asyncio
async def test_enable_allowed_when_the_run_persona_offers_the_skill(db):
    owner, blueprint, _b = await _enable_scenario(db, run_persona_offers=True)
    row, enabled = await _list_and_enable(owner, blueprint)
    assert row["enableable"] is True, row["enableable_reason"]
    assert enabled.status_code == 200, enabled.text


@pytest.mark.asyncio
async def test_resume_refused_when_the_run_persona_lacks_the_skill(db):
    """The same pair guards setting an existing instance active again."""
    owner, blueprint, persona_b = await _enable_scenario(db, run_persona_offers=False)
    instance = await _instance(db, blueprint, owner)
    instance.status = AutomationStatus.ERROR
    instance.enabled = True
    await db.commit()
    app = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resumed = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
    assert resumed.status_code == 409, resumed.text
    assert persona_b.name in resumed.json()["detail"]
    assert "Invoice Check" not in resumed.json()["detail"]


@pytest.mark.asyncio
async def test_patch_enable_refused_without_naming_the_skill(db):
    """PATCH `enabled: true` on a disabled instance takes the same refusal."""
    owner, blueprint, persona_b = await _enable_scenario(db, run_persona_offers=False)
    instance = await _instance(db, blueprint, owner)
    instance.status = AutomationStatus.DISABLED
    instance.enabled = False
    await db.commit()
    app = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        patched = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
        )
    assert patched.status_code == 409, patched.text
    assert persona_b.name in patched.json()["detail"]
    assert "Invoice Check" not in patched.json()["detail"]


# ---------------------------------------------------------------------------
# Preview column, unclassified attached tool, run-start
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preview_reads_the_dispatched_skill_not_only_the_visibility_gate(db):
    """A library_skill block with NO `required_skill_id` whose dispatched
    (`source_skill_id`) skill declares a mutating tool: the preview marks
    it — the run's ceiling would block it."""
    owner = await _user(db)
    model = await _model(db, "m")
    server = await _server(db, {"t_x": False})
    skill = await _skill(db, server.id, "t_x", mutating=None)
    persona = await _persona(db, model.id, "P", 0)
    await offer_skill(db, persona.id, skill.id)
    await connect(db, owner.id, persona.id)
    blueprint, _t, ai_step = await _blueprint_graph(db, skill_id=skill.id, gate_skill=False)
    await offer_automation(db, persona.id, blueprint.id)
    await _instance(db, blueprint, owner)
    await db.commit()
    app = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        got = await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")
    step = next(s for s in got.json()["steps"] if s["id"] == str(ai_step.id))
    assert _bare(step["blocked_write_tools"]) == [
        {"server": server.display_name, "tool": "t_x", "via": "skill", "persona_name": None}
    ]


@pytest.mark.asyncio
async def test_ceiling_blocks_an_unclassified_tool_the_persona_attaches(db):
    """Fail-safe: an attached tool with no annotation (`infer_mutating` ->
    None) is refused under `read_only` like a mutating one."""
    sup, model = await _model(db, "sup"), await _model(db, "p")
    await _set_supervisor(db, sup.id)
    server = await _server(db, {"t_skill": True, "t_unknown": None})
    skill = await _skill(db, server.id, "t_skill", mutating=False)
    owner = await _user(db)
    persona = await _persona(db, model.id, "P", 0)
    await offer_skill(db, persona.id, skill.id)
    await attach_server(db, persona.id, server.id, ["t_unknown"])
    await connect(db, owner.id, persona.id)
    models = _Models()
    models.persona(model.id, "P", "t_unknown")
    mcp_calls: list[str] = []
    p1, p2, p3 = _patched(models, mcp_calls)
    with p1, p2, p3, pytest.raises(AutonomyCeilingError):
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            await run_library_skill_step(
                db,
                owner_id=owner.id,
                audit_event_id=uuid.uuid4(),
                persona_id=persona.id,
                skill_id=skill.id,
                prompt="check",
            )
    assert mcp_calls == []


@pytest.mark.asyncio
async def test_run_start_refuses_before_an_earlier_allowed_step_runs(session_factory):
    """trigger -> free_prompt -> library_skill (the run persona lacks its
    skill) -> delivery: the run is refused at START — the free_prompt step,
    which the persona could run, never makes its model call and nothing is
    delivered. (The step-time backstop alone would let the first step run.)"""
    async with session_factory() as s:
        model = await _model(s, "b")
        sup = await _model(s, "sup")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_skill": True})
        skill = await _skill(s, server.id, "t_skill", mutating=False)
        owner = await _user(s)
        persona_b = await _persona(s, model.id, "B", 0)
        await connect(s, owner.id, persona_b.id)
        blueprint, trigger, free_step = await _blueprint_graph(s, skill_id=None)
        skill_block = await _ai_block(s, skill_id=skill.id)
        skill_step = AutomationStep(
            automation_id=blueprint.id, block_id=skill_block.id, role=StepRole.ACTION, position=2
        )
        s.add(skill_step)
        await s.flush()
        # Re-wire: free_prompt -> library_skill -> delivery.
        edge = (
            await s.execute(
                select(AutomationEdge).where(AutomationEdge.from_step_id == free_step.id)
            )
        ).scalar_one()
        delivery_id = edge.to_step_id
        edge.to_step_id = skill_step.id
        s.add(
            AutomationEdge(
                automation_id=blueprint.id, from_step_id=skill_step.id, to_step_id=delivery_id
            )
        )
        await offer_automation(s, persona_b.id, blueprint.id)
        instance = await _instance(s, blueprint, owner)
        await s.commit()
        ids = (blueprint.id, instance.id, trigger.id, model.id, sup.id, persona_b.name)

    models = _Models()
    models.supervisor(ids[4])
    models.persona(ids[3], "B", None)
    p1, p2, p3 = _patched(models, [])
    async with session_factory() as s:
        bp = await s.get(Automation, ids[0])
        inst = await s.get(AutomationInstance, ids[1])
        trig = await s.get(AutomationStep, ids[2])
        with p1, p2, p3:
            await run_graph(s, bp, inst, trig, trigger=AutomationTrigger.SCHEDULED)
        run = (
            await s.execute(select(AutomationRun).where(AutomationRun.instance_id == ids[1]))
        ).scalar_one()
        audit = (
            (await s.execute(select(AuditEvent).where(AuditEvent.automation_id == ids[0])))
            .scalars()
            .all()
        )
        await s.refresh(inst)
    assert models.calls == []
    assert audit == []
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert inst.status == AutomationStatus.ERROR
    assert ids[5] in (inst.last_error or "")


# ---------------------------------------------------------------------------
# The owner messages of the two persona-only refusals
# ---------------------------------------------------------------------------


async def _run_and_reload(session_factory, ids, patches):
    async with session_factory() as s:
        automation = await s.get(Automation, ids["automation"])
        instance = await s.get(AutomationInstance, ids["instance"])
        trigger = await s.get(AutomationStep, ids["trigger"])
        with patches[0], patches[1], patches[2]:
            await run_graph(s, automation, instance, trigger, trigger=AutomationTrigger.SCHEDULED)
        run = (
            await s.execute(
                select(AutomationRun).where(AutomationRun.instance_id == ids["instance"])
            )
        ).scalar_one()
        await s.refresh(instance)
    return run, instance


@pytest.mark.asyncio
async def test_own_automation_whose_persona_is_unreachable_errors_naming_the_persona(
    session_factory,
):
    """The owner's own automation belongs to one
    persona; once the owner is disconnected from it the run is refused at
    start — `AutomationPersonaUnreachableError` before any model call: the
    run closes `rbac_denied`, the instance goes to `error`, and the owner is
    told the persona by name (never a skill)."""
    async with session_factory() as s:
        sup = await _model(s, "sup")
        await _set_supervisor(s, sup.id)
        owner = await _user(s)
        persona = await _persona(s, sup.id, "Finance Desk", 0)
        automation, trigger, _ai = await _blueprint_graph(s, skill_id=None, owner_id=owner.id)
        automation.persona_id = persona.id
        instance = await _instance(s, automation, owner)
        await s.commit()
        ids = {"automation": automation.id, "instance": instance.id, "trigger": trigger.id}
        persona_name = persona.name

    models = _Models()
    models.supervisor(sup.id)
    run, instance = await _run_and_reload(session_factory, ids, _patched(models, []))
    assert models.calls == []
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert instance.status == AutomationStatus.ERROR
    assert f"can't reach the persona {persona_name!r}" in (instance.last_error or "")
    assert "none of your personas offers" not in (instance.last_error or "")


@pytest.mark.asyncio
async def test_tool_detached_mid_run_errors_naming_the_persona_not_the_tool(session_factory):
    """An admin blueprint's run persona B attaches `t_read`; it is detached
    after the step started (between the model's choice and the call): the
    attached-tool chokepoint refuses it and the owner is told B no longer
    offers a tool the automation uses — B named, neither the tool nor a
    skill (the tool name is admin-tier)."""
    async with session_factory() as s:
        sup, model_b = await _model(s, "sup"), await _model(s, "b")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_skill": True, "t_read": True})
        skill = await _skill(s, server.id, "t_skill", mutating=False)
        owner = await _user(s)
        persona_b = await _persona(s, model_b.id, "B", 0)
        await offer_skill(s, persona_b.id, skill.id)
        await attach_server(s, persona_b.id, server.id, ["t_read"])
        await connect(s, owner.id, persona_b.id)
        blueprint, trigger, _ai = await _blueprint_graph(s, skill_id=skill.id)
        await offer_automation(s, persona_b.id, blueprint.id)
        instance = await _instance(s, blueprint, owner)
        await s.commit()
        ids = {"automation": blueprint.id, "instance": instance.id, "trigger": trigger.id}
        persona_id, persona_name, server_id = persona_b.id, persona_b.name, server.id

    async def _detach_then_call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        async with session_factory() as other:
            await other.execute(
                delete(PersonaServer).where(
                    PersonaServer.persona_id == persona_id,
                    PersonaServer.mcp_server_id == server_id,
                )
            )
            await other.commit()
        return ModelResponse(parts=[ToolCallPart(tool_name="t_read", args={})])

    models = _Models()
    models.supervisor(sup.id)
    models.by_id[model_b.id] = FunctionModel(_detach_then_call)
    mcp_calls: list[str] = []
    run, instance = await _run_and_reload(session_factory, ids, _patched(models, mcp_calls))
    error = instance.last_error or ""
    assert mcp_calls == []
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert instance.status == AutomationStatus.ERROR
    assert f"the persona {persona_name!r} it runs as no longer offers a tool" in error
    assert "t_read" not in error
    assert "Invoice Check" not in error and "skill" not in error
