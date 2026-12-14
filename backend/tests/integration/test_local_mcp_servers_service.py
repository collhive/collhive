"""Integration tests for the local MCP Servers service layer.

Complements ``test_local_mcp_server_crud.py`` (REST-level, unchanged) by
exercising ``backend.services.local_mcp_servers`` directly — the dual-table
create atomicity, update, delete + delete-guard, and the
``audit_admin_actions`` rows (``LOCAL_SERVER_CREATED``/``UPDATED``/
``DELETED``), calling the service functions with no HTTP layer involved.
Mirrors the shape of the native ``mcp_servers`` service's own direct-service
tests (there isn't a dedicated ``test_mcp_servers_service.py`` in this repo,
so this follows ``test_mcp_servers_admin_tools.py``'s fixture conventions
instead, minus the tool-wrapper/confirm-gate layer).
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    McpServerKind,
    OauthEventType,
)
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction, AuditOauthEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.local_mcp_servers import LocalMcpServerCreate, LocalMcpServerPatch
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.local_mcp_servers import (
    create_local_mcp_server,
    delete_local_mcp_server,
    get_local_mcp_server,
    list_local_mcp_servers,
    update_local_mcp_server,
)
from backend.tests.fixtures.persona_access import make_home_persona, own_skill
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_MANIFEST = {
    "tools": [
        {
            "name": "my_tool",
            "description": "A test tool",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ]
}


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
# ---------------------------------------------------------------------------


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
# Session factory for committed reads/writes (audit-row assertions need the
# admin user + written rows visible to write_admin_action's OWN session —
# see the module docstring / _make_committed_admin_user below).
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
    """A committed admin user — required for audit-row assertions.

    ``write_admin_action`` (``backend/telemetry/writer.py``) schedules its
    insert on a FRESH engine/session, not the caller's transactional
    session (see ``conftest.py``'s ``patch_writer_session`` — it patches
    ``writer_module.AsyncSessionLocal`` to a genuinely separate connection,
    unlike the app-routed ``_AppSessionFactory`` passthrough). An
    uncommitted (flush-only) admin user is invisible to that connection and
    the FK insert never lands — tests asserting on ``audit_admin_actions``
    rows must use a real committed user + committed writes, mirroring
    ``test_mcp_servers_admin_tools.py``.
    """
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _drain_background_tasks() -> None:
    """``write_admin_action`` schedules a fire-and-forget ``asyncio.create_task``
    on its own DB session — await pending tasks before asserting on the row."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _create_body(display_name: str | None = None) -> LocalMcpServerCreate:
    return LocalMcpServerCreate(
        display_name=display_name or f"My Local Server {uuid.uuid4().hex[:8]}",
        command="node",
        args=["server.js"],
        env={"FOO": "bar"},
        declared_manifest=_MANIFEST,
        enabled=True,
    )


async def _admin_action_rows(
    db: AsyncSession, admin_id: uuid.UUID, action_type: AdminActionType
) -> list[AdminAction]:
    result = await db.execute(
        select(AdminAction).where(
            AdminAction.admin_user_id == admin_id,
            AdminAction.action_type == action_type.value,
        )
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# create_local_mcp_server: dual-table write in one transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_writes_both_rows_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    body = _create_body()

    response = await create_local_mcp_server(admin, body)
    await _drain_background_tasks()

    assert response.display_name == body.display_name
    assert response.command == "node"
    assert response.args == ["server.js"]
    assert response.env == {"FOO": "bar"}
    assert response.declared_manifest == _MANIFEST
    assert response.enabled is True

    async with session_factory() as s:
        server = (
            await s.execute(select(McpServer).where(McpServer.display_name == body.display_name))
        ).scalar_one_or_none()
        assert server is not None
        assert server.kind == McpServerKind.LOCAL
        assert server.base_url is None
        assert server.capability_manifest == _MANIFEST

        local = await s.get(LocalMcpServer, server.id)
        assert local is not None
        assert local.command == "node"
        assert local.declared_manifest == _MANIFEST

        action_rows = await _admin_action_rows(s, admin.id, AdminActionType.LOCAL_SERVER_CREATED)
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["mcp_server_id"] == str(server.id)
        assert action_rows[0].confirmed_payload["local_server_id"] == str(local.id)
        assert action_rows[0].status == "confirmed"
        assert action_rows[0].tables_written == ["mcp_servers", "local_mcp_servers"]


@pytest.mark.asyncio
async def test_create_duplicate_display_name_raises_conflict_error(db):
    """Display names are unique across every tool source, ignoring letter case
    ."""
    admin = await _make_admin_user(db)
    body = _create_body(display_name=f"Dup {uuid.uuid4().hex[:8]}")

    await create_local_mcp_server(admin, body)

    with pytest.raises(ConflictError, match="A tool source with that name already exists."):
        await create_local_mcp_server(admin, _create_body(display_name=body.display_name.upper()))


def test_create_refuses_a_name_field():
    """No ignored transition field: a stray ``name`` is a validation error (422)."""
    with pytest.raises(PydanticValidationError):
        LocalMcpServerCreate.model_validate(
            {"name": "slug", "display_name": "X", "command": "node", "declared_manifest": {}}
        )


@pytest.mark.asyncio
async def test_create_blank_command_raises_validation_error(db):
    admin = await _make_admin_user(db)
    body = _create_body()
    body.command = "   "

    with pytest.raises(ValidationError):
        await create_local_mcp_server(admin, body)


# ---------------------------------------------------------------------------
# get_local_mcp_server / list_local_mcp_servers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await get_local_mcp_server(uuid.uuid4())


@pytest.mark.asyncio
async def test_list_returns_created_server(db):
    admin = await _make_admin_user(db)
    body = _create_body()
    created = await create_local_mcp_server(admin, body)

    listed = await list_local_mcp_servers()
    ids = {s.id for s in listed}
    assert created.id in ids


# ---------------------------------------------------------------------------
# update_local_mcp_server
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_applies_fields_syncs_manifest_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)

    created = await create_local_mcp_server(admin, _create_body())
    await _drain_background_tasks()

    new_manifest = {"tools": [{"name": "new_tool", "description": "updated"}]}
    updated = await update_local_mcp_server(
        admin,
        created.id,
        LocalMcpServerPatch(display_name="Updated Name", declared_manifest=new_manifest),
    )
    await _drain_background_tasks()

    assert updated.display_name == "Updated Name"
    assert updated.declared_manifest == new_manifest

    async with session_factory() as s:
        server = await s.get(McpServer, created.mcp_server_id)
        assert server.capability_manifest == new_manifest
        assert server.display_name == "Updated Name"

        action_rows = await _admin_action_rows(s, admin.id, AdminActionType.LOCAL_SERVER_UPDATED)
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["local_server_id"] == str(created.id)


