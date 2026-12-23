"""Integration tests for the API-wrappers service layer (read
slice; write/test/discovery slices).

The Admin MCP Assistant gets read-only access to wrappers — the wrapper
*builder* stays UI-only (moving its logic into the service layer did not
widen the tool surface). This exercises ``backend.services.api_wrappers``
directly (no HTTP layer):

  - ``list_wrappers`` / ``get_wrapper`` incl. the ``NotFoundError`` path and
    the secret-safety invariant that a ``WrapperResponse`` never carries
    credential material (``token_injection`` is injection *config*, not a
    raw token). Mirrors ``test_local_mcp_servers_service.py``'s harness.
  - ``create_wrapper`` / ``update_wrapper`` / ``delete_wrapper`` — both rows
    written/patched/cascade-deleted + the WRAPPER_* audit rows; invalid
    transports raise ``ValidationError(422)``.
  - ``test_wrapper_operation`` — dispatch mocked at the service seam
    (patch-where-imported), health row + audit row asserted; an OAuth
    wrapper with no connected token raises ``PreconditionFailedError`` with
    the structured ``not_connected`` detail; an unknown op raises
    ``NotFoundError``.
  - ``discover_wrapper_operations`` request-shape validation (the LLM paths
    are covered end-to-end in ``test_wrapper_discovery.py``).

Audit-row tests use a COMMITTED session (``session_factory``) — see
``test_skills_service.py``'s pattern note.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.admin_agent.wrapper_discovery as wrapper_discovery
from backend.admin_agent.wrapper_discovery import DiscoveredOperation, DiscoveryResult
from backend.api_wrappers.runtime import DispatchResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    McpServerKind,
    OauthEventType,
)
from backend.db.models.api_wrappers import ApiWrapper, ApiWrapperOperationTest
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction, AuditOauthEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.api_wrappers import WrapperCreate, WrapperPatch, WrapperResponse
from backend.services.api_wrappers import (
    create_wrapper,
    delete_wrapper,
    discover_wrapper_operations,
    get_wrapper,
    list_wrappers,
    update_wrapper,
)
from backend.services.api_wrappers import test_wrapper_operation as _run_operation_test
from backend.services.errors import (
    ConflictError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import make_home_persona, own_skill, set_persona_models
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Field names that would signal a credential leak on the read surface.
_SECRET_FIELDS = {"api_key", "secret", "password", "access_token", "refresh_token", "client_secret"}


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


async def _seed_wrapper(db: AsyncSession, *, display_name: str = "Acme API") -> ApiWrapper:
    """Seed a wrapper = an mcp_servers(kind='wrapper') row + an api_wrappers row."""
    server = McpServer(
        display_name=display_name,
        base_url="https://api.example.com",
        kind="wrapper",
        auth_type="oauth",
        capability_manifest={"tools": [{"name": "list-items"}]},
    )
    db.add(server)
    await db.flush()
    wrapper = ApiWrapper(
        mcp_server_id=server.id,
        transport="http",
        base_config={"base_url": "https://api.example.com"},
        token_injection={
            "type": "header",
            "name": "Authorization",
            "value_template": "Bearer {token}",
        },
        operations=[{"name": "list-items"}],
    )
    db.add(wrapper)
    await db.flush()
    return wrapper


@pytest.mark.asyncio
async def test_list_wrappers_returns_seeded(db: AsyncSession):
    await _seed_wrapper(db, display_name="Acme API")
    out = await list_wrappers()
    assert any(w.display_name == "Acme API" for w in out)
    assert all(isinstance(w, WrapperResponse) for w in out)


@pytest.mark.asyncio
async def test_get_wrapper_returns_it(db: AsyncSession):
    wrapper = await _seed_wrapper(db, display_name="Beta API")
    got = await get_wrapper(wrapper.id)
    assert isinstance(got, WrapperResponse)
    assert got.id == wrapper.id
    assert got.display_name == "Beta API"
    # token_injection is config, and it IS surfaced (it's not a secret).
    assert got.token_injection == {
        "type": "header",
        "name": "Authorization",
        "value_template": "Bearer {token}",
    }


@pytest.mark.asyncio
async def test_get_wrapper_unknown_id_raises_not_found(db: AsyncSession):
    with pytest.raises(NotFoundError):
        await get_wrapper(uuid.uuid4())


@pytest.mark.asyncio
async def test_wrapper_response_carries_no_credential_field(db: AsyncSession):
    # Schema-level: the response type has no raw-credential field at all.
    assert _SECRET_FIELDS.isdisjoint(WrapperResponse.model_fields.keys())
    # Instance-level: nothing serialized out is a raw secret.
    wrapper = await _seed_wrapper(db)
    got = await get_wrapper(wrapper.id)
    dumped = got.model_dump()
    assert _SECRET_FIELDS.isdisjoint(dumped.keys())


# ---------------------------------------------------------------------------
# Write slice — committed fixtures for audit-row assertions
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _drain(before) -> None:
    """Await the fire-and-forget write_admin_action task(s) spawned since *before*."""
    await asyncio.gather(*(asyncio.all_tasks() - before))


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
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


async def _make_committed_wrapper(
    session_factory: async_sessionmaker,
    *,
    auth_type: str | None = None,
    operations: list[dict] | None = None,
) -> tuple[McpServer, ApiWrapper]:
    if operations is None:
        operations = [{"name": "list-items", "method": "GET", "path": "/items"}]
    async with session_factory() as s:
        server = McpServer(
            display_name=f"Committed Wrapper Server {uuid.uuid4().hex[:8]}",
            base_url="https://api.example.com",
            kind="wrapper",
            auth_type=auth_type,
            capability_manifest={"tools": [{"name": o["name"]} for o in operations]},
        )
        s.add(server)
        await s.flush()
        wrapper = ApiWrapper(
            mcp_server_id=server.id,
            transport="http",
            base_config={"base_url": "https://api.example.com"},
            token_injection={
                "type": "header",
                "name": "Authorization",
                "value_template": "Bearer {token}",
            },
            operations=operations,
        )
        s.add(wrapper)
        await s.commit()
        await s.refresh(server)
        await s.refresh(wrapper)
        return server, wrapper


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


# ---------------------------------------------------------------------------
# create_wrapper()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_wrapper_persists_both_rows_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    body = WrapperCreate(
        display_name=f"Acme API {uuid.uuid4().hex[:8]}",
        transport="http",
        base_config={"base_url": "https://api.acme.example"},
        token_injection={"type": "header", "name": "Authorization", "value_template": "B {token}"},
        operations=[{"name": "list-items", "method": "GET", "path": "/items"}],
    )

    before = asyncio.all_tasks()
    result = await create_wrapper(admin, body)
    await _drain(before)

    assert result.display_name == body.display_name
    assert result.transport == "http"
    assert result.operations[0]["name"] == "list-items"

    async with session_factory() as s:
        wrapper = await s.get(ApiWrapper, result.id)
        assert wrapper is not None
        server = await s.get(McpServer, result.mcp_server_id)
        assert server is not None
        assert server.kind == "wrapper"
        # Manifest synthesised from the operations.
        assert server.capability_manifest["tools"][0]["name"] == "list-items"

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.WRAPPER_CREATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a WRAPPER_CREATED audit row"
        assert audit_row.confirmed_payload["wrapper_id"] == str(result.id)
        assert audit_row.confirmed_payload["mcp_server_id"] == str(result.mcp_server_id)
        assert audit_row.tables_written == ["mcp_servers", "api_wrappers"]


@pytest.mark.asyncio
async def test_create_wrapper_invalid_transport_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    body = WrapperCreate(
        display_name="Bad",
        transport="carrier_pigeon",
        base_config={},
        token_injection={},
    )

    with pytest.raises(ValidationError) as excinfo:
        await create_wrapper(admin, body)
    assert excinfo.value.status_code == 422


# ---------------------------------------------------------------------------
# update_wrapper()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_wrapper_persists_changes_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server, wrapper = await _make_committed_wrapper(session_factory)

    new_ops = [{"name": "get-item", "method": "GET", "path": "/items/{id}"}]
    before = asyncio.all_tasks()
    result = await update_wrapper(
        admin, wrapper.id, WrapperPatch(display_name="Renamed API", operations=new_ops)
    )
    await _drain(before)

    assert result.display_name == "Renamed API"
    assert result.operations == new_ops

    async with session_factory() as s:
        persisted_server = await s.get(McpServer, server.id)
        assert persisted_server.display_name == "Renamed API"
        # Manifest re-synthesised + refresh stamped on an operations change.
        assert persisted_server.capability_manifest["tools"][0]["name"] == "get-item"
        assert persisted_server.manifest_refreshed_at is not None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.WRAPPER_UPDATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a WRAPPER_UPDATED audit row"
        # The row also carries the effective auth settings and how many employee
        # credentials the save removed (none here: nothing about the auth changed).
        assert audit_row.confirmed_payload == {
            "wrapper_id": str(wrapper.id),
            "auth_type": persisted_server.auth_type,
            "credential_scope": "shared",
            "tokens_invalidated": 0,
        }
        assert audit_row.tables_written == ["mcp_servers", "api_wrappers"]


@pytest.mark.asyncio
async def test_update_wrapper_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await update_wrapper(admin, uuid.uuid4(), WrapperPatch(display_name="X"))


@pytest.mark.asyncio
async def test_update_wrapper_invalid_transport_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    wrapper = await _seed_wrapper(db)

    with pytest.raises(ValidationError) as excinfo:
        await update_wrapper(admin, wrapper.id, WrapperPatch(transport="smoke_signals"))
    assert excinfo.value.status_code == 422


# ---------------------------------------------------------------------------
# delete_wrapper()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_wrapper_removes_server_and_wrapper_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server, wrapper = await _make_committed_wrapper(session_factory)

    before = asyncio.all_tasks()
    await delete_wrapper(admin, wrapper.id)
    await _drain(before)

    async with session_factory() as s:
        assert await s.get(McpServer, server.id) is None
        assert await s.get(ApiWrapper, wrapper.id) is None  # FK ON DELETE CASCADE

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.WRAPPER_DELETED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a WRAPPER_DELETED audit row"
        assert audit_row.confirmed_payload == {
            "deleted_wrapper_id": str(wrapper.id),
            "deleted_server_id": str(server.id),
        }
        assert audit_row.tables_written == ["mcp_servers", "api_wrappers"]


@pytest.mark.asyncio
async def test_delete_wrapper_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await delete_wrapper(admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_delete_wrapper_with_oauth_consent_history_succeeds(session_factory):
    """A wrapper's server an employee ever consented to must
    still be deletable — see the identical test on the native-server
    service for the full 500-before/204-after rationale. Very reachable
    for OAuth wrappers specifically, which is why wrapper delete gets its
    own coverage rather than relying on the native-server test alone."""
    admin = await _make_committed_admin_user(session_factory)
    server, wrapper = await _make_committed_wrapper(session_factory)
    server_id, server_name, wrapper_id = server.id, server.display_name, wrapper.id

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

    await delete_wrapper(admin, wrapper_id)

    async with session_factory() as s:
        assert await s.get(McpServer, server_id) is None
        assert await s.get(ApiWrapper, wrapper_id) is None

        event = (
            await s.execute(
                select(AuditOauthEvent).where(AuditOauthEvent.mcp_server_name == server_name)
            )
        ).scalar_one()
        assert event.mcp_server_id is None
        assert event.mcp_server_name == server_name


async def _make_owner_user(db: AsyncSession) -> User:
    """A plain, non-admin user — the owner of a PERSONAL skill (mirrors
    ``test_mcp_servers_service.py``'s helper of the same name)."""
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


@pytest.mark.asyncio
async def test_delete_wrapper_blocked_by_shared_skill_raises_conflict_error(db):
    """A shared (non-personal) skill declaring a tool on the wrapper's
    linked server 409s naming it, instead of the raw
    ``ForeignKeyViolationError`` 500 that used to be reported — mirrors
    ``test_delete_mcp_server_blocked_by_skill_raises_conflict_error``."""
    admin = await _make_admin_user(db)
    wrapper = await _seed_wrapper(db)

    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Blocking Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=wrapper.mcp_server_id, mcp_tool="tool"))
    await db.flush()

    with pytest.raises(ConflictError) as excinfo:
        await delete_wrapper(admin, wrapper.id)

    assert skill.name in str(excinfo.value)
    # Nothing was touched.
    assert await db.get(McpServer, wrapper.mcp_server_id) is not None
    assert await db.get(ApiWrapper, wrapper.id) is not None


