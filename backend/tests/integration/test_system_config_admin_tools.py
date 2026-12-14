"""Integration tests for the System Config domain's Admin Control tools.

Mirrors ``test_llm_models_admin_tools.py``'s structure, scoped to the
System Config domain: ``get_system_config`` (read) and
``update_system_config`` (mutating, confirm-gated, singleton — no id
parameter).

No LLM/agent loop involved — calls ``run_admin_tool`` directly, same as the
llm_models/skills/rbac/automation-blocks tool tests.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    ToolErrorPolicy,
    TraceEventType,
)
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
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
# Session factory for committed reads/writes (mutating-tool tests)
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


def _make_confirm_cb(decision: bool, calls: list):
    async def _cb(tool, args):
        calls.append((tool.name, args))
        return decision

    return _cb


async def _run_and_drain(*args, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(*args, **kwargs)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


async def _trace_rows(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return [r[0] for r in result.all()]


# ---------------------------------------------------------------------------
# 1. Read tool: get_system_config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_system_config_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)

    tool = get_admin_tool("get_system_config")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload.id == 1

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "get_system_config"
    assert rows[0].payload["status"] == "success"


def test_get_system_config_read_tool_does_not_declare_on_success_ui():
    """Reads must never auto-navigate."""
    tool = get_admin_tool("get_system_config")
    assert tool is not None
    assert tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 2. Registration: the mutating tool
# ---------------------------------------------------------------------------


def test_update_system_config_tool_is_registered_mutating():
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    assert tool.mutating is True


def test_update_system_config_tool_navigates_to_the_page_holding_what_changed():
    """A patch touching a model setting lands on
    Admin → Models (where those settings live), on the tab of the first
    setting it touches; any other on System."""
    from backend.admin_agent.tools.registry import Ref
    from backend.admin_agent.tools.system_config_write import route_for
    from backend.admin_agent.tools.wrapper import _resolve_ui_effect

    tool = get_admin_tool("update_system_config")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui.navigate == Ref("result.route")
    assert [a.route for a in _resolve_ui_effect(tool.on_success_ui, {"route": "/x"})] == ["/x"]
    assert route_for({"tool_error_policy"}) == "/admin/system"
    for setting in ("supervisor", "admin_agent", "title_generator", "guard"):
        assert route_for({f"{setting}_models", "maintenance_mode"}) == (
            f"/admin/models?tab={setting}"
        )
    # Several settings: the first in page order wins.
    assert route_for({"guard_models", "admin_agent_models"}) == "/admin/models?tab=admin_agent"


# ---------------------------------------------------------------------------
# 3. update_system_config: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_system_config_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)

    tool = get_admin_tool("update_system_config")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {"tool_error_policy": "retry_all"},
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.tool_error_policy == ToolErrorPolicy.RETRY_ALL
    assert result.payload.route == "/admin/system"
    assert [a.route for a in ctx.actions] == ["/admin/system"]

    async with session_factory() as s:
        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "update_system_config"

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["tool_error_policy"] == "retry_all"
        assert action_rows[0].status == "confirmed"


@pytest.mark.asyncio
async def test_update_system_config_tool_declined_via_confirm_cb_changes_nothing(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"maintenance_message": "should never be set"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    from backend.services.system_config import get_system_config

    refetched = await get_system_config()
    assert refetched.maintenance_message != "should never be set"

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.asyncio
async def test_update_system_config_tool_unknown_guard_model_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("update_system_config")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"guard_models": [{"model_id": str(uuid.uuid4())}]},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "unknown model" in result.error.lower()
