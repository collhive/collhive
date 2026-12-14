"""Integration tests for the `automation_runs_summary` Admin Control tool
(the "parity rule").

Mirrors `test_automation_blueprints_admin_tools.py`'s read-tool tests —
no LLM/agent loop involved, calls `run_admin_tool` directly against the
same registry every real turn dispatches through.
"""

import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.identity import User
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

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


async def _make_run(
    db: AsyncSession, owner: User, *, status: str = AutomationRunStatus.SUCCESS
) -> AutomationRun:
    uid = uuid.uuid4()
    automation = Automation(user_id=owner.id, display_name=f"Test Automation {uid}")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(blueprint_id=automation.id, user_id=owner.id)
    db.add(instance)
    await db.flush()
    run = AutomationRun(
        instance_id=instance.id,
        trigger="manual",
        status=status,
        started_at=datetime.now(UTC),
    )
    db.add(run)
    await db.flush()
    return run


@pytest.mark.asyncio
async def test_automation_runs_summary_tool_is_registered_read_only():
    tool = get_admin_tool("automation_runs_summary")
    assert tool is not None
    assert tool.mutating is False


@pytest.mark.asyncio
async def test_automation_runs_summary_tool_executes_with_no_runs(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("automation_runs_summary")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(tool, {}, actor=admin, audit_ctx=ctx)
    assert result.status == "success"
    assert result.payload.today.total == 0
    assert result.payload.last_7_days.total == 0


@pytest.mark.asyncio
async def test_automation_runs_summary_tool_reflects_seeded_runs(db):
    admin = await _make_admin_user(db)
    await _make_run(db, admin, status=AutomationRunStatus.SUCCESS)
    await _make_run(db, admin, status=AutomationRunStatus.ERROR)
    tool = get_admin_tool("automation_runs_summary")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(tool, {}, actor=admin, audit_ctx=ctx)
    assert result.status == "success"
    assert result.payload.today.success == 1
    assert result.payload.today.error == 1
    assert result.payload.today.total == 2
    # `failed`
    # sums error + rbac_denied + policy_blocked + autonomy_denied.
    assert result.payload.today.failed == 1
