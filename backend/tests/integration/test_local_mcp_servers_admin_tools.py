"""Integration tests for the local MCP Servers domain's Admin Control tools.

Mirrors ``test_mcp_servers_admin_tools.py``'s structure, scoped to the local
MCP Servers domain: ``list_local_mcp_servers`` / ``get_local_mcp_server``
(read) and ``create_local_mcp_server`` / ``update_local_mcp_server`` /
``delete_local_mcp_server`` (mutating, confirm-gated).

No LLM/agent loop involved — calls ``run_admin_tool`` directly, same as the
skills/rbac/llm-models/mcp-servers tool tests.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import Ref, UiEffect, get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    McpServerKind,
    TraceEventType,
)
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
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


async def _make_local_server(db: AsyncSession, **kwargs) -> tuple[McpServer, LocalMcpServer]:
    server = McpServer(
        display_name=kwargs.pop("display_name", f"Test Local Server {uuid.uuid4().hex[:8]}"),
        base_url=None,
        kind=McpServerKind.LOCAL,
        auth_type=None,
        enabled=kwargs.pop("enabled", True),
        capability_manifest=kwargs.pop("capability_manifest", _MANIFEST),
    )
    db.add(server)
    await db.flush()
    local = LocalMcpServer(
        id=server.id,
        command=kwargs.pop("command", "node"),
        args=kwargs.pop("args", ["server.js"]),
        env=kwargs.pop("env", None),
        declared_manifest=kwargs.pop("declared_manifest", _MANIFEST),
    )
    db.add(local)
    await db.flush()
    return server, local


async def _make_committed_local_server(
    session_factory: async_sessionmaker, **kwargs
) -> tuple[McpServer, LocalMcpServer]:
    async with session_factory() as s:
        server, local = await _make_local_server(s, **kwargs)
        await s.commit()
        await s.refresh(server)
        await s.refresh(local)
        return server, local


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


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _trace_rows(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return [r[0] for r in result.all()]


def _create_args(display_name: str | None = None) -> dict:
    return {
        "display_name": display_name or f"New Local Server {uuid.uuid4().hex[:8]}",
        "command": "node",
        "args": ["server.js"],
        "env": {"FOO": "bar"},
        "declared_manifest": _MANIFEST,
        "enabled": True,
    }


# ---------------------------------------------------------------------------
# 1. Read tools: list_local_mcp_servers / get_local_mcp_server
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_local_mcp_servers_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    server_a, _ = await _make_local_server(db, display_name="Alpha")
    server_b, _ = await _make_local_server(db, display_name="Beta")

    tool = get_admin_tool("list_local_mcp_servers")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    ids = {r.mcp_server_id for r in result.payload}
    assert server_a.id in ids
    assert server_b.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "list_local_mcp_servers"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_local_mcp_server_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    server, local = await _make_local_server(db, display_name="Fetch Me")

    tool = get_admin_tool("get_local_mcp_server")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(
        tool, {"local_server_id": str(local.id)}, actor=admin, audit_ctx=ctx
    )

    assert result.status == "success"
    assert result.payload.id == local.id
    assert result.payload.mcp_server_id == server.id
    assert result.payload.display_name == "Fetch Me"

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].payload["tool"] == "get_local_mcp_server"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_local_mcp_server_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("get_local_mcp_server")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(
        tool, {"local_server_id": str(uuid.uuid4())}, actor=admin, audit_ctx=ctx
    )

    assert result.status == "error"
    assert result.payload is None
    assert "not found" in result.error.lower()

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].event_type == TraceEventType.ERROR
    assert rows[0].payload["status"] == "error"


def test_real_local_mcp_servers_read_tools_do_not_declare_on_success_ui():
    """Reads must never auto-navigate."""
    for name in ("list_local_mcp_servers", "get_local_mcp_server"):
        tool = get_admin_tool(name)
        assert tool is not None
        assert tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 2. Registration: the three mutating local MCP Servers tools
# ---------------------------------------------------------------------------


def test_mutating_local_mcp_servers_tools_are_registered_mutating():
    for name in (
        "create_local_mcp_server",
        "update_local_mcp_server",
        "delete_local_mcp_server",
    ):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


def test_create_local_mcp_server_tool_declares_on_success_ui_navigate_to_mcp_servers_page():
    tool = get_admin_tool("create_local_mcp_server")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui == UiEffect(
        navigate="/admin/tools/mcp-servers", focus=Ref("result.id")
    )


# ---------------------------------------------------------------------------
# 3. create_local_mcp_server: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_local_mcp_server_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)

    tool = get_admin_tool("create_local_mcp_server")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        _create_args(display_name="Confirmed Local Server"),
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.display_name == "Confirmed Local Server"
    new_local_id = result.payload.id
    new_server_id = result.payload.mcp_server_id

    async with session_factory() as s:
        persisted_server = await s.get(McpServer, new_server_id)
        assert persisted_server is not None
        assert persisted_server.kind == McpServerKind.LOCAL
        assert persisted_server.base_url is None

        persisted_local = await s.get(LocalMcpServer, new_local_id)
        assert persisted_local is not None
        assert persisted_local.command == "node"

        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "create_local_mcp_server"

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.LOCAL_SERVER_CREATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["local_server_id"] == str(new_local_id)
        assert action_rows[0].confirmed_payload["mcp_server_id"] == str(new_server_id)
        assert action_rows[0].status == "confirmed"


@pytest.mark.asyncio
async def test_create_local_mcp_server_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("create_local_mcp_server")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (await db.execute(select(func.count()).select_from(LocalMcpServer))).scalar_one()

    result = await _run_and_drain(
        tool,
        _create_args(display_name="Should Never Exist"),
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(LocalMcpServer))).scalar_one()
    assert after_count == before_count

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.asyncio
async def test_create_local_mcp_server_tool_duplicate_name_returns_clean_error(db):
    admin = await _make_admin_user(db)
    await _make_local_server(db, display_name="Dup Local Server")

    tool = get_admin_tool("create_local_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        _create_args(display_name="dup LOCAL server"),
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"


# ---------------------------------------------------------------------------
# 4. update_local_mcp_server / delete_local_mcp_server: confirmed executes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_local_mcp_server_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server, local = await _make_committed_local_server(session_factory)

    tool = get_admin_tool("update_local_mcp_server")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"local_server_id": str(local.id), "display_name": "Updated via tool"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.display_name == "Updated via tool"
    assert result.payload.command == local.command  # untouched field preserved

    async with session_factory() as s:
        refreshed_server = await s.get(McpServer, server.id)
        assert refreshed_server.display_name == "Updated via tool"
        refreshed_local = await s.get(LocalMcpServer, local.id)
        assert refreshed_local.command == local.command


@pytest.mark.asyncio
async def test_update_local_mcp_server_tool_manifest_change_syncs_parent(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server, local = await _make_committed_local_server(session_factory)

    tool = get_admin_tool("update_local_mcp_server")
    assert tool is not None
    new_manifest = {"tools": [{"name": "new_tool"}]}

    result = await run_admin_tool(
        tool,
        {"local_server_id": str(local.id), "declared_manifest": new_manifest},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.declared_manifest == new_manifest

    async with session_factory() as s:
        refreshed_server = await s.get(McpServer, server.id)
        assert refreshed_server.capability_manifest == new_manifest


@pytest.mark.asyncio
async def test_delete_local_mcp_server_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server, local = await _make_committed_local_server(session_factory)

    tool = get_admin_tool("delete_local_mcp_server")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"local_server_id": str(local.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload == {"deleted": True, "local_server_id": str(local.id)}

    async with session_factory() as s:
        assert await s.get(McpServer, server.id) is None
        assert await s.get(LocalMcpServer, local.id) is None


@pytest.mark.asyncio
async def test_delete_local_mcp_server_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("delete_local_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"local_server_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_delete_local_mcp_server_tool_blocked_by_referencing_skill_returns_clean_error(db):
    admin = await _make_admin_user(db)
    server, local = await _make_local_server(db)
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Blocking Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="tool"))
    await db.flush()

    tool = get_admin_tool("delete_local_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"local_server_id": str(local.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert await db.get(McpServer, server.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_local_mcp_server_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    server, local = await _make_local_server(db)
    tool = get_admin_tool("delete_local_mcp_server")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"local_server_id": str(local.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    assert await db.get(McpServer, server.id) is not None