async def _make_committed_home_persona_and_owner(
    session_factory: async_sessionmaker,
) -> tuple[Persona, User]:
    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
        s.add(model)
        await s.flush()
        owner_uid = uuid.uuid4()
        await s.flush()
        owner = User(
            email=f"owner-{owner_uid}@test.local",
            display_name="Owner",
            sso_subject=f"sub-owner-{owner_uid}",
            role="user",
        )
        s.add(owner)
        await s.flush()
        persona = Persona(name="Home", enabled=True)
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        s.add(UserPersona(user_id=owner.id, persona_id=persona.id))
        await s.commit()
        await s.refresh(persona)
        await s.refresh(owner)
        return persona, owner


@pytest.mark.asyncio
async def test_delete_wrapper_with_only_personal_skill_leaves_it_tool_less(session_factory):
    """A wrapper whose server is referenced only by a PERSONAL skill
    deletes cleanly — the personal skill is never a blocker (an
    invariant) — and the skill survives tool-less, still
    still on its home persona.

    Uses ``session_factory`` (committed rows, fresh reads), not the
    transactional ``db`` fixture — the cascade delete of the ``api_wrappers``
    row happens purely at the DB (``ON DELETE CASCADE`` on the FK), which
    the ORM's identity map has no visibility into; reading it back on the
    SAME session that performed the delete returns the stale cached object
    instead of ``None`` (mirrors the pre-existing
    ``test_delete_wrapper_removes_server_and_wrapper_and_writes_audit_action``
    test's own reason for using this fixture).
    """
    admin = await _make_committed_admin_user(session_factory)
    server, wrapper = await _make_committed_wrapper(session_factory)
    persona, owner = await _make_committed_home_persona_and_owner(session_factory)

    async with session_factory() as s:
        personal = Skill(
            name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
            display_name="Personal Skill",
            owner_user_id=owner.id,
            owner_persona_id=persona.id,
        )
        s.add(personal)
        await s.flush()
        s.add(SkillTool(skill_id=personal.id, mcp_server_id=server.id, mcp_tool="tool"))
        await s.commit()
        personal_id = personal.id

    before = asyncio.all_tasks()
    await delete_wrapper(admin, wrapper.id)
    await _drain(before)

    async with session_factory() as s:
        assert await s.get(McpServer, server.id) is None
        assert await s.get(ApiWrapper, wrapper.id) is None
        assert await s.get(Skill, personal_id) is not None
        tools = await s.execute(select(SkillTool).where(SkillTool.skill_id == personal_id))
        assert tools.scalars().all() == []
        assert (await s.get(Skill, personal_id)).owner_persona_id == persona.id