@pytest.mark.asyncio
async def test_update_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await update_local_mcp_server(admin, uuid.uuid4(), LocalMcpServerPatch(display_name="x"))


@pytest.mark.asyncio
async def test_update_blank_command_raises_validation_error(db):
    admin = await _make_admin_user(db)
    created = await create_local_mcp_server(admin, _create_body())

    with pytest.raises(ValidationError):
        await update_local_mcp_server(admin, created.id, LocalMcpServerPatch(command="   "))


@pytest.mark.asyncio
async def test_update_backfills_mutating_null_skills(db):
    admin = await _make_admin_user(db)
    created = await create_local_mcp_server(admin, _create_body())
    server_id = created.mcp_server_id

    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()

    null_skill = Skill(
        name=f"sk-null-{uuid.uuid4()}",
        display_name="Null Skill",
        enabled=True,
    )
    db.add(null_skill)
    await db.flush()
    null_tool = SkillTool(
        skill_id=null_skill.id, mcp_server_id=server_id, mcp_tool="read-thing", mutating=None
    )
    db.add(null_tool)
    await db.flush()

    new_manifest = {"tools": [{"name": "read-thing", "annotations": {"readOnlyHint": True}}]}
    await update_local_mcp_server(
        admin, created.id, LocalMcpServerPatch(declared_manifest=new_manifest)
    )

    await db.refresh(null_tool)
    assert null_tool.mutating is False


# ---------------------------------------------------------------------------
# delete_local_mcp_server + delete-guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_removes_both_rows_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)

    created = await create_local_mcp_server(admin, _create_body())
    await _drain_background_tasks()

    await delete_local_mcp_server(admin, created.id)
    await _drain_background_tasks()

    async with session_factory() as s:
        assert await s.get(McpServer, created.mcp_server_id) is None
        assert await s.get(LocalMcpServer, created.id) is None

        action_rows = await _admin_action_rows(s, admin.id, AdminActionType.LOCAL_SERVER_DELETED)
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["deleted_local_server_id"] == str(created.id)


@pytest.mark.asyncio
async def test_delete_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await delete_local_mcp_server(admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_delete_with_oauth_consent_history_succeeds(session_factory):
    """A local server an employee ever consented to must still
    be deletable — see the identical test on the native-server service for
    the full 500-before/204-after rationale."""
    admin = await _make_committed_admin_user(session_factory)
    created = await create_local_mcp_server(admin, _create_body())
    await _drain_background_tasks()
    server_id, server_name = created.mcp_server_id, created.display_name

    async with session_factory() as s:
        s.add(
            AuditOauthEvent(
                user_id=admin.id,
                mcp_server_id=server_id,
                mcp_server_name=server_name,
                event_type=OauthEventType.CONSENT_INITIAL,
            )
        )
        await s.commit()

    await delete_local_mcp_server(admin, created.id)

    async with session_factory() as s:
        assert await s.get(McpServer, server_id) is None
        assert await s.get(LocalMcpServer, created.id) is None

        event = (
            await s.execute(
                select(AuditOauthEvent).where(AuditOauthEvent.mcp_server_name == server_name)
            )
        ).scalar_one()
        assert event.mcp_server_id is None
        assert event.mcp_server_name == server_name


@pytest.mark.asyncio
async def test_delete_blocked_by_referencing_skill_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    created = await create_local_mcp_server(admin, _create_body())
    server_id = created.mcp_server_id

    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    skill = Skill(
        name=f"sk-{uuid.uuid4()}",
        display_name="Skill",
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="my_tool"))
    await db.flush()

    with pytest.raises(ConflictError):
        await delete_local_mcp_server(admin, created.id)

    # Nothing deleted.
    assert await db.get(McpServer, server_id) is not None
    assert await db.get(LocalMcpServer, created.id) is not None


