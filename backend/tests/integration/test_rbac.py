"""Integration tests for the access predicate.

A user reaches a skill iff one of the personas they are CONNECTED to
(``user_personas``) OFFERS it (``persona_skills``), the skill is enabled and
the persona is enabled (``personas.enabled``); a PERSONAL skill
(``skills.owner_user_id`` + its home persona ``owner_persona_id``, no
``persona_skills`` row) is reached by its owner only, through that persona.
There are no role grants (the roles tables went) and no
skill groups.

Runs against a local PostgreSQL database; each test runs inside a
rolled-back transaction.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.rbac.enforce import (
    check_skill_access,
    check_skill_dispatchable,
    check_skills_dispatchable_batch,
    connected_personas_offering,
    get_accessible_offers,
    get_accessible_skills,
    get_connected_personas,
)
from backend.tests.fixtures.persona_access import connect, make_persona, offer_skill
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


# ---------------------------------------------------------------------------
# Helpers — minimal fixture rows inside the test's transaction
# ---------------------------------------------------------------------------


async def _make_model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    return model


async def _make_persona(db: AsyncSession, *, enabled: bool = True) -> Persona:
    """A persona with its own model."""
    model = await _make_model(db)
    return await make_persona(db, model_id=model.id, enabled=enabled)


async def _make_skill(
    db: AsyncSession,
    persona: Persona,
    *,
    offered: bool = True,
    enabled: bool = True,
    name_prefix: str = "skill",
    owner_user_id: uuid.UUID | None = None,
) -> Skill:
    """A skill declaring one tool, offered by *persona* — or, with
    *owner_user_id*, that user's PERSONAL skill whose home persona is
    *persona* (never offered through ``persona_skills``)."""
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    skill = Skill(
        name=f"{name_prefix}-{uuid.uuid4()}",
        display_name="Skill",
        enabled=enabled,
        owner_user_id=owner_user_id,
        owner_persona_id=persona.id if owner_user_id is not None else None,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t"))
    await db.flush()
    if offered and owner_user_id is None:
        await offer_skill(db, persona.id, skill.id)
    return skill


async def _make_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _set_persona_enabled(db: AsyncSession, persona: Persona, enabled: bool) -> None:
    persona.enabled = enabled
    await db.flush()


async def _all_views(db: AsyncSession, user_id: uuid.UUID, skill_id: uuid.UUID) -> list[bool]:
    """The same question asked of every public entry point — they must agree
    (listing is exactly what dispatch passes)."""
    return [
        await check_skill_access(user_id, skill_id, db),
        await check_skill_dispatchable(user_id, skill_id, db),
        (await check_skills_dispatchable_batch(user_id, [skill_id], db))[skill_id],
        skill_id in {s.id for s in await get_accessible_skills(user_id, db)},
        skill_id in {s.id for s, _p in await get_accessible_offers(user_id, db)},
        bool(await connected_personas_offering(user_id, skill_id, db)),
    ]


# ---------------------------------------------------------------------------
# The predicate — every case, asked of every entry point
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connected_persona_offering_the_skill_grants(db):
    persona = await _make_persona(db)
    skill = await _make_skill(db, persona)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    assert await _all_views(db, user.id, skill.id) == [True] * 6


@pytest.mark.asyncio
async def test_no_connection_denies(db):
    persona = await _make_persona(db)
    skill = await _make_skill(db, persona)
    user = await _make_user(db)

    assert await _all_views(db, user.id, skill.id) == [False] * 6


@pytest.mark.asyncio
async def test_connected_persona_not_offering_the_skill_denies(db):
    """A skill in the library but not attached to the connected persona —
    ``persona_skills`` governs."""
    persona = await _make_persona(db)
    skill = await _make_skill(db, persona, offered=False)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    assert await _all_views(db, user.id, skill.id) == [False] * 6


@pytest.mark.asyncio
async def test_skill_offered_by_one_persona_only_reaches_that_personas_users(db):
    """A skill attached to persona B only: the user connected to B reaches
    it, the user connected to A does not."""
    persona_a = await _make_persona(db)
    persona_b = await _make_persona(db)
    skill = await _make_skill(db, persona_a, offered=False)
    await offer_skill(db, persona_b.id, skill.id)
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    await connect(db, user_a.id, persona_a.id)
    await connect(db, user_b.id, persona_b.id)

    assert await _all_views(db, user_b.id, skill.id) == [True] * 6
    assert await _all_views(db, user_a.id, skill.id) == [False] * 6


@pytest.mark.asyncio
async def test_disabled_persona_denies(db):
    persona = await _make_persona(db, enabled=False)
    skill = await _make_skill(db, persona)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    assert await _all_views(db, user.id, skill.id) == [False] * 6


@pytest.mark.asyncio
async def test_disabled_skill_denies(db):
    persona = await _make_persona(db)
    skill = await _make_skill(db, persona, enabled=False)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    assert await _all_views(db, user.id, skill.id) == [False] * 6


@pytest.mark.asyncio
async def test_disconnected_user_denies(db):
    persona = await _make_persona(db)
    skill = await _make_skill(db, persona)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)
    assert await check_skill_access(user.id, skill.id, db) is True

    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == user.id, UserPersona.persona_id == persona.id
        )
    )
    await db.flush()

    assert await _all_views(db, user.id, skill.id) == [False] * 6


@pytest.mark.asyncio
async def test_one_enabled_persona_is_enough_when_another_offering_persona_is_disabled(db):
    disabled = await _make_persona(db, enabled=False)
    enabled = await _make_persona(db)
    skill = await _make_skill(db, disabled)
    await offer_skill(db, enabled.id, skill.id)
    user = await _make_user(db)
    await connect(db, user.id, disabled.id)
    await connect(db, user.id, enabled.id)

    assert await _all_views(db, user.id, skill.id) == [True] * 6
    assert [p.id for p in await connected_personas_offering(user.id, skill.id, db)] == [enabled.id]


@pytest.mark.asyncio
async def test_personal_skill_reachable_by_its_owner_through_the_home_persona_only(db):
    """A personal skill lives on the persona it was taught on
    (no ``persona_skills`` row). The owner reaches it while connected to
    that persona (enabled); a colleague connected to the SAME persona does
    not; and the owner no longer does once disconnected or the persona is
    disabled — dormant, not deleted."""
    owner = await _make_user(db)
    other = await _make_user(db)
    home = await _make_persona(db)
    skill = await _make_skill(db, home, owner_user_id=owner.id)
    await connect(db, owner.id, home.id)
    await connect(db, other.id, home.id)

    assert await _all_views(db, owner.id, skill.id) == [True] * 6
    assert await _all_views(db, other.id, skill.id) == [False] * 6
    assert [p.id for p in await connected_personas_offering(owner.id, skill.id, db)] == [home.id]

    home.enabled = False
    await db.flush()
    assert await _all_views(db, owner.id, skill.id) == [False] * 6
    home.enabled = True
    await db.flush()
    assert await _all_views(db, owner.id, skill.id) == [True] * 6

    await db.execute(delete(UserPersona).where(UserPersona.user_id == owner.id))
    await db.flush()
    assert await _all_views(db, owner.id, skill.id) == [False] * 6
    assert await db.get(Skill, skill.id) is not None


@pytest.mark.asyncio
async def test_unknown_skill_and_unknown_user_are_denied(db):
    persona = await _make_persona(db)
    skill = await _make_skill(db, persona)
    user = await _make_user(db)
    await connect(db, user.id, persona.id)

    assert await _all_views(db, user.id, uuid.uuid4()) == [False] * 6
    assert await _all_views(db, uuid.uuid4(), skill.id) == [False] * 6


# ---------------------------------------------------------------------------
# get_connected_personas / the persona enabled flag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connected_personas_follow_the_connection_and_the_persona_enabled_flag(db):
    """``personas.enabled`` (the group's earlier flag) drops
    the persona from the connected set and every access view, and
    re-enabling brings it back."""
    persona = await _make_persona(db)
    await _make_persona(db)
    skill = await _make_skill(db, persona)
    user = await _make_user(db)

    assert await get_connected_personas(user.id, db) == []

    await connect(db, user.id, persona.id)
    assert [p.id for p in await get_connected_personas(user.id, db)] == [persona.id]
    assert await _all_views(db, user.id, skill.id) == [True] * 6

    await _set_persona_enabled(db, persona, False)
    assert await get_connected_personas(user.id, db) == []
    assert await _all_views(db, user.id, skill.id) == [False] * 6

    await _set_persona_enabled(db, persona, True)
    assert [p.id for p in await get_connected_personas(user.id, db)] == [persona.id]
    assert await _all_views(db, user.id, skill.id) == [True] * 6


@pytest.mark.asyncio
async def test_offers_are_listed_once_per_offering_persona_in_persona_order(db):
    first = await _make_persona(db)
    second = await _make_persona(db)
    # One transaction shares one now(): make the persona order explicit.
    first.created_at = datetime.now(UTC) - timedelta(hours=1)
    await db.flush()
    shared = await _make_skill(db, first, name_prefix="a")
    await offer_skill(db, second.id, shared.id)
    only_second = await _make_skill(db, second, name_prefix="b")
    user = await _make_user(db)
    await connect(db, user.id, second.id)
    await connect(db, user.id, first.id)

    offers = [(s.id, p.id) for s, p in await get_accessible_offers(user.id, db)]
    assert offers == [
        (shared.id, first.id),
        (shared.id, second.id),
        (only_second.id, second.id),
    ]
    assert [s.id for s in await get_accessible_skills(user.id, db)] == [shared.id, only_second.id]
    assert [p.id for p in await connected_personas_offering(user.id, shared.id, db)] == [
        first.id,
        second.id,
    ]


# ---------------------------------------------------------------------------
# check_skills_dispatchable_batch — equivalence with the per-skill path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_matches_per_skill_over_the_full_matrix(db):
    """connected {yes, no} × offered {yes, no} × skill enabled {yes, no} ×
    persona enabled {yes, no} × skill kind {shared, the caller's personal,
    another user's personal} = 48 skills, plus
    an unknown id — the batch must answer exactly like the per-skill path,
    and both outcomes must occur."""
    user = await _make_user(db)
    other_user = await _make_user(db)
    expected: dict[uuid.UUID, bool] = {}
    for connected in (True, False):
        for offered in (True, False):
            for skill_enabled in (True, False):
                for persona_enabled in (True, False):
                    for owner in (None, "self", "other"):
                        owner_id = {None: None, "self": user.id, "other": other_user.id}[owner]
                        persona = await _make_persona(db, enabled=persona_enabled)
                        skill = await _make_skill(
                            db,
                            persona,
                            offered=offered,
                            enabled=skill_enabled,
                            owner_user_id=owner_id,
                        )
                        if connected:
                            await connect(db, user.id, persona.id)
                        expected[skill.id] = await check_skill_dispatchable(user.id, skill.id, db)
                        assert expected[skill.id] == (
                            connected
                            and (offered or owner == "self")
                            and skill_enabled
                            and persona_enabled
                            and owner != "other"
                        )
    unknown = uuid.uuid4()
    expected[unknown] = False

    assert len(expected) == 49
    assert await check_skills_dispatchable_batch(user.id, expected.keys(), db) == expected
    assert True in expected.values() and False in expected.values()


@pytest.mark.asyncio
async def test_batch_empty_and_duplicate_ids(db):
    user = await _make_user(db)
    assert await check_skills_dispatchable_batch(user.id, [], db) == {}
    unknown = uuid.uuid4()
    assert await check_skills_dispatchable_batch(user.id, [unknown, unknown], db) == {
        unknown: False
    }