@pytest.mark.asyncio
async def test_delete_wrapper_with_shared_and_personal_409_names_only_shared(db):
    """A wrapper server referenced by one shared + one personal skill 409s
    naming ONLY the shared skill — the personal skill's slug must never
    appear in the message, and nothing is deleted (invariant).
    """
    admin = await _make_admin_user(db)
    wrapper = await _seed_wrapper(db)
    persona, owner = await _make_home_persona_and_owner(db)

    shared = Skill(
        name=f"shared-{uuid.uuid4()}",
        display_name="Shared Skill",
    )
    db.add(shared)
    await db.flush()
    db.add(SkillTool(skill_id=shared.id, mcp_server_id=wrapper.mcp_server_id, mcp_tool="tool-a"))

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=wrapper.mcp_server_id, mcp_tool="tool-b"))
    await db.flush()
    personal_slug = personal.name
    personal_id = personal.id

    with pytest.raises(ConflictError) as excinfo:
        await delete_wrapper(admin, wrapper.id)

    assert shared.name in str(excinfo.value)
    assert personal_slug not in str(excinfo.value)

    # Nothing was touched.
    assert await db.get(McpServer, wrapper.mcp_server_id) is not None
    assert await db.get(ApiWrapper, wrapper.id) is not None
    assert await db.get(Skill, personal_id) is not None


