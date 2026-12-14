"""Integration tests for the Tenant Config domain's Admin Control tools.

Mirrors ``test_llm_models_admin_tools.py`` / ``test_system_config_admin_tools.py``'s
structure, scoped to the Tenant Config domain: ``get_tenant_config`` (read)
and ``update_tenant_config`` (mutating, confirm-gated, singleton — no id
parameter, SCOPED input schema — see ``tenant_config_write.py``'s module
docstring).

No LLM/agent loop involved — calls ``run_admin_tool`` directly, same as the
llm_models/skills/rbac/automation-blocks/system_config tool tests.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    TenantAuthSources,
    TraceEventType,
)
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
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
# autouse: strip dev env vars that could leak from the developer's shell
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN", "ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)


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


async def _ensure_tenant_config(db: AsyncSession) -> TenantConfig:
    """Upsert the singleton tenant_config row within the given session.

    Unlike ``system_config``, ``tenant_config`` is NOT seeded by migration
    ``0001`` — only branding is admin-set post-install. Mirrors
    ``test_frontend_url.py``'s ``_upsert_tenant_config`` helper.
    """
    result = await db.execute(select(TenantConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(tenant_name="Test", app_display_name="Test")
        db.add(cfg)
        await db.flush()
    return cfg


async def _ensure_tenant_config_committed(session_factory: async_sessionmaker) -> None:
    async with session_factory() as s:
        result = await s.execute(select(TenantConfig).limit(1))
        cfg = result.scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(tenant_name="Test", app_display_name="Test")
            s.add(cfg)
            await s.commit()


async def _make_local_admin_user(db: AsyncSession) -> User:
    """An ``auth_source=local`` admin user — what ``set_auth_sources``'s
    'local' guard (``count_admins_able_to_sign_in``) counts. Mirrors
    ``test_tenant_config_service.py``'s helper of the same name."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"local-admin-{uid}@test.local",
        display_name="Local Admin",
        role="admin",
        auth_source="local",
        active=True,
        password_hash="not-a-real-hash",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_committed_local_admin_user(session_factory: async_sessionmaker) -> User:
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-local-admin-{uid}@test.local",
            display_name="Committed Local Admin",
            role="admin",
            auth_source="local",
            active=True,
            password_hash="not-a-real-hash",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _delete_committed_user(session_factory: async_sessionmaker, user: User) -> None:
    """Cleanup for the committed-session helpers above — these rows are NOT rolled back like the
    ``db``
    fixture's, so a local admin left lying around after one test can
    silently satisfy ANOTHER test's 'at least one active local admin'
    guard check, or collide on the ``is_bootstrap_admin`` partial unique
    index if a later test also creates one."""
    async with session_factory() as s:
        await s.execute(sa_delete(User).where(User.id == user.id))
        await s.commit()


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
# 1. Read tool: get_tenant_config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_tenant_config_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)

    tool = get_admin_tool("get_tenant_config")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload.app_display_name

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "get_tenant_config"
    assert rows[0].payload["status"] == "success"


def test_get_tenant_config_read_tool_does_not_declare_on_success_ui():
    """Reads must never auto-navigate."""
    tool = get_admin_tool("get_tenant_config")
    assert tool is not None
    assert tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 2. Registration: the mutating tool
# ---------------------------------------------------------------------------


def test_update_tenant_config_tool_is_registered_mutating():
    tool = get_admin_tool("update_tenant_config")
    assert tool is not None
    assert tool.mutating is True


def test_update_tenant_config_tool_declares_on_success_ui_navigate_to_branding_page():
    tool = get_admin_tool("update_tenant_config")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui.navigate == "/admin/branding"


# ---------------------------------------------------------------------------
# 3. update_tenant_config: input schema excludes OIDC/deployment fields
# ---------------------------------------------------------------------------


def test_update_tenant_config_tool_input_schema_excludes_auth_and_deployment_fields():
    """The tool's JSON schema must not even name oidc_*/public_url/frontend_url —
    those are install-time auth/deployment settings, never chat-editable."""
    tool = get_admin_tool("update_tenant_config")
    assert tool is not None

    schema = tool.input_model.model_json_schema()
    properties = schema.get("properties", {})

    excluded_fields = {
        "oidc_issuer",
        "oidc_client_id",
        "oidc_scopes",
        "oidc_audience",
        "public_url",
        "frontend_url",
        "tenant_name",
        "min_app_version",
    }
    assert not (excluded_fields & properties.keys()), (
        f"tool schema must not declare {excluded_fields & properties.keys()}"
    )

    # Sanity: the allowed branding/operational fields ARE present.
    allowed_fields = {
        "app_display_name",
        "logo_url",
        "primary_color",
        "welcome_message",
        "support_email",
        "conversation_retention_days",
        "detailed_view_mode",
    }
    assert allowed_fields <= properties.keys()


