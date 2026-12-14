"""The single gate with security profiles.

A user reaches a skill iff a connected, enabled persona offers the enabled
skill; they reach one of its tools iff, in addition, the user's
security profile, if any, denies neither that tool's server nor the tool
itself. A profile has no skill list (decision 2026-09-24, migration
0109): it never denies a skill as such, only its tools. Deny wins; an allow
list makes its kind a whitelist (servers profile-wide, tools per server); no
profile narrows nothing.

The precedence matrix below is checked at three layers for every case, so
they cannot drift apart:

  1. ``backend.rbac.enforce.check_access`` per (server, tool), and the
     skill-level ``check_skill_access``;
  2. the listings (``get_accessible_skills`` and ``GET /api/skills``'s
     service, with its ``restricted`` marker) — listed iff the
     skill-level gate passes, which a profile never changes;
  3. the CHOKEPOINT itself — ``PersonaSubagent._execute_skill_call``
     driven directly for each declared tool (bypassing the build-time
     omission of denied tools, so a chokepoint that stopped checking the
     tool would dispatch a denied one and turn this red).

Plus: a mid-turn profile assignment is caught on the next call; the
subagent does not offer a denied tool to the model; an admin is restricted
by their own profile; persona-first precedence; personal skills; a skill's
access never depends on the profile except through its tools.

Each test runs inside a rolled-back transaction; only true external seams
(the MCP HTTP call, ``resolve_model``) are mocked.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.exceptions import ProfileDeniedError, RBACDeniedError
from backend.agents.groups.base import PersonaSubagent
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    ProfileEffect,
    ToolErrorPolicy,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.rbac.enforce import (
    check_access,
    check_skill_access,
    check_skill_dispatchable,
    check_skills_dispatchable_batch,
    connected_personas_offering,
    get_accessible_offers,
    get_accessible_skills,
)
from backend.services.rbac import list_accessible_skills
from backend.tests.fixtures.persona_access import (
    connect,
    make_home_persona,
    make_persona,
    offer_skill,
    own_skill,
)
from backend.tests.fixtures.security_profiles import assign, assign_profile, make_profile
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

ALLOW = ProfileEffect.ALLOW.value
DENY = ProfileEffect.DENY.value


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


# ---------------------------------------------------------------------------
# The world: one user connected to one persona offering one skill that
# declares two tools on each of two servers (A: a1, a2; B: b1, b2).
# ---------------------------------------------------------------------------


@dataclass
class World:
    user: User
    persona: Persona
    skill: Skill
    other_skill: Skill
    a: McpServer
    b: McpServer

    def ref(self, label: str) -> tuple[uuid.UUID, str]:
        server = self.a if label.startswith("a") else self.b
        return (server.id, label)


ALL = ("a1", "a2", "b1", "b2")


async def _server(db: AsyncSession, tools: tuple[str, ...]) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest={"tools": [{"name": t} for t in tools]},
    )
    db.add(server)
    await db.flush()
    return server


async def _world(db: AsyncSession, *, is_admin: bool = False) -> World:
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    persona = await make_persona(db, model_id=model.id)
    a = await _server(db, ("a1", "a2"))
    b = await _server(db, ("b1", "b2"))
    skill = Skill(name="gate-skill", display_name="Gate Skill")
    other = Skill(name="other-skill", display_name="Other Skill")
    db.add_all([skill, other])
    await db.flush()
    for server, tool in ((a, "a1"), (a, "a2"), (b, "b1"), (b, "b2")):
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    db.add(SkillTool(skill_id=other.id, mcp_server_id=a.id, mcp_tool="a1"))
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    await offer_skill(db, persona.id, other.id)
    await db.flush()
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="U",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="admin" if is_admin else "user",
    )
    db.add(user)
    await db.flush()
    await connect(db, user.id, persona.id)
    return World(user=user, persona=persona, skill=skill, other_skill=other, a=a, b=b)


def _entries(w: World, spec: dict) -> dict:
    """Resolve a case's symbolic entries against the world."""
    out: dict = {}
    if "servers" in spec:
        out["servers"] = {(w.a.id if k == "A" else w.b.id): v for k, v in spec["servers"].items()}
    if "tools" in spec:
        out["tools"] = {w.ref(k): v for k, v in spec["tools"].items()}
    return out