async def _make_native_server(db: AsyncSession) -> McpServer:
    """A plain, non-wrapper server — the "other server" a personal skill's
    tool can also live on."""
    server = McpServer(
        display_name=f"Native Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind=McpServerKind.NATIVE_MCP,
    )
    db.add(server)
    await db.flush()
    return server


@pytest.mark.asyncio
async def test_delete_wrapper_personal_skill_spanning_two_servers_is_trimmed_not_deleted(db):
    """A personal skill declaring tools on the wrapper's OWN server and a
    second, unrelated ``native_mcp`` server survives deleting the wrapper
    — only its ``skill_tools`` row on the wrapper's server is trimmed; the
    skill keeps its tool on the other server. Ports
    ``test_mcp_servers_service.py``'s
    ``test_delete_mcp_server_personal_skill_spanning_two_servers_is_trimmed_not_deleted``
    onto the ``delete_wrapper`` path — the helper's TRIM half (as opposed
    to the only-server case, already covered by
    ``test_delete_wrapper_with_only_personal_skill_leaves_it_tool_less``) was
    previously exercised only through ``delete_mcp_server``, never through
    ``delete_wrapper``."""
    admin = await _make_admin_user(db)
    wrapper = await _seed_wrapper(db)
    other_server = await _make_native_server(db)
    persona, owner = await _make_home_persona_and_owner(db)

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(
        SkillTool(
            skill_id=personal.id, mcp_server_id=wrapper.mcp_server_id, mcp_tool="tool-wrapper"
        )
    )
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=other_server.id, mcp_tool="tool-other"))
    await db.flush()
    personal_id = personal.id
    wrapper_server_id = wrapper.mcp_server_id
    wrapper_id = wrapper.id

    await delete_wrapper(admin, wrapper_id)

    assert await db.get(McpServer, wrapper_server_id) is None
    # The api_wrappers cascade fires at the DB (ON DELETE CASCADE), invisible
    # to the identity map — a fresh select(), not db.get() (see
    # test_delete_wrapper_with_only_personal_skill_deletes_cleanly's own note).
    gone_wrapper = (
        await db.execute(select(ApiWrapper).where(ApiWrapper.id == wrapper_id))
    ).scalar_one_or_none()
    assert gone_wrapper is None

    survivor = await db.get(Skill, personal_id)
    assert survivor is not None
    remaining_tools = (
        (await db.execute(select(SkillTool).where(SkillTool.skill_id == personal_id)))
        .scalars()
        .all()
    )
    assert [t.mcp_server_id for t in remaining_tools] == [other_server.id]


