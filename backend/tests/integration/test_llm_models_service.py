"""Integration tests for the LLM Models SERVICE layer.

Proves the extraction in ``backend/services/llm_models.py`` is directly
callable and HTTP-agnostic — this is what the Admin Control MCP tools
(``backend/admin_agent/tools/llm_models.py`` / ``llm_models_write.py``) call
instead of going through the REST layer. Mirrors
``test_skills_service.py``'s structure/fixture patterns exactly.

  1. list_models() returns every model under a provider; unknown provider
     raises NotFoundError.
  2. get_model() returns the correct model for a known (provider_id,
     model_id) pair; unknown model_id, and a model_id that belongs to a
     DIFFERENT provider, both raise NotFoundError.
  3. create_model() persists the row AND writes an audit_admin_actions row
     (MODEL_CREATED); an unknown provider_id raises NotFoundError.
  4. update_model() persists a partial patch AND writes a MODEL_UPDATED
     audit row; unknown model_id raises NotFoundError.
  5. enable_model()/disable_model() flip `enabled` AND write a
     CONFIG_FIX_APPLIED audit row.
  6. delete_model() removes the row and writes a MODEL_DELETED audit row;
     unknown model_id raises NotFoundError.
  7. delete_model() raises ConflictError (with a structured `.detail`
     matching ModelDeleteBlockers) when the model is referenced by system
     config, a persona's model, a skill's subagent model, or
     audit history — the `_check_model_delete_blockers` guard, preserved
     from the pre-refactor router.

The existing HTTP-level tests (test_thinking_level.py, test_model_cache.py,
test_image_support.py) stay green, unmodified, proving the REST handlers
still produce identical responses now that they are thin wrappers over this
service layer.

Audit-row tests use a COMMITTED session (`session_factory`), not the
per-test rolled-back `db` fixture — `write_admin_action` is fire-and-forget
(`asyncio.create_task`) and opens its own DB session, so the actor/model it
references via FK must already be committed and visible to that other
session. Mirrors `test_skills_service.py`'s pattern.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AuditStatus,
)
from backend.db.models.configuration import Skill, SkillTool
from backend.db.models.governance import AdminAction, AuditEvent
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.llm_models import ModelCreate, ModelPatch
from backend.services.errors import ConflictError, NotFoundError
from backend.services.llm_models import (
    create_model,
    delete_model,
    disable_model,
    enable_model,
    get_model,
    list_models,
    update_model,
)
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import (
    make_home_persona,
    make_persona,
    own_skill,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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
# Session factory for committed reads/writes (audit-row tests)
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
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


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


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    return provider


async def _make_committed_provider(session_factory: async_sessionmaker) -> LlmProvider:
    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.commit()
        await s.refresh(provider)
        return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID, **kwargs) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier=kwargs.pop("model_identifier", f"model-{uuid.uuid4()}"),
        display_name=kwargs.pop("display_name", "Test Model"),
        **kwargs,
    )
    db.add(model)
    await db.flush()
    return model


async def _make_committed_model(
    session_factory: async_sessionmaker, provider_id: uuid.UUID
) -> LlmModel:
    async with session_factory() as s:
        model = LlmModel(
            provider_id=provider_id,
            model_identifier=f"model-{uuid.uuid4()}",
            display_name="Test Model",
        )
        s.add(model)
        await s.commit()
        await s.refresh(model)
        return model


# ---------------------------------------------------------------------------
# list_models() / get_model()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_models_returns_all_for_provider(db):
    provider = await _make_provider(db)
    model_a = await _make_model(db, provider.id, display_name="Alpha")
    model_b = await _make_model(db, provider.id, display_name="Beta")
    other_provider = await _make_provider(db)
    await _make_model(db, other_provider.id, display_name="Other Provider Model")

    results = await list_models(provider.id)

    ids = {r.id for r in results}
    assert model_a.id in ids
    assert model_b.id in ids
    assert len(results) == 2


@pytest.mark.asyncio
async def test_list_models_unknown_provider_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await list_models(uuid.uuid4())


@pytest.mark.asyncio
async def test_get_model_returns_correct_model(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id, display_name="Fetch Me")

    result = await get_model(provider.id, model.id)

    assert result.id == model.id
    assert result.display_name == "Fetch Me"
    assert result.provider_id == provider.id


@pytest.mark.asyncio
async def test_get_model_unknown_id_raises_not_found_error(db):
    provider = await _make_provider(db)
    with pytest.raises(NotFoundError):
        await get_model(provider.id, uuid.uuid4())


@pytest.mark.asyncio
async def test_get_model_mismatched_provider_raises_not_found_error(db):
    provider = await _make_provider(db)
    other_provider = await _make_provider(db)
    model = await _make_model(db, provider.id)

    with pytest.raises(NotFoundError):
        await get_model(other_provider.id, model.id)


# ---------------------------------------------------------------------------
# create_model()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_model_persists_row_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    body = ModelCreate(model_identifier="gpt-service-created", display_name="Service Created Model")

    before = asyncio.all_tasks()
    result = await create_model(admin, provider.id, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Service Created Model"
    assert result.provider_id == provider.id
    assert result.enabled is True

    async with session_factory() as s:
        persisted = await s.get(LlmModel, result.id)
        assert persisted is not None
        assert persisted.display_name == "Service Created Model"
        assert persisted.enabled is True

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.MODEL_CREATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a MODEL_CREATED audit row"
        assert audit_row.confirmed_payload["model_id"] == str(result.id)
        assert audit_row.confirmed_payload["provider_id"] == str(provider.id)
        assert audit_row.tables_written == ["llm_models"]


@pytest.mark.asyncio
async def test_create_model_unknown_provider_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    body = ModelCreate(model_identifier="gpt-x", display_name="Model X")

    with pytest.raises(NotFoundError):
        await create_model(admin, uuid.uuid4(), body)


# ---------------------------------------------------------------------------
# update_model()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_model_persists_changes_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    before = asyncio.all_tasks()
    result = await update_model(
        admin, provider.id, model.id, ModelPatch(display_name="Renamed via Service")
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Renamed via Service"

    async with session_factory() as s:
        persisted = await s.get(LlmModel, model.id)
        assert persisted.display_name == "Renamed via Service"

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.MODEL_UPDATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a MODEL_UPDATED audit row"
        assert audit_row.confirmed_payload["model_id"] == str(model.id)
        assert audit_row.confirmed_payload["display_name"] == "Renamed via Service"


@pytest.mark.asyncio
async def test_update_model_only_touches_supplied_fields(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id, display_name="Original", context_window=8000)

    result = await update_model(admin, provider.id, model.id, ModelPatch(context_window=16000))

    assert result.context_window == 16000
    assert result.display_name == "Original"  # untouched field preserved


@pytest.mark.asyncio
async def test_update_model_unknown_id_raises_not_found_error(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await update_model(admin, provider.id, uuid.uuid4(), ModelPatch(display_name="x"))


@pytest.mark.asyncio
async def test_update_model_mismatched_provider_raises_not_found_error(db):
    provider = await _make_provider(db)
    other_provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)

    with pytest.raises(NotFoundError):
        await update_model(admin, other_provider.id, model.id, ModelPatch(display_name="x"))


# ---------------------------------------------------------------------------
# enable_model() / disable_model()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disable_then_enable_model_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    disabled = await disable_model(admin, provider.id, model.id)
    await asyncio.sleep(0)
    assert disabled.enabled is False

    async with session_factory() as s:
        persisted = await s.get(LlmModel, model.id)
        assert persisted.enabled is False

    before = asyncio.all_tasks()
    enabled = await enable_model(admin, provider.id, model.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    assert enabled.enabled is True

    async with session_factory() as s:
        persisted = await s.get(LlmModel, model.id)
        assert persisted.enabled is True

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_rows = audit_result.scalars().all()
        assert len(audit_rows) == 2  # one disable, one enable
        enabled_values = {row.confirmed_payload["enabled"] for row in audit_rows}
        assert enabled_values == {True, False}
        for row in audit_rows:
            assert row.confirmed_payload["model_id"] == str(model.id)


@pytest.mark.asyncio
async def test_enable_model_unknown_id_raises_not_found_error(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await enable_model(admin, provider.id, uuid.uuid4())


@pytest.mark.asyncio
async def test_disable_model_unknown_id_raises_not_found_error(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await disable_model(admin, provider.id, uuid.uuid4())


# ---------------------------------------------------------------------------
# delete_model()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_model_removes_row_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    before = asyncio.all_tasks()
    await delete_model(admin, provider.id, model.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        assert await s.get(LlmModel, model.id) is None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.MODEL_DELETED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a MODEL_DELETED audit row"
        assert audit_row.confirmed_payload["model_id"] == str(model.id)
        assert audit_row.confirmed_payload["provider_id"] == str(provider.id)
        assert audit_row.tables_written == ["llm_models"]


@pytest.mark.asyncio
async def test_delete_model_unknown_id_raises_not_found_error(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await delete_model(admin, provider.id, uuid.uuid4())


@pytest.mark.asyncio
async def test_delete_model_mismatched_provider_raises_not_found_error(db):
    provider = await _make_provider(db)
    other_provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)

    with pytest.raises(NotFoundError):
        await delete_model(admin, other_provider.id, model.id)


@pytest.mark.asyncio
async def test_delete_model_blocked_by_system_config_raises_conflict_with_detail(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)

    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="test")
        db.add(config)
    await db.flush()
    await set_system_models(db, "supervisor", model.id)

    with pytest.raises(ConflictError) as exc_info:
        await delete_model(admin, provider.id, model.id)

    assert exc_info.value.detail is not None
    assert exc_info.value.detail["system_assignments"] == ["supervisor"]
    assert await db.get(LlmModel, model.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_model_blocked_by_persona_raises_conflict_with_detail(db):
    """A persona whose model list holds the model — as its
    first choice or anywhere after it — blocks its delete and is named."""
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)
    other_model = await _make_model(db, provider.id)
    shared = await make_persona(db, model_id=model.id, name=f"Blocking {uuid.uuid4().hex[:6]}")
    backed = await make_persona(
        db, model_id=other_model.id, backup_model_id=model.id, name=f"Backed {uuid.uuid4().hex[:6]}"
    )

    with pytest.raises(ConflictError) as exc_info:
        await delete_model(admin, provider.id, model.id)

    assert exc_info.value.detail is not None
    assignments = {a["id"]: a["name"] for a in exc_info.value.detail["persona_assignments"]}
    assert assignments == {str(shared.id): shared.name, str(backed.id): backed.name}
    assert "skill_group_assignments" not in exc_info.value.detail
    assert await db.get(LlmModel, model.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_model_blocked_by_skill_raises_conflict_with_detail(db):
    from backend.db.models.configuration import McpServer

    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="Blocking Skill")
    db.add(skill)
    await db.flush()
    await set_skill_models(db, skill.id, model.id)
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="tool"))
    await db.flush()

    with pytest.raises(ConflictError) as exc_info:
        await delete_model(admin, provider.id, model.id)

    assert exc_info.value.detail is not None
    assert len(exc_info.value.detail["skill_assignments"]) == 1
    assert exc_info.value.detail["skill_assignments"][0]["id"] == str(skill.id)


@pytest.mark.asyncio
async def test_delete_model_blocked_by_personal_skill_never_names_it(db):
    """A PERSONAL skill (``skills.owner_user_id``) whose model
    list holds the model being deleted must never appear in the 409's
    ``skill_assignments`` — it is hidden from every admin surface by
    design. A shared skill on the SAME model
    still blocks and is still named."""
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)
    other_model = await _make_model(db, provider.id)
    owner = User(
        email=f"owner-{uuid.uuid4()}@test.local",
        display_name="Owner",
        sso_subject=f"sub-owner-{uuid.uuid4()}",
        role="user",
    )
    db.add(owner)
    await db.flush()
    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}", display_name="Personal Skill"
    )
    db.add(personal)
    shared = Skill(name=f"shared-{uuid.uuid4()}", display_name="Shared Skill")
    db.add(shared)
    await db.flush()
    await set_skill_models(db, personal.id, model.id)
    await set_skill_models(db, shared.id, model.id)
    home = await make_home_persona(db, owner.id, model_id=other_model.id)
    await own_skill(db, personal, owner.id, home.id)

    with pytest.raises(ConflictError) as exc_info:
        await delete_model(admin, provider.id, model.id)

    assert exc_info.value.detail is not None
    names = [a["name"] for a in exc_info.value.detail["skill_assignments"]]
    assert names == ["Shared Skill"]
    assert personal.display_name not in names
    assert personal.name not in str(exc_info.value)
    assert await db.get(LlmModel, model.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_model_blocked_by_audit_history_raises_conflict_with_detail(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)

    db.add(
        AuditEvent(
            user_id=admin.id,
            user_role="admin",
            supervisor_model_id=model.id,
            status=AuditStatus.SUCCESS.value,
        )
    )
    await db.flush()

    with pytest.raises(ConflictError) as exc_info:
        await delete_model(admin, provider.id, model.id)

    assert exc_info.value.detail is not None
    assert exc_info.value.detail["audit_history"] is True


@pytest.mark.asyncio
async def test_delete_model_no_blockers_succeeds(db):
    provider = await _make_provider(db)
    admin = await _make_admin_user(db)
    model = await _make_model(db, provider.id)

    await delete_model(admin, provider.id, model.id)

    assert await db.get(LlmModel, model.id) is None
