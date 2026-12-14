"""User <-> persona connections at the SERVICE level: ``backend.services.user_personas`` plus the
persona read models'
``connected_user_count`` / ``prompt`` and the two CASCADEs.

The HTTP routes (``test_user_personas_api.py``), the Admin Control tools
(``test_user_personas_admin_tools.py``) and the employee union rule
(``test_employee_personas_connected.py``) reuse this file's helpers.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.dev import get_or_create_dev_admin
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.model_settings import ModelListModelEntry
from backend.schemas.personas import PersonaCreate, PersonaPatch
from backend.services.admin_users import delete_user
from backend.services.errors import ConflictError, NotFoundError
from backend.services.personas import (
    create_persona,
    delete_persona,
    get_persona,
    list_personas,
    update_persona,
)
from backend.services.user_personas import (
    connect_user_persona,
    disconnect_user_persona,
    list_user_personas,
)
from backend.tests.fixtures.persona_access import set_persona_models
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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers (shared with the sibling test files)
# ---------------------------------------------------------------------------


async def make_model(db: AsyncSession) -> LlmModel:
    uid = uuid.uuid4()
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uid}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier=f"m-{uid}", display_name="M")
    db.add(model)
    await db.flush()
    return model


async def make_persona(
    db: AsyncSession,
    model: LlmModel,
    *,
    name: str | None = None,
    enabled: bool = True,
    prompt: str = "",
) -> Persona:
    """A persona."""
    uid = uuid.uuid4()
    persona = Persona(
        name=name or f"Persona {uid}",
        prompt=prompt,
        enabled=enabled,
    )
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    return persona


async def make_user(db: AsyncSession, *, is_admin: bool = False) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name=f"User {uid}",
        sso_subject=f"sub-{uid}",
        role="admin" if is_admin else "user",
    )
    db.add(user)
    await db.flush()
    return user


async def connect_rows(db: AsyncSession, user: User, *personas: Persona) -> None:
    """Direct ``user_personas`` rows — for tests that aren't about the
    connect service itself."""
    for p in personas:
        db.add(UserPersona(user_id=user.id, persona_id=p.id))
    await db.flush()


async def _links(db: AsyncSession, **where) -> list[UserPersona]:
    stmt = select(UserPersona)
    for col, value in where.items():
        stmt = stmt.where(getattr(UserPersona, col) == value)
    return list((await db.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# connect / list / disconnect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_then_list_then_disconnect(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    model = await make_model(db)
    finance = await make_persona(db, model, name="Finance")
    legal = await make_persona(db, model, name="Legal", enabled=False)

    conn = await connect_user_persona(make_actor(admin), user.id, legal.id)
    assert (conn.persona_id, conn.name, conn.enabled) == (legal.id, "Legal", False)
    await connect_user_persona(make_actor(admin), user.id, finance.id)

    listed = await list_user_personas(user.id)
    assert [c.name for c in listed] == ["Finance", "Legal"]  # by persona name
    assert all(c.connected_at is not None for c in listed)

    await disconnect_user_persona(make_actor(admin), user.id, finance.id)
    assert [c.persona_id for c in await list_user_personas(user.id)] == [legal.id]


@pytest.mark.asyncio
async def test_connect_is_idempotent(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db))

    first = await connect_user_persona(make_actor(admin), user.id, persona.id)
    second = await connect_user_persona(make_actor(admin), user.id, persona.id)

    assert first == second
    assert len(await _links(db, user_id=user.id)) == 1


@pytest.mark.asyncio
async def test_unknown_user_or_persona_is_not_found(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db))

    with pytest.raises(NotFoundError, match="User not found"):
        await connect_user_persona(make_actor(admin), uuid.uuid4(), persona.id)
    with pytest.raises(NotFoundError, match="Persona not found"):
        await connect_user_persona(make_actor(admin), user.id, uuid.uuid4())
    with pytest.raises(NotFoundError, match="User not found"):
        await list_user_personas(uuid.uuid4())
    with pytest.raises(NotFoundError, match="User not found"):
        await disconnect_user_persona(make_actor(admin), uuid.uuid4(), persona.id)


@pytest.mark.asyncio
async def test_disconnecting_keeps_the_users_personal_skills_dormant_until_reconnected(db):
    """An admin's disconnect must not destroy the
    employee's personal skill taught on that persona — it is kept, unlisted
    and not invocable, and is back unchanged on reconnect."""
    from backend.db.models.configuration import Skill
    from backend.rbac.enforce import check_skill_access
    from backend.tests.fixtures.persona_access import make_personal_skill

    admin = await make_user(db, is_admin=True)
    owner = await make_user(db)
    persona = await make_persona(db, await make_model(db))
    await connect_user_persona(make_actor(admin), owner.id, persona.id)
    skill = await make_personal_skill(db, owner.id, persona.id)
    assert await check_skill_access(owner.id, skill.id, db) is True

    await disconnect_user_persona(make_actor(admin), owner.id, persona.id)

    assert await check_skill_access(owner.id, skill.id, db) is False
    assert await db.get(Skill, skill.id) is not None

    await connect_user_persona(make_actor(admin), owner.id, persona.id)
    assert await check_skill_access(owner.id, skill.id, db) is True


@pytest.mark.asyncio
async def test_disconnect_of_an_unconnected_pair_is_not_found(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db))

    with pytest.raises(NotFoundError, match="not connected"):
        await disconnect_user_persona(make_actor(admin), user.id, persona.id)


# ---------------------------------------------------------------------------
# The dev-bypass seed user — hidden while the bypass is off
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hidden_seed_user_is_refused_409_on_all_three(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    seed = await get_or_create_dev_admin(db)
    admin = await make_user(db, is_admin=True)
    persona = await make_persona(db, await make_model(db))
    await connect_rows(db, seed, persona)  # connected while the bypass was on
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)

    other = await make_persona(db, await make_model(db))
    with pytest.raises(ConflictError, match="seed user is hidden"):
        await connect_user_persona(make_actor(admin), seed.id, other.id)
    with pytest.raises(ConflictError, match="seed user is hidden"):
        await list_user_personas(seed.id)
    with pytest.raises(ConflictError, match="seed user is hidden"):
        await disconnect_user_persona(make_actor(admin), seed.id, persona.id)
    assert [link.persona_id for link in await _links(db, user_id=seed.id)] == [persona.id]


@pytest.mark.asyncio
async def test_seed_user_is_connectable_while_the_bypass_is_on(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    seed = await get_or_create_dev_admin(db)
    persona = await make_persona(db, await make_model(db))

    await connect_user_persona(make_actor(seed), seed.id, persona.id)

    assert [c.persona_id for c in await list_user_personas(seed.id)] == [persona.id]


# ---------------------------------------------------------------------------
# CASCADEs — deletes never refuse because of a connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_persona_disconnects_everyone(db):
    admin = await make_user(db, is_admin=True)
    alice, bob = await make_user(db), await make_user(db)
    model = await make_model(db)
    persona = await make_persona(db, model)
    keep = await make_persona(db, model)
    await connect_rows(db, alice, persona, keep)
    await connect_rows(db, bob, persona)

    await delete_persona(make_actor(admin), persona.id)

    assert await _links(db, persona_id=persona.id) == []
    assert [link.persona_id for link in await _links(db, user_id=alice.id)] == [keep.id]


@pytest.mark.asyncio
async def test_deleting_a_user_drops_their_connections(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    other = await make_user(db)
    persona = await make_persona(db, await make_model(db))
    await connect_rows(db, user, persona)
    await connect_rows(db, other, persona)

    await delete_user(make_actor(admin), user.id)

    assert await _links(db, user_id=user.id) == []
    assert [link.user_id for link in await _links(db, persona_id=persona.id)] == [other.id]


# ---------------------------------------------------------------------------
# Persona read models: connected_user_count, prompt, enabled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connected_user_count_on_list_and_detail(db):
    model = await make_model(db)
    busy = await make_persona(db, model)
    idle = await make_persona(db, model, enabled=False)
    for _ in range(3):
        await connect_rows(db, await make_user(db), busy)

    rows = {p.id: p for p in await list_personas()}
    assert rows[busy.id].connected_user_count == 3
    assert rows[idle.id].connected_user_count == 0
    assert (rows[busy.id].enabled, rows[idle.id].enabled) == (True, False)
    assert (await get_persona(busy.id)).connected_user_count == 3


@pytest.mark.asyncio
async def test_connected_user_count_skips_the_hidden_seed_user(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    seed = await get_or_create_dev_admin(db)
    persona = await make_persona(db, await make_model(db))
    await connect_rows(db, seed, persona)
    await connect_rows(db, await make_user(db), persona)

    assert (await get_persona(persona.id)).connected_user_count == 2
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    assert (await get_persona(persona.id)).connected_user_count == 1
    rows = {p.id: p for p in await list_personas()}
    assert rows[persona.id].connected_user_count == 1


@pytest.mark.asyncio
async def test_persona_prompt_create_update_and_clear(db):
    admin = await make_user(db, is_admin=True)
    model = await make_model(db)

    created = await create_persona(
        make_actor(admin),
        PersonaCreate(
            name=f"Prompted {uuid.uuid4()}",
            models=[ModelListModelEntry(model_id=model.id)],
            prompt="Be Ada.",
        ),
    )
    assert created.prompt == "Be Ada."
    listed = {p.id: p for p in await list_personas()}
    assert listed[created.id].prompt == "Be Ada."

    updated = await update_persona(make_actor(admin), created.id, PersonaPatch(prompt="Be Bo."))
    assert updated.prompt == "Be Bo."
    untouched = await update_persona(make_actor(admin), created.id, PersonaPatch(description="d"))
    assert untouched.prompt == "Be Bo."
    cleared = await update_persona(make_actor(admin), created.id, PersonaPatch(prompt=None))
    assert cleared.prompt == ""

    default = await create_persona(
        make_actor(admin),
        PersonaCreate(
            name=f"Plain {uuid.uuid4()}", models=[ModelListModelEntry(model_id=model.id)]
        ),
    )
    assert default.prompt == ""


# ---------------------------------------------------------------------------
# Audit rows (committed data — write_admin_action opens its own session)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_and_disconnect_write_audit_rows_and_a_no_op_writes_none(session_factory):
    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        user = await make_user(s)
        persona = await make_persona(s, await make_model(s), name=f"Audited {uuid.uuid4()}")
        await s.commit()

    before = asyncio.all_tasks()
    await connect_user_persona(make_actor(admin), user.id, persona.id)
    await connect_user_persona(make_actor(admin), user.id, persona.id)  # no-op
    await disconnect_user_persona(make_actor(admin), user.id, persona.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
            .scalars()
            .all()
        )
    # Fire-and-forget writes — their insert order isn't guaranteed, so key
    # by type; exactly one of each proves the no-op connect wrote nothing.
    by_type = {r.action_type: r for r in rows}
    assert len(rows) == 2
    assert set(by_type) == {
        AdminActionType.USER_PERSONA_CONNECTED.value,
        AdminActionType.USER_PERSONA_DISCONNECTED.value,
    }
    assert by_type[AdminActionType.USER_PERSONA_CONNECTED.value].confirmed_payload == {
        "user_id": str(user.id),
        "email": user.email,
        "persona_id": str(persona.id),
        "persona_name": persona.name,
    }
    assert by_type[AdminActionType.USER_PERSONA_DISCONNECTED.value].tables_written == [
        "user_personas"
    ]


# ---------------------------------------------------------------------------
# Races — committed data, real sessions
# ---------------------------------------------------------------------------


async def _committed_world(session_factory):
    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        user = await make_user(s)
        persona = await make_persona(s, await make_model(s), name=f"Race {uuid.uuid4()}")
        await s.commit()
    return admin, user, persona


async def _audit_types(session_factory, admin_id) -> list[str]:
    async with session_factory() as s:
        rows = await s.execute(
            select(AdminAction.action_type).where(AdminAction.admin_user_id == admin_id)
        )
        return sorted(rows.scalars().all())


async def _committed_links(session_factory, user_id) -> list[UserPersona]:
    async with session_factory() as s:
        rows = await s.execute(select(UserPersona).where(UserPersona.user_id == user_id))
        return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_two_simultaneous_connects_make_one_row_and_one_audit_row(
    session_factory, monkeypatch
):
    """Both callers get past the idempotent pre-check (forced: its first
    call in each task returns no connection), both INSERT; the loser hits
    the UNIQUE constraint and reads back the winner's row instead of
    failing. One row, one audit row, both callers get the connection."""
    from backend.services import user_personas as svc

    admin, user, persona = await _committed_world(session_factory)
    real_connections = svc._connections
    forced: set[int] = set()

    async def _pre_check_misses_once(db, uid, pid=None):
        task_id = id(asyncio.current_task())
        if pid is not None and task_id not in forced:
            forced.add(task_id)
            return []
        return await real_connections(db, uid, pid)

    monkeypatch.setattr(svc, "_connections", _pre_check_misses_once)

    before = asyncio.all_tasks()
    results = await asyncio.gather(
        connect_user_persona(make_actor(admin), user.id, persona.id),
        connect_user_persona(make_actor(admin), user.id, persona.id),
    )
    await asyncio.gather(*(asyncio.all_tasks() - before - {asyncio.current_task()}))

    assert len(forced) == 2, "both callers must have been forced past the pre-check"
    assert results[0] == results[1]
    assert results[0].persona_id == persona.id
    assert len(await _committed_links(session_factory, user.id)) == 1
    assert await _audit_types(session_factory, admin.id) == [
        AdminActionType.USER_PERSONA_CONNECTED.value
    ]


@pytest.mark.asyncio
async def test_persona_deleted_between_check_and_insert_is_not_found(session_factory, monkeypatch):
    """The persona exists at the service's own check, is deleted by another
    session before the INSERT, and the FK violation surfaces as a clean
    NotFoundError — no row, no audit row."""
    from backend.services import user_personas as svc

    admin, user, persona = await _committed_world(session_factory)
    real_connections = svc._connections

    async def _delete_persona_then_miss(db, uid, pid=None):
        if pid is not None:
            async with session_factory() as other:
                await other.delete(await other.get(Persona, persona.id))
                await other.commit()
            return []
        return await real_connections(db, uid, pid)

    monkeypatch.setattr(svc, "_connections", _delete_persona_then_miss)

    before = asyncio.all_tasks()
    with pytest.raises(NotFoundError, match="User or persona not found"):
        await connect_user_persona(make_actor(admin), user.id, persona.id)
    await asyncio.gather(*(asyncio.all_tasks() - before - {asyncio.current_task()}))

    assert await _committed_links(session_factory, user.id) == []
    assert await _audit_types(session_factory, admin.id) == []


@pytest.mark.asyncio
async def test_disconnect_after_the_row_is_gone_is_404_with_no_audit_row(session_factory):
    """A disconnect whose row was already removed (here by the
    persona's own CASCADE delete) deletes nothing, so it is a 404 and
    writes no ``user_persona_disconnected`` audit row."""
    admin, user, persona = await _committed_world(session_factory)
    async with session_factory() as s:
        s.add(UserPersona(user_id=user.id, persona_id=persona.id))
        await s.commit()
    async with session_factory() as s:
        await s.delete(await s.get(Persona, persona.id))
        await s.commit()

    before = asyncio.all_tasks()
    with pytest.raises(NotFoundError, match="not connected"):
        await disconnect_user_persona(make_actor(admin), user.id, persona.id)
    await asyncio.gather(*(asyncio.all_tasks() - before - {asyncio.current_task()}))

    assert await _audit_types(session_factory, admin.id) == []
