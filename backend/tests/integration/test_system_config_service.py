"""Integration tests for the System Config SERVICE layer.

Proves the extraction in ``backend/services/system_config.py`` is directly
callable and HTTP-agnostic — this is what the Admin Control MCP tools
(``backend/admin_agent/tools/system_config.py`` /
``system_config_write.py``) call instead of going through the REST layer.
Mirrors ``test_llm_models_service.py``'s structure/fixture patterns exactly.

``system_config`` is a singleton row, seeded by migration ``0001`` — no
factory helper needed, every test starts from the row the migration
inserts.

  1. get_system_config() returns the singleton row.
  2. update_system_config() persists a partial patch AND writes a
     CONFIG_FIX_APPLIED audit row; unset fields are left untouched
     (exclude_unset semantics).
  3. update_system_config() with an unknown model in guard_models raises
     ValidationError(status_code=422) with the shared refusal's code.

The existing HTTP-level tests (test_chat_policy_admin_api.py,
test_tool_error_policy_admin_api.py, test_admin_agent_tool_loop.py) stay
green, unmodified, proving the REST handler still produces identical
responses now that it is a thin wrapper over this service layer.

Audit-row tests use a COMMITTED session (``session_factory``), not the
per-test rolled-back ``db`` fixture — ``write_admin_action`` is
fire-and-forget (``asyncio.create_task``) and opens its own DB session, so
the actor it references via FK must already be committed and visible to
that other session. Mirrors ``test_llm_models_service.py``'s pattern.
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
    ToolErrorPolicy,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.model_settings import ModelListModelEntry
from backend.schemas.system_config import SystemConfigPatch
from backend.services.errors import ValidationError
from backend.services.system_config import get_system_config, update_system_config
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


# ---------------------------------------------------------------------------
# get_system_config()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_system_config_returns_singleton_row(db):
    result = await get_system_config()
    assert result.id == 1
    assert result.tool_error_policy == ToolErrorPolicy.RETRY_READ_ONLY


# ---------------------------------------------------------------------------
# update_system_config()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_system_config_persists_changes_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)

    before = asyncio.all_tasks()
    result = await update_system_config(
        admin, SystemConfigPatch(tool_error_policy=ToolErrorPolicy.RETRY_ALL)
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.tool_error_policy == ToolErrorPolicy.RETRY_ALL

    async with session_factory() as s:
        refetched = await get_system_config()
        assert refetched.tool_error_policy == ToolErrorPolicy.RETRY_ALL

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a CONFIG_FIX_APPLIED audit row"
        assert audit_row.confirmed_payload["tool_error_policy"] == "retry_all"


@pytest.mark.asyncio
async def test_update_system_config_only_touches_supplied_fields(db):
    admin = await _make_admin_user(db)

    before = await get_system_config()
    result = await update_system_config(
        admin, SystemConfigPatch(maintenance_message="scheduled downtime")
    )

    assert result.maintenance_message == "scheduled downtime"
    assert result.tool_error_policy == before.tool_error_policy  # untouched field preserved


@pytest.mark.asyncio
async def test_update_system_config_unknown_guard_model_raises_validation_error(db):
    admin = await _make_admin_user(db)

    with pytest.raises(ValidationError) as exc_info:
        await update_system_config(
            admin, SystemConfigPatch(guard_models=[ModelListModelEntry(model_id=uuid.uuid4())])
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.http_detail["code"] == "unknown_model"
    assert exc_info.value.http_detail["setting"] == "guard_models"


@pytest.mark.asyncio
async def test_update_system_config_valid_guard_model_accepted(db):
    admin = await _make_admin_user(db)
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier="guard-model", display_name="Guard Model"
    )
    db.add(model)
    await db.flush()

    result = await update_system_config(
        admin, SystemConfigPatch(guard_models=[ModelListModelEntry(model_id=model.id)])
    )

    assert result.guard_models == [ModelListModelEntry(model_id=model.id)]
