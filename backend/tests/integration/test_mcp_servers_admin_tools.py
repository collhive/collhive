"""Integration tests for the native MCP Servers domain's Admin Control tools.

Mirrors ``test_llm_models_admin_tools.py``'s structure, scoped to the MCP
Servers domain: ``list_mcp_servers`` / ``get_mcp_server`` /
``list_mcp_server_tools`` (read) and ``create_mcp_server`` /
``update_mcp_server`` / ``delete_mcp_server`` / ``enable_mcp_server`` /
``disable_mcp_server`` / ``refresh_mcp_server_manifest`` (mutating,
confirm-gated).

No LLM/agent loop involved — calls ``run_admin_tool`` directly, same as the
skills/rbac/llm-models tool tests.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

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
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.mcp_client.manifest import ManifestFetchError
from backend.services.credential_crypto import encrypt_value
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


async def _make_server(db: AsyncSession, **kwargs) -> McpServer:
    server = McpServer(
        display_name=kwargs.pop("display_name", f"Test Server {uuid.uuid4().hex[:8]}"),
        base_url=kwargs.pop("base_url", "https://mcp.example.com"),
        kind=kwargs.pop("kind", McpServerKind.NATIVE_MCP),
        **kwargs,
    )
    db.add(server)
    await db.flush()
    return server


async def _make_committed_server(session_factory: async_sessionmaker, **kwargs) -> McpServer:
    async with session_factory() as s:
        server = McpServer(
            display_name=kwargs.pop("display_name", f"Test Server {uuid.uuid4().hex[:8]}"),
            base_url=kwargs.pop("base_url", "https://mcp.example.com"),
            kind=kwargs.pop("kind", McpServerKind.NATIVE_MCP),
            **kwargs,
        )
        s.add(server)
        await s.commit()
        await s.refresh(server)
        return server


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


# ---------------------------------------------------------------------------
# 1. Read tools: list_mcp_servers / get_mcp_server / list_mcp_server_tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_mcp_servers_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    server_a = await _make_server(db, display_name="Alpha")
    server_b = await _make_server(db, display_name="Beta")

    tool = get_admin_tool("list_mcp_servers")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    ids = {r.id for r in result.payload}
    assert server_a.id in ids
    assert server_b.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "list_mcp_servers"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_mcp_server_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db, display_name="Fetch Me")

    tool = get_admin_tool("get_mcp_server")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"server_id": str(server.id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload.id == server.id
    assert result.payload.display_name == "Fetch Me"

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].payload["tool"] == "get_mcp_server"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_mcp_server_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("get_mcp_server")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(
        tool, {"server_id": str(uuid.uuid4())}, actor=admin, audit_ctx=ctx
    )

    assert result.status == "error"
    assert result.payload is None
    assert "not found" in result.error.lower()

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].event_type == TraceEventType.ERROR
    assert rows[0].payload["status"] == "error"


@pytest.mark.asyncio
async def test_list_mcp_server_tools_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    server = await _make_server(
        db, capability_manifest={"tools": [{"name": "do_thing", "description": "Does a thing"}]}
    )

    tool = get_admin_tool("list_mcp_server_tools")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"server_id": str(server.id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert len(result.payload) == 1
    assert result.payload[0].name == "do_thing"

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].payload["tool"] == "list_mcp_server_tools"
    assert rows[0].payload["status"] == "success"


def test_real_mcp_servers_read_tools_do_not_declare_on_success_ui():
    """Reads must never auto-navigate."""
    for name in ("list_mcp_servers", "get_mcp_server", "list_mcp_server_tools"):
        tool = get_admin_tool(name)
        assert tool is not None
        assert tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 2. Registration: the six mutating MCP Servers tools
# ---------------------------------------------------------------------------


def test_mutating_mcp_servers_tools_are_registered_mutating():
    for name in (
        "create_mcp_server",
        "update_mcp_server",
        "delete_mcp_server",
        "enable_mcp_server",
        "disable_mcp_server",
        "refresh_mcp_server_manifest",
    ):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


def test_create_mcp_server_tool_declares_on_success_ui_navigate_to_mcp_servers_page():
    tool = get_admin_tool("create_mcp_server")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui == UiEffect(
        navigate="/admin/tools/mcp-servers", focus=Ref("result.id")
    )


# ---------------------------------------------------------------------------
# 3. create_mcp_server: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_mcp_server_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)

    tool = get_admin_tool("create_mcp_server")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": []}),
    ):
        before = asyncio.all_tasks()
        result = await run_admin_tool(
            tool,
            {
                "display_name": "Confirmed Server",
                "base_url": "https://mcp.confirmed.com",
            },
            actor=admin,
            audit_ctx=ctx,
            confirmed=True,
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.display_name == "Confirmed Server"
    new_server_id = result.payload.id

    async with session_factory() as s:
        persisted = await s.get(McpServer, new_server_id)
        assert persisted is not None
        assert persisted.display_name == "Confirmed Server"

        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "create_mcp_server"

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.MCP_DISCOVERED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["id"] == str(new_server_id)
        assert action_rows[0].status == "confirmed"


@pytest.mark.asyncio
async def test_create_mcp_server_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("create_mcp_server")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()

    result = await _run_and_drain(
        tool,
        {"display_name": "Should Never Exist", "base_url": "https://never.com"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()
    assert after_count == before_count

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.parametrize("tool_name", ["create_mcp_server", "update_mcp_server"])
def test_mcp_server_write_tools_offer_exactly_the_closed_auth_type_set(tool_name):
    """The assistant is shown the same closed set the REST API
    enforces, through the tool's own input schema."""
    tool = get_admin_tool(tool_name)
    assert tool is not None
    schema = tool.input_model.model_json_schema()
    enum = schema["$defs"]["McpAuthType"]["enum"]
    assert set(enum) == {"none", "static_api_key", "oauth"}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["bearer", "api_key", "oauth2"])