# (case id, profile spec or None for no profile, tools that pass). The skill
# itself is listed and dispatchable in every case — even the last, where the
# profile denies every one of its tools.
MATRIX = [
    ("no_profile", None, ALL),
    ("empty_profile", {}, ALL),
    ("server_deny_A", {"servers": {"A": DENY}}, ("b1", "b2")),
    ("server_allow_list_A_only", {"servers": {"A": ALLOW}}, ("a1", "a2")),
    ("server_allow_list_both", {"servers": {"A": ALLOW, "B": ALLOW}}, ALL),
    ("tool_deny_a1", {"tools": {"a1": DENY}}, ("a2", "b1", "b2")),
    ("tool_allow_list_on_A_with_a1", {"tools": {"a1": ALLOW}}, ("a1", "b1", "b2")),
    ("tool_allow_on_A_and_tool_deny_on_B", {"tools": {"a1": ALLOW, "b1": DENY}}, ("a1", "b2")),
    ("tool_allow_lists_on_both_servers", {"tools": {"a1": ALLOW, "b2": ALLOW}}, ("a1", "b2")),
    (
        "server_allow_A_plus_tool_deny_a2_deny_wins",
        {"servers": {"A": ALLOW}, "tools": {"a2": DENY}},
        ("a1",),
    ),
    (
        "server_deny_A_beats_tool_allow_a1",
        {"servers": {"A": DENY}, "tools": {"a1": ALLOW}},
        ("b1", "b2"),
    ),
    ("both_servers_denied", {"servers": {"A": DENY, "B": DENY}}, ()),
]


async def _apply(db: AsyncSession, w: World, spec: dict | None) -> None:
    if spec is not None:
        await assign_profile(db, w.user.id, **_entries(w, spec))


async def _chokepoint(w: World, db: AsyncSession, label: str) -> str:
    """Drive ONE call of the gate skill's tool *label* straight through the
    chokepoint. Returns ``"dispatched"``, ``"profile"`` or ``"persona"``."""
    server_id, tool = w.ref(label)
    server = w.a if label.startswith("a") else w.b
    subagent = PersonaSubagent(w.persona.id, w.skill.id)

    async def _mcp(base_url, server_name, tool_name, arguments, **kwargs):
        return f"ok:{tool_name}"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp):
        try:
            await subagent._execute_skill_call(
                w.skill,
                {},
                mcp_server_id=server_id,
                mcp_tool=tool,
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                db=db,
                persona=w.persona,
                server_name=server.display_name,
                seq_ref=[0],
                position_ref=[0],
                calls=[],
                failed_calls=[],
                tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
            )
        except ProfileDeniedError:
            return "profile"
        except RBACDeniedError:
            return "persona"
    return "dispatched"