# ---------------------------------------------------------------------------
# test_wrapper_operation()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_wrapper_operation_records_health_row_and_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server, wrapper = await _make_committed_wrapper(session_factory, auth_type=None)

    mock_result = DispatchResult(
        success=True, response={"items": [1, 2]}, latency_ms=42, error_message=None
    )
    before = asyncio.all_tasks()
    # Patch where imported (docs/claude-roles/CLAUDE-CODER.md): services/api_wrappers.py does
    # `from backend.api_wrappers.runtime import dispatch_operation`.
    with patch(
        "backend.services.api_wrappers.dispatch_operation",
        new=AsyncMock(return_value=mock_result),
    ) as mock_dispatch:
        result = await _run_operation_test(admin, wrapper.id, "list-items", {"q": "x"})
    await _drain(before)

    assert result.status == "success"
    assert result.latency_ms == 42
    assert result.error_message is None
    assert result.truncated is False
    mock_dispatch.assert_awaited_once()

    async with session_factory() as s:
        rows = await s.execute(
            select(ApiWrapperOperationTest).where(ApiWrapperOperationTest.wrapper_id == wrapper.id)
        )
        health_rows = rows.scalars().all()
        assert len(health_rows) == 1
        assert health_rows[0].status == "success"
        assert health_rows[0].tested_by_user_id == admin.id

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.WRAPPER_OPERATION_TESTED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a WRAPPER_OPERATION_TESTED audit row"
        assert audit_row.confirmed_payload["operation_name"] == "list-items"
        assert audit_row.confirmed_payload["test_status"] == "success"
        assert audit_row.tables_written == ["api_wrapper_operation_tests"]


@pytest.mark.asyncio
async def test_test_wrapper_operation_oauth_not_connected_raises_precondition_failed(db):
    admin = await _make_admin_user(db)
    wrapper = await _seed_wrapper(db)  # auth_type="oauth", no token stored for admin

    with pytest.raises(PreconditionFailedError) as excinfo:
        await _run_operation_test(admin, wrapper.id, "list-items", {})

    detail = excinfo.value.detail
    assert detail["error"] == "not_connected"
    # No admin-portal "connect" destination exists — must not hand
    # clients a URL for a page that was never built.
    assert "connection_url" not in detail
    assert detail["wrapper_name"] == "Acme API"


@pytest.mark.asyncio
async def test_test_wrapper_operation_unknown_operation_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    wrapper = await _seed_wrapper(db)

    with pytest.raises(NotFoundError):
        await _run_operation_test(admin, wrapper.id, "no-such-op", {})


# ---------------------------------------------------------------------------
# discover_wrapper_operations() — request-shape validation + the admin-AI
# telemetry contract (the LLM extraction paths themselves are covered
# end-to-end in test_wrapper_discovery.py)
# ---------------------------------------------------------------------------