async def test_create_mcp_server_tool_rejects_unknown_auth_type(db, value):
    """The tool validates through ``McpServerCreate``, so an
    unknown ``auth_type`` is a clean error result and nothing is created."""
    admin = await _make_admin_user(db)
    tool = get_admin_tool("create_mcp_server")
    assert tool is not None
    before_count = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()

    result = await _run_and_drain(
        tool,
        {"display_name": "Legacy Auth", "base_url": "https://legacy.com", "auth_type": value},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "auth_type" in (result.error or "")
    after_count = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()
    assert after_count == before_count


@pytest.mark.asyncio
async def test_update_mcp_server_tool_rejects_unknown_auth_type(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db)
    tool = get_admin_tool("update_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id), "auth_type": "bearer"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "auth_type" in (result.error or "")
    await db.refresh(server)
    assert server.auth_type is None


# ---------------------------------------------------------------------------
# 4. update_mcp_server / delete_mcp_server: confirmed executes via service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_mcp_server_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    tool = get_admin_tool("update_mcp_server")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"server_id": str(server.id), "display_name": "Updated via tool"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.display_name == "Updated via tool"
    assert result.payload.base_url == server.base_url  # untouched field preserved

    async with session_factory() as s:
        refreshed = await s.get(McpServer, server.id)
        assert refreshed.display_name == "Updated via tool"
        assert refreshed.base_url == server.base_url


@pytest.mark.asyncio
async def test_delete_mcp_server_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    tool = get_admin_tool("delete_mcp_server")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload == {"deleted": True, "server_id": str(server.id)}

    async with session_factory() as s:
        assert await s.get(McpServer, server.id) is None


@pytest.mark.asyncio
async def test_delete_mcp_server_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("delete_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"server_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_delete_mcp_server_tool_blocked_by_referencing_skill_returns_clean_error(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db)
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

    tool = get_admin_tool("delete_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert await db.get(McpServer, server.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_mcp_server_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db)
    tool = get_admin_tool("delete_mcp_server")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    assert await db.get(McpServer, server.id) is not None


# ---------------------------------------------------------------------------
# 5. enable_mcp_server / disable_mcp_server: confirmed executes via service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disable_mcp_server_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    tool = get_admin_tool("disable_mcp_server")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=audit_event_id),
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.enabled is False

    async with session_factory() as s:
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
        assert action_rows[0].confirmed_payload["server_id"] == str(server.id)
        assert action_rows[0].confirmed_payload["enabled"] is False


@pytest.mark.asyncio
async def test_enable_mcp_server_tool_confirmed_flips_enabled_true(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    disable_tool = get_admin_tool("disable_mcp_server")
    enable_tool = get_admin_tool("enable_mcp_server")
    assert disable_tool is not None
    assert enable_tool is not None

    await run_admin_tool(
        disable_tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    result = await run_admin_tool(
        enable_tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.enabled is True

    async with session_factory() as s:
        refreshed = await s.get(McpServer, server.id)
        assert refreshed.enabled is True


@pytest.mark.asyncio
async def test_enable_mcp_server_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("enable_mcp_server")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"server_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


# ---------------------------------------------------------------------------
# 6. refresh_mcp_server_manifest: confirmed executes via service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_mcp_server_manifest_tool_confirmed_updates_manifest(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db, capability_manifest={"tools": []})

    tool = get_admin_tool("refresh_mcp_server_manifest")
    assert tool is not None

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": [{"name": "a"}, {"name": "b"}]}),
    ):
        result = await _run_and_drain(
            tool,
            {"server_id": str(server.id)},
            actor=admin,
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )

    assert result.status == "success"
    assert result.payload.tool_count == 2


@pytest.mark.asyncio
async def test_refresh_mcp_server_manifest_tool_upstream_failure_returns_clean_error(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db)

    tool = get_admin_tool("refresh_mcp_server_manifest")
    assert tool is not None

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(side_effect=ManifestFetchError("nope")),
    ):
        result = await _run_and_drain(
            tool,
            {"server_id": str(server.id)},
            actor=admin,
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )

    assert result.status == "error"


# ---------------------------------------------------------------------------
# 6b. refresh_mcp_server_manifest: acting_user_id parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_mcp_server_manifest_tool_passes_actor_id_as_acting_user(db):
    """Same admin-assistant-parity gap the REST endpoint already closed:
    without acting_user_id=actor.id, this tool 400s on a per_user server
    with no shared key even when the calling admin HAS their own credential
    stored — the button beside it would succeed. Mutation proof: drop
    ``acting_user_id=actor.id`` from the tool and this goes red."""
    admin = await _make_admin_user(db)
    server = await _make_server(
        db, auth_type="static_api_key", credential_scope="per_user", static_api_key=None
    )
    encrypted = await encrypt_value(db, "admin-own-key")
    db.add(OauthToken(user_id=admin.id, mcp_server_id=server.id, access_token=encrypted))
    await db.flush()

    tool = get_admin_tool("refresh_mcp_server_manifest")
    assert tool is not None

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": [{"name": "a"}]}),
    ):
        result = await _run_and_drain(
            tool,
            {"server_id": str(server.id)},
            actor=admin,
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )

    assert result.status == "success", result.error
    assert result.payload.tool_count == 1


@pytest.mark.asyncio
async def test_refresh_mcp_server_manifest_tool_per_user_no_credential_stored_errors(db):
    """Same server shape, but this admin has stored nothing — a clean 400-shaped
    error via the tool wrapper, not a silent unauthenticated fetch."""
    admin = await _make_admin_user(db)
    server = await _make_server(
        db, auth_type="static_api_key", credential_scope="per_user", static_api_key=None
    )

    tool = get_admin_tool("refresh_mcp_server_manifest")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "per-user credential" in result.error.lower()


@pytest.mark.asyncio
async def test_refresh_mcp_server_manifest_tool_declined_via_confirm_cb_does_nothing(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db, capability_manifest={"tools": []})
    tool = get_admin_tool("refresh_mcp_server_manifest")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    refreshed = await db.get(McpServer, server.id)
    assert refreshed.capability_manifest == {"tools": []}
