"""Personal skills and the admin / ownership boundaries.

A personal skill is ``skills.owner_user_id`` + ``skills.owner_persona_id``
(its home persona); both FKs CASCADE. Covers:

- deleting the owner deletes their personal skills (not the shared ones);
- no admin response ever names a personal skill (across
  every admin GET that can mention a skill), with a security profile whose
  warnings are the positive control that they were computed.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services.admin_users import delete_user
from backend.tests.fixtures.persona_access import (
    connect,
    make_personal_skill,
    offer_skill,
    set_persona_models,
)
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    return model


async def _user(db: AsyncSession, *, role: str = "user") -> User:
    uid = uuid.uuid4()
    user = User(email=f"u-{uid}@test.local", display_name="U", sso_subject=f"sub-{uid}", role=role)
    db.add(user)
    await db.flush()
    return user


@pytest.mark.asyncio
async def test_deleting_the_owner_removes_their_personal_skills_only(db):
    model = await _model(db)
    admin = await _user(db, role="admin")
    owner = await _user(db)
    home = Persona(name=f"Home {uuid.uuid4().hex[:6]}")
    db.add(home)
    await db.flush()
    await set_persona_models(db, home.id, model.id)
    await connect(db, owner.id, home.id)
    server = McpServer(display_name=f"S {uuid.uuid4().hex[:8]}", base_url="https://x/mcp")
    db.add(server)
    await db.flush()
    personal = await make_personal_skill(db, owner.id, home.id)
    shared = Skill(name=f"s-{uuid.uuid4()}", display_name="Shared")
    db.add(shared)
    await db.flush()
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server.id, mcp_tool="t"))
    await offer_skill(db, home.id, shared.id)
    personal_id, shared_id, home_id = personal.id, shared.id, home.id

    await delete_user(make_actor(admin), owner.id)

    assert (
        await db.execute(select(Skill.id).where(Skill.id == personal_id))
    ).scalar_one_or_none() is None
    assert (
        await db.execute(select(Skill.id).where(Skill.id == shared_id))
    ).scalar_one_or_none() == shared_id
    # The home persona is untouched.
    assert await db.get(Persona, home_id, populate_existing=True) is not None


def _admin_app(admin: User):
    app = create_app()

    async def _override():
        return make_actor(admin)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


@pytest.mark.asyncio
async def test_no_admin_response_names_a_personal_skill(db):
    """An employee with a personal skill and
    a profile in server whitelist mode that denies the tool both skills
    declare. Every admin GET that can mention a skill — skills, personas,
    attach candidates, users, the user's persona connections, profile
    warnings, profiles — must never carry the personal skill's display name,
    slug or id. The profile's own warnings are the positive control that the
    warnings were computed."""
    model = await _model(db)
    admin = await _user(db, role="admin")
    owner = await _user(db)
    server = McpServer(display_name=f"S {uuid.uuid4().hex[:8]}", base_url="https://x/mcp")
    db.add(server)
    await db.flush()
    shared = Persona(name=f"Shared {uuid.uuid4().hex[:6]}")
    db.add(shared)
    await db.flush()
    await set_persona_models(db, shared.id, model.id)
    shared_skill = Skill(name=f"shared-{uuid.uuid4()}", display_name="Shared Lookup")
    db.add(shared_skill)
    await db.flush()
    personal = await make_personal_skill(
        db,
        owner.id,
        shared.id,
        name=f"p-{owner.id.hex[:8]}-secret",
        display_name="Secret Payroll Lookup",
    )
    for s in (shared_skill, personal):
        db.add(SkillTool(skill_id=s.id, mcp_server_id=server.id, mcp_tool="lookup"))
    await offer_skill(db, shared.id, shared_skill.id)
    await connect(db, owner.id, shared.id)
    profile = await assign_profile(
        db, owner.id, restrict_servers=True, tools={(server.id, "lookup"): "deny"}
    )

    urls = [
        "/api/admin/skills",
        f"/api/admin/skills/{personal.id}",
        "/api/admin/personas",
        f"/api/admin/personas/{shared.id}",
        f"/api/admin/personas/{shared.id}/attachable-skills",
        "/api/admin/users",
        f"/api/admin/users/{owner.id}",
        f"/api/admin/users/{owner.id}/personas",
        f"/api/admin/users/{owner.id}/profile-warnings",
        "/api/admin/security-profiles",
        f"/api/admin/security-profiles/{profile.id}",
    ]
    app = _admin_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bodies = {url: await client.get(url) for url in urls}

    assert bodies[f"/api/admin/skills/{personal.id}"].status_code == 404
    for url, resp in bodies.items():
        text = resp.text
        for secret in ("Secret Payroll Lookup", personal.name, str(personal.id)):
            assert secret not in text, f"{url} leaks the personal skill ({secret!r})"
    warnings = bodies[f"/api/admin/users/{owner.id}/profile-warnings"].json()
    assert sorted(w["kind"] for w in warnings) == ["allow_list_empty", "unresolvable_deny"]
