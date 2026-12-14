"""Integration tests: the chokepoint's per-call guards must never be hoisted
or cached ACROSS calls within the same turn.

This file drives scenarios where the ONLY thing that changes between the
two calls in one turn is the field a naive per-turn cache would get wrong:

  - the SAME skill, two DIFFERENT declared tools with different
    ``mutating`` classifications, called twice under a ``read_only``
    ceiling. A per-skill (rather than per-(server,tool)) cache of the first
    call's ``mutating`` resolution would let the second, mutating call
    through — invariant 3, the most severe failure this file can produce.
  - two DIFFERENT skills sharing a server, where one skill declares a
    tool the other does not. A cache keyed only on (server, tool) — rather
    than (skill, server, tool) — would let a skill dispatch a tool it never
    declared, once some OTHER skill had already "warmed" that key this turn.
    a ``PersonaSubagent`` run registers ONE skill, but a
    turn's outer run and its nested ``consult_persona`` run (a different
    skill) share the same ``seq_ref``/``position_ref`` counters, so one turn
    can still dispatch two skills' tools through this chokepoint.

Drives ``PersonaSubagent._execute_skill_call`` directly, twice, with the SAME
shared ``seq_ref``/``position_ref``/``calls``/``failed_calls`` mutable state
that ``PersonaSubagent.run`` shares across every tool call in a real turn —
this is what makes a per-turn cache observable at all. Real DB, real
``skill_tools`` rows (mirrors ``test_declared_tools.py``'s style); the only
mocked external seam is the outbound MCP call.
"""