async def _make_owner_user(db: AsyncSession) -> User:
    """A plain, non-admin user — the owner of a PERSONAL skill in a test."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"owner-{uid}@test.local",
        display_name="Owner",
        sso_subject=f"sub-owner-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_home_persona_and_owner(db: AsyncSession) -> tuple[Persona, User]:
    """A persona the owner is connected to: the home of their PERSONAL skills
    ."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    owner = await _make_owner_user(db)
    persona = await make_home_persona(db, owner.id, model_id=model.id)
    return persona, owner


async def _assert_tool_less_and_offered(db: AsyncSession, skill_id, persona_id) -> None:
    """The personal skill still exists, declares no tool, and is still
    still on its home persona."""
    assert await db.get(Skill, skill_id) is not None
    tools = await db.execute(select(SkillTool).where(SkillTool.skill_id == skill_id))
    assert tools.scalars().all() == []
    skill = await db.get(Skill, skill_id)
    assert skill.owner_persona_id == persona_id


@pytest.mark.asyncio
async def test_delete_with_only_personal_skill_leaves_it_tool_less(db):
    """A local server referenced only by a PERSONAL skill deletes cleanly
    — the personal skill is never a blocker
    — and the skill survives tool-less, still on its
    home persona."""
    admin = await _make_admin_user(db)
    created = await create_local_mcp_server(admin, _create_body())
    server_id = created.mcp_server_id
    persona, owner = await _make_home_persona_and_owner(db)

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server_id, mcp_tool="my_tool"))
    await db.flush()
    personal_id = personal.id

    await delete_local_mcp_server(admin, created.id)

    assert await db.get(McpServer, server_id) is None
    assert await db.get(LocalMcpServer, created.id) is None
    await _assert_tool_less_and_offered(db, personal_id, persona.id)


@pytest.mark.asyncio
async def test_delete_with_shared_and_personal_409_names_only_shared(db):
    """A local server referenced by one shared + one personal skill 409s
    naming ONLY the shared skill — the personal skill's slug must never
    appear in the message, and nothing is deleted."""
    admin = await _make_admin_user(db)
    created = await create_local_mcp_server(admin, _create_body())
    server_id = created.mcp_server_id
    persona, owner = await _make_home_persona_and_owner(db)

    shared = Skill(
        name=f"shared-{uuid.uuid4()}",
        display_name="Shared Skill",
        enabled=True,
    )
    db.add(shared)
    await db.flush()
    db.add(SkillTool(skill_id=shared.id, mcp_server_id=server_id, mcp_tool="tool-a"))

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server_id, mcp_tool="tool-b"))
    await db.flush()
    personal_slug = personal.name
    personal_id = personal.id

    with pytest.raises(ConflictError) as excinfo:
        await delete_local_mcp_server(admin, created.id)

    assert shared.name in str(excinfo.value)
    assert personal_slug not in str(excinfo.value)

    # Nothing was touched.
    assert await db.get(McpServer, server_id) is not None
    assert await db.get(LocalMcpServer, created.id) is not None
    assert await db.get(Skill, personal_id) is not None


@pytest.mark.asyncio
async def test_delete_personal_skill_spanning_two_servers_is_trimmed_not_deleted(db):
    """A personal skill declaring tools on local servers A and B survives
    a delete of B with only A's tools left; deleting A too (now its only remaining server) leaves it
    tool-less, not deleted."""
    admin = await _make_admin_user(db)
    created_a = await create_local_mcp_server(admin, _create_body())
    created_b = await create_local_mcp_server(admin, _create_body())
    server_a_id = created_a.mcp_server_id
    server_b_id = created_b.mcp_server_id
    persona, owner = await _make_home_persona_and_owner(db)

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server_a_id, mcp_tool="tool-a"))
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server_b_id, mcp_tool="tool-b"))
    await db.flush()
    personal_id = personal.id

    # Delete B — the skill survives, only its tool-b row goes.
    await delete_local_mcp_server(admin, created_b.id)

    assert await db.get(McpServer, server_b_id) is None
    survivor = await db.get(Skill, personal_id)
    assert survivor is not None
    remaining_tools = (
        (await db.execute(select(SkillTool).where(SkillTool.skill_id == personal_id)))
        .scalars()
        .all()
    )
    assert [t.mcp_server_id for t in remaining_tools] == [server_a_id]

    # Now delete A too — its only remaining server — the skill survives tool-less.
    await delete_local_mcp_server(admin, created_a.id)

    assert await db.get(McpServer, server_a_id) is None
    await _assert_tool_less_and_offered(db, personal_id, persona.id)