# ---------------------------------------------------------------------------
# 4. update_tenant_config: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_tenant_config_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    await _ensure_tenant_config_committed(session_factory)

    tool = get_admin_tool("update_tenant_config")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {"welcome_message": "Welcome via tool"},
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.welcome_message == "Welcome via tool"

    async with session_factory() as s:
        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "update_tenant_config"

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
        assert action_rows[0].confirmed_payload["welcome_message"] == "Welcome via tool"
        assert action_rows[0].status == "confirmed"
        # The audit payload must never carry an OIDC/deployment key —
        # they were never on the tool's input schema in the first place.
        assert "oidc_issuer" not in action_rows[0].confirmed_payload
        assert "public_url" not in action_rows[0].confirmed_payload


@pytest.mark.asyncio
async def test_update_tenant_config_tool_declined_via_confirm_cb_changes_nothing(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    tool = get_admin_tool("update_tenant_config")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"welcome_message": "should never be set"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    from backend.services.tenant_config import get_tenant_config

    refetched = await get_tenant_config()
    assert refetched.welcome_message != "should never be set"

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.asyncio
async def test_update_tenant_config_tool_invalid_retention_days_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("update_tenant_config")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"conversation_retention_days": 1},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"


# ---------------------------------------------------------------------------
# 5. set_auth_sources tool
# ---------------------------------------------------------------------------


def test_set_auth_sources_tool_is_registered_mutating():
    tool = get_admin_tool("set_auth_sources")
    assert tool is not None
    assert tool.mutating is True


def test_set_auth_sources_tool_declares_on_success_ui_navigate_to_system_page():
    tool = get_admin_tool("set_auth_sources")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui.navigate == "/admin/system"


@pytest.mark.asyncio
async def test_set_auth_sources_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    local_admin = await _make_committed_local_admin_user(session_factory)
    await _ensure_tenant_config_committed(session_factory)

    try:
        tool = get_admin_tool("set_auth_sources")
        assert tool is not None

        audit_event_id = uuid.uuid4()
        ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

        before = asyncio.all_tasks()
        result = await run_admin_tool(
            tool,
            {"auth_sources": "local"},
            actor=admin,
            audit_ctx=ctx,
            confirmed=True,
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

        assert result.status == "success"
        assert result.payload.auth_sources == TenantAuthSources.LOCAL

        async with session_factory() as s:
            trace_rows = await _trace_rows(s, audit_event_id)
            assert len(trace_rows) == 1
            assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
            assert trace_rows[0].payload["status"] == "success"
            assert trace_rows[0].payload["tool"] == "set_auth_sources"

            # This
            # ``action_rows`` check used to live in the ``finally:`` block
            # below, AFTER ``s`` had already gone out of the ``async with``
            # scope that opened it. Calling ``s.execute(...)`` on that
            # already-closed session silently opened a SECOND, brand-new
            # connection (``AsyncSession`` reopens lazily rather than
            # raising) whose transaction was then never committed, rolled
            # back, or closed — a real "idle in transaction" leak, not
            # just a leaked *engine* — that went on to hold a lock this
            # module's own ``_clean_slate`` (or, worse, a LATER test file's)
            # TRUNCATE could block on forever. Moved inside the SAME
            # ``async with`` block as the trace-row assertions above so it
            # shares the one properly-scoped, properly-closed session.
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
            assert action_rows[0].confirmed_payload == {"auth_sources": "local"}
            assert action_rows[0].status == "confirmed"
    finally:
        await _delete_committed_user(session_factory, local_admin)


@pytest.mark.asyncio
async def test_set_auth_sources_tool_declined_via_confirm_cb_changes_nothing(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    tool = get_admin_tool("set_auth_sources")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"auth_sources": "both"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    from backend.services.tenant_config import get_tenant_config

    refetched = await get_tenant_config()
    assert refetched.auth_sources != TenantAuthSources.BOTH

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.asyncio
async def test_set_auth_sources_tool_guard_rail_conflict_returns_clean_error(db):
    """'oidc' with no oidc_issuer configured is a guard-rail ConflictError
    (409 over REST) — the wrapper must map it to a clean ``error`` result,
    not let it propagate as an unhandled exception."""
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    tool = get_admin_tool("set_auth_sources")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"auth_sources": "oidc"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