import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import AutonomyCeilingError, PersonaSubagent, UndeclaredToolError
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ToolErrorPolicy,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.persona_access import (
    grant_via_persona,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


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


# ---------------------------------------------------------------------------
# Fixture builders (mirrors test_declared_tools.py / test_multi_step_subagent.py)
# ---------------------------------------------------------------------------


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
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
    return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    return model


async def _make_group(db: AsyncSession, model_id: uuid.UUID) -> Persona:
    """A persona on *model_id* — skill groups are gone; the
    helper keeps its legacy name so the tests read unchanged: a "group"
    here is the persona the skills are offered by."""
    return await make_persona(db, model_id=model_id)


async def _make_mcp_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest=None,  # tool_in_manifest(None, ...) is optimistic-True
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(db: AsyncSession, group_id: uuid.UUID, name: str) -> Skill:
    skill = Skill(name=name, display_name=name, enabled=True)
    db.add(skill)
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


async def _declare_tool(
    db: AsyncSession,
    skill_id: uuid.UUID,
    server_id: uuid.UUID,
    mcp_tool: str,
    *,
    mutating: bool | None = None,
) -> SkillTool:
    row = SkillTool(
        skill_id=skill_id, mcp_server_id=server_id, mcp_tool=mcp_tool, mutating=mutating
    )
    db.add(row)
    await db.flush()
    return row


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _grant(db: AsyncSession, user_id: uuid.UUID, *, skill_id: uuid.UUID):
    """The skill's group persona offers it and the role's users
    are connected to that persona. Returns the persona."""
    return await grant_via_persona(db, user_id=user_id, skill_id=skill_id)


# ---------------------------------------------------------------------------
# Ceiling `mutating` resolution must be fresh per (server, tool),
# never cached per skill across calls in one turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_mutating_is_resolved_fresh_per_call_not_cached_per_skill(db):
    """ONE skill declares ``read_tool`` (mutating=False) and ``write_tool``
    (mutating=True) on the same server. Under a ``read_only`` ceiling,
    calling ``read_tool`` then ``write_tool`` IN THE SAME TURN (shared
    seq_ref/position_ref/calls, exactly as ``PersonaSubagent.run`` shares them
    across a multi-call loop) must refuse the second call. A cache of the
    first call's ``mutating`` resolution keyed only on the SKILL (not on the
    specific (server, tool) pair) would let the mutating write dispatch —
    invariant 3, the most severe failure this file can produce.
    """
    server = await _make_mcp_server(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    skill = await _make_skill(db, group.id, "multi-mutating-skill")
    await _declare_tool(db, skill.id, server.id, "read_tool", mutating=False)
    await _declare_tool(db, skill.id, server.id, "write_tool", mutating=True)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()
    seq_ref = [0]
    position_ref = [0]
    calls: list = []
    failed_calls: list = []

    async def _mcp_result(*args, **kwargs):
        return "ok"

    def _call_kwargs(mcp_tool: str) -> dict:
        return dict(
            mcp_server_id=server.id,
            mcp_tool=mcp_tool,
            user_id=user.id,
            audit_event_id=audit_event_id,
            db=db,
            persona=persona,
            server_name=server.display_name,
            seq_ref=seq_ref,
            position_ref=position_ref,
            calls=calls,
            failed_calls=failed_calls,
            tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
        )

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        async with ceiling_context("read_only"):
            # First call: read_tool, mutating=False -> allowed.
            result = await subagent._execute_skill_call(skill, {}, **_call_kwargs("read_tool"))
            assert result == "ok"

            # Second call, SAME turn: write_tool, mutating=True -> must be
            # refused. A per-skill cache "warmed" by the first call would
            # wrongly reuse mutating=False here.
            with pytest.raises(AutonomyCeilingError):
                await subagent._execute_skill_call(skill, {}, **_call_kwargs("write_tool"))

    await _drain_background_tasks()
    assert len(calls) == 1, "only the read_tool call should have dispatched"
    assert calls[0].mcp_tool == "read_tool"


# ---------------------------------------------------------------------------
# The declared-tool-set gate must be resolved fresh per (skill, server,
# tool), never cached across DIFFERENT skills in one turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declared_set_gate_is_resolved_fresh_per_call_not_cached_across_skills(db):
    """``skill_b`` declares ``(server, t1)`` and ``(server, t2)``; ``skill_a``
    declares only ``(server, t1)``. Calling skill_b's ``t2`` (a real,
    successful dispatch) and THEN skill_a's ``t2`` in the SAME turn must
    refuse the second call — skill_a never declared ``t2``. A cache keyed
    only on ``(server, tool)`` (not also on skill) would let skill_a's call
    through once skill_b's call had already "warmed" that key this turn.
    """
    server = await _make_mcp_server(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    skill_a = await _make_skill(db, group.id, "skill-a")
    skill_b = await _make_skill(db, group.id, "skill-b")
    await _declare_tool(db, skill_a.id, server.id, "t1")
    await _declare_tool(db, skill_b.id, server.id, "t1")
    await _declare_tool(db, skill_b.id, server.id, "t2")
    user = await _make_role_user(db)
    await _grant(db, user.id, skill_id=skill_a.id)
    persona = await _grant(db, user.id, skill_id=skill_b.id)

    subagent = PersonaSubagent(persona.id, skill_b.id)
    audit_event_id = uuid.uuid4()
    seq_ref = [0]
    position_ref = [0]
    calls: list = []
    failed_calls: list = []

    async def _mcp_result(*args, **kwargs):
        return "ok"

    def _call_kwargs(mcp_tool: str) -> dict:
        return dict(
            mcp_server_id=server.id,
            mcp_tool=mcp_tool,
            user_id=user.id,
            audit_event_id=audit_event_id,
            db=db,
            persona=persona,
            server_name=server.display_name,
            seq_ref=seq_ref,
            position_ref=position_ref,
            calls=calls,
            failed_calls=failed_calls,
            tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
        )

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        # First call: skill_b/t2 -> declared for skill_b, succeeds.
        result = await subagent._execute_skill_call(skill_b, {}, **_call_kwargs("t2"))
        assert result == "ok"

        # Second call, SAME turn: skill_a/t2 -> skill_a never declared t2,
        # must be refused. A cache warmed by skill_b's call above must not
        # leak across the skill boundary.
        with pytest.raises(UndeclaredToolError):
            await subagent._execute_skill_call(skill_a, {}, **_call_kwargs("t2"))

    await _drain_background_tasks()
    assert len(calls) == 1, "only skill_b's t2 call should have dispatched"
    assert calls[0].skill_name == "skill-b"