async def _assert_skill_reachable(user_id: uuid.UUID, skill_id: uuid.UUID, db) -> None:
    """Every skill-level surface of the gate lets the skill through."""
    assert await check_skill_access(user_id, skill_id, db)
    assert (await check_access(user_id, skill_id, db, tools=())).allowed
    assert await check_skill_dispatchable(user_id, skill_id, db)
    assert (await check_skills_dispatchable_batch(user_id, [skill_id], db))[skill_id]
    assert await connected_personas_offering(user_id, skill_id, db)
    assert skill_id in {s.id for s in await get_accessible_skills(user_id, db)}
    assert skill_id in {s.id for s, _p in await get_accessible_offers(user_id, db)}
    assert skill_id in {r.id for r in await list_accessible_skills(user_id)}


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "spec", "passes"), MATRIX, ids=[m[0] for m in MATRIX])
async def test_gate_precedence_matrix(db, case, spec, passes):
    w = await _world(db)
    await _apply(db, w, spec)

    # 1. The gate, per tool and at skill level.
    for label in ALL:
        decision = await check_access(w.user.id, w.skill.id, db, tools=[w.ref(label)])
        assert decision.allowed is (label in passes), (case, label)
        if not decision.allowed:
            assert decision.denied_by == "profile"
            assert decision.profile_name is not None
    await _assert_skill_reachable(w.user.id, w.skill.id, db)

    # 2. The listings mark a skill with any denied tool as restricted —
    # naming only the tools the user can reach.
    row = {r.id: r for r in await list_accessible_skills(w.user.id)}[w.skill.id]
    assert row.restricted is (set(passes) != set(ALL))
    assert sorted(t.mcp_tool for t in row.tools) == sorted(passes)

    # 3. The chokepoint refuses exactly the denied tools.
    for label in ALL:
        outcome = await _chokepoint(w, db, label)
        assert outcome == ("dispatched" if label in passes else "profile"), (case, label)


@pytest.mark.asyncio
async def test_persona_half_comes_first_a_profile_never_widens(db):
    """No connected persona offers the skill: refused as a persona denial
    even under a profile that allows everything — a profile only narrows."""
    w = await _world(db)
    stranger = User(
        email=f"s-{uuid.uuid4()}@test.local",
        display_name="S",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(stranger)
    await db.flush()
    await assign_profile(
        db,
        stranger.id,
        servers={w.a.id: ALLOW, w.b.id: ALLOW},
        tools={w.ref("a1"): ALLOW},
    )
    decision = await check_access(stranger.id, w.skill.id, db, tools=[w.ref("a1")])
    assert decision.allowed is False
    assert decision.denied_by == "persona"
    assert decision.profile_name is None
    assert w.skill.id not in {s.id for s in await get_accessible_skills(stranger.id, db)}


@pytest.mark.asyncio
async def test_unassigning_the_profile_restores_full_access(db):
    w = await _world(db)
    await assign_profile(db, w.user.id, tools={w.ref("a1"): DENY})
    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a1")])
    await assign(db, w.user.id, None)
    assert await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a1")])


@pytest.mark.asyncio
async def test_personal_skill_is_narrowed_by_its_owners_profile(db):
    """A personal skill — on a persona its owner reaches —
    follows the same gate: its owner's profile reaches it only through its
    tools."""
    w = await _world(db)
    personal = Skill(name=f"personal-{uuid.uuid4()}", display_name="Mine")
    db.add(personal)
    await db.flush()
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=w.a.id, mcp_tool="a1"))
    await db.flush()
    home = await make_home_persona(db, w.user.id)
    await own_skill(db, personal, w.user.id, home.id)
    assert await check_skill_access(w.user.id, personal.id, db)

    profile = await assign_profile(db, w.user.id, tools={w.ref("a1"): DENY})
    assert await check_skill_access(w.user.id, personal.id, db)
    assert not await check_access(w.user.id, personal.id, db, tools=[w.ref("a1")])
    rows = {r.id: r for r in await list_accessible_skills(w.user.id)}
    assert rows[personal.id].restricted is True
    assert rows[personal.id].tools == []

    await assign(db, w.user.id, None)
    await db.delete(profile)
    await assign_profile(db, w.user.id, restrict_servers=True)
    await _assert_skill_reachable(w.user.id, personal.id, db)
    assert not await check_access(w.user.id, personal.id, db, tools=[w.ref("a1")])