async def _seed_committed_admin_agent_model(session_factory: async_sessionmaker) -> None:
    """Commit an LLM model and point system_config.admin_agent_model_id at it."""
    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
        s.add(model)
        await s.flush()
        config = (await s.execute(select(SystemConfig))).scalars().first()
        if config is None:
            s.add(SystemConfig(id=1, platform_version="0.0.0"))
        await s.flush()
        await set_system_models(s, "admin_agent", model.id)
        await s.commit()


@pytest.mark.asyncio
async def test_discover_wrapper_operations_audit_row_carries_telemetry(
    session_factory, monkeypatch
):
    """The WRAPPER_DISCOVERY_DRAFTED row keeps the 2026-06-10 admin-AI
    telemetry contract: draft_payload carries the minted audit_event_id and
    the AGGREGATED token_usage from the usage accumulator threaded into the
    LLM call, and agent_actions carries the prefill_api_operations action
    with the discovered operations.
    """
    admin = await _make_committed_admin_user(session_factory)
    await _seed_committed_admin_agent_model(session_factory)

    canned = DiscoveryResult(
        operations=[
            DiscoveredOperation(
                name="list-items",
                description="List items",
                subcommand="items list",
                args_template="",
            )
        ]
    )
    seen_kwargs: dict = {}

    async def _fake_run(agent, prompt, **kwargs):
        # Mirror the real helper's telemetry side-channel: record one
        # per-call usage dict into the accumulator the service threaded in.
        seen_kwargs.update(kwargs)
        if kwargs.get("usage_out") is not None:
            kwargs["usage_out"].append({"input_tokens": 120, "output_tokens": 30, "requests": 1})
        fake_result = MagicMock()
        fake_result.output = canned
        return fake_result

    # Patch-where-imported (docs/claude-roles/CLAUDE-CODER.md): wrapper_discovery.py imports
    # resolve_model / Agent / run_agent_with_retry_fallback by name — the service calls
    # discover_from_cli_help, whose internals these are.
    monkeypatch.setattr(wrapper_discovery, "resolve_model", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(wrapper_discovery, "Agent", MagicMock())
    monkeypatch.setattr(wrapper_discovery, "run_agent_with_retry_fallback", _fake_run)

    before = asyncio.all_tasks()
    result = await discover_wrapper_operations(
        admin,
        transport="cli_subprocess",
        source_type="cli_help",
        cli_help_output="Usage: mycli items [list]  (freeform, not JSON)",
    )
    await _drain(before)

    assert [op.name for op in result.operations] == ["list-items"]
    # The service threaded a real audit_event_id into the LLM call.
    assert seen_kwargs.get("audit_event_id") is not None

    async with session_factory() as s:
        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.WRAPPER_DISCOVERY_DRAFTED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a WRAPPER_DISCOVERY_DRAFTED audit row"

        payload = audit_row.draft_payload
        assert payload["source_type"] == "cli_help"
        assert payload["operation_count"] == 1
        # The SAME audit_event_id that went into the LLM call is recorded.
        assert payload["audit_event_id"] == str(seen_kwargs["audit_event_id"])
        # Aggregated token usage from the accumulator (_aggregate_usage shape).
        assert payload["token_usage"]["input_tokens"] == 120
        assert payload["token_usage"]["output_tokens"] == 30
        assert payload["token_usage"]["requests"] == 1
        assert payload["token_usage"]["calls"] == [
            {"input_tokens": 120, "output_tokens": 30, "requests": 1}
        ]

        # The prefill agent action carries the discovered operations.
        assert audit_row.agent_actions is not None
        assert len(audit_row.agent_actions) == 1
        action = audit_row.agent_actions[0]
        assert action["action_type"] == "prefill_api_operations"
        assert [op["name"] for op in action["operations"]] == ["list-items"]


@pytest.mark.asyncio
async def test_discover_wrapper_operations_bad_source_type_raises_validation_error_422(db):
    admin = await _make_admin_user(db)

    with pytest.raises(ValidationError) as excinfo:
        await discover_wrapper_operations(admin, transport="http", source_type="carrier_pigeon")
    assert excinfo.value.status_code == 422


@pytest.mark.asyncio
async def test_discover_wrapper_operations_url_source_requires_valid_url(db):
    admin = await _make_admin_user(db)

    with pytest.raises(ValidationError) as excinfo:
        await discover_wrapper_operations(
            admin, transport="http", source_type="url", url="ftp://nope"
        )
    assert excinfo.value.status_code == 422