@pytest.mark.asyncio
async def test_a_skills_access_depends_on_the_profile_only_through_its_tools(db):
    """Decision 2026-09-24: a profile restricts servers and tools,
    never a skill. Under the strictest profile there is — whitelist mode
    with nothing allowed, plus an explicit deny on every server and tool —
    both skills stay reachable on every skill-level surface, and exactly the
    tool calls are refused, as profile denials."""
    w = await _world(db)
    await assign_profile(
        db,
        w.user.id,
        name="Nothing",
        restrict_servers=True,
        servers={w.a.id: DENY, w.b.id: DENY},
        tools={w.ref(label): DENY for label in ALL},
    )
    for skill in (w.skill, w.other_skill):
        await _assert_skill_reachable(w.user.id, skill.id, db)
    for label in ALL:
        decision = await check_access(w.user.id, w.skill.id, db, tools=[w.ref(label)])
        assert (decision.allowed, decision.denied_by) == (False, "profile")
        assert decision.profile_name == "Nothing"
    rows = {r.id: r for r in await list_accessible_skills(w.user.id)}
    assert rows[w.skill.id].restricted is True
    assert rows[w.skill.id].tools == []


# ---------------------------------------------------------------------------
# The real tool loop: omission + the per-call re-check
# ---------------------------------------------------------------------------


def _offered(info: AgentInfo) -> set[str]:
    return {t.name for t in info.function_tools}


@pytest.mark.asyncio
async def test_admin_with_a_profile_is_restricted_in_chat(db):
    """Admins are users here: an admin's own profile narrows the tools their
    chat turn is offered, and the allowed tool on the SAME server still
    dispatches."""
    w = await _world(db, is_admin=True)
    await assign_profile(db, w.user.id, tools={w.ref("a1"): DENY})
    seen: list[set[str]] = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(_offered(info))
        if len(seen) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="gate-skill__a2", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    dispatched: list[str] = []

    async def _mcp(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(tool_name)
        return "ok"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
    ):
        await PersonaSubagent(w.persona.id, w.skill.id).run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="go",
            db=db,
        )
    assert "gate-skill__a1" not in seen[0]
    assert {"gate-skill__a2", "gate-skill__b1", "gate-skill__b2"} <= seen[0]
    assert dispatched == ["a2"]


@pytest.mark.asyncio
async def test_profile_assigned_mid_turn_refuses_the_next_call(db):
    """The chokepoint re-reads the profile on every call: a1 succeeds, the
    user is given a profile denying a2 while a1 runs, and the second call
    (tool a2) is refused with a profile denial — audited as rbac_denied, traced
    as rbac_denied with reason security_profile and no skill or tool name."""
    w = await _world(db)
    profile = await make_profile(db, name="Mid Turn", tools={w.ref("a2"): DENY})
    audit_event_id = uuid.uuid4()
    n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        tool = "gate-skill__a1" if n[0] == 1 else "gate-skill__a2"
        return ModelResponse(parts=[ToolCallPart(tool_name=tool, args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    dispatched: list[str] = []

    async def _mcp(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(tool_name)
        await assign(db, w.user.id, profile.id)
        return "ok"

    traced: list[tuple] = []

    def _trace(audit_id, seq, event_type, actor, payload):
        traced.append((event_type, payload))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
        patch("backend.agents.groups.base.write_trace_event", side_effect=_trace),
    ):
        with pytest.raises(ProfileDeniedError) as exc_info:
            await PersonaSubagent(w.persona.id, w.skill.id).run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="go",
                db=db,
            )
    assert dispatched == ["a1"]
    assert exc_info.value.profile_name == "Mid Turn"

    await _drain()
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep)
                .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
                .order_by(AuditToolCallStep.position)
            )
        )
        .scalars()
        .all()
    )
    assert [s.status for s in steps] == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.RBAC_DENIED.value,
    ]
    assert "Mid Turn" in (steps[1].response_summary or "")
    denied = [e for e in traced if e[0] == TraceEventType.RBAC_DENIED]
    assert len(denied) == 1
    assert denied[0][1] == {"persona_name": w.persona.name, "reason": "security_profile"}
