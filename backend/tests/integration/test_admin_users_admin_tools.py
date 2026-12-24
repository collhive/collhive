"""Integration tests for the admin Users domain's Admin Control tools.

Covers ``list_users`` (read) and
the six mutating, confirm-gated tools (``create_user``,
``reset_user_credential``, ``deactivate_user``, ``reactivate_user``,
``change_user_role``, ``delete_user``; ``set_user_debug``). No LLM/agent loop involved — calls
``run_admin_tool`` directly, same as every other admin-tool test file.

Also pins the "never logged" requirement for the one-time setup link:
``run_admin_tool``'s success-path trace event carries only the call's
``args``, never the handler's return payload — the dedicated test below
proves the link is absent from every ``audit_trace_events`` row a
``create_user``/``reset_user_credential`` call writes.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.auth.dev import get_or_create_dev_admin
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AuthSource,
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


async def _make_committed_local_admin_user(session_factory: async_sessionmaker) -> User:
    """A ``local``-auth-source, admin-role, PASSWORD-SET committed user
    — unlike
    ``_make_committed_admin_user`` above (SSO, no password), this one
    actually satisfies ``_auth_shared.count_admins_able_to_sign_in`` under
    the default (no-tenant-config-row -> ``auth_sources='local'``)
    fallback, so it stays a genuine "other admin" for the zero-active-
    admin guard now that the guard is auth_sources-aware."""
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-local-admin-{uid}@test.local",
            display_name="Committed Local Admin",
            role="admin",
            auth_source=AuthSource.LOCAL,
            active=True,
            password_hash="argon2-fake-hash",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_role(db: AsyncSession, *, is_admin: bool = False) -> str:
    """The ``users.role`` value — roles are a fixed enum."""
    return "admin" if is_admin else "user"


async def _make_committed_role(session_factory: async_sessionmaker) -> str:
    """The ``users.role`` value — roles are a fixed enum."""
    return "user"


async def _make_local_user(
    db: AsyncSession, *, role: str, password_hash: str | None = None
) -> User:
    user = User(
        email=f"local-{uuid.uuid4()}@test.local",
        display_name="Local User",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=True,
        password_hash=password_hash,
    )
    db.add(user)
    await db.flush()
    return user


async def _neutralize_other_admins(db: AsyncSession) -> None:
    """See ``test_admin_users_service.py``'s identical helper — deactivates
    every currently active admin-role user WITHIN this test's own
    (rolled-back) transaction only, isolating the zero-active-admin
    lockout guard test below from committed admin+role pairs left behind
    by other tests/suites."""
    await db.execute(sa_update(User).where(User.role == "admin").values(active=False))


async def _make_committed_local_user(session_factory: async_sessionmaker, *, role: str) -> User:
    async with session_factory() as s:
        user = User(
            email=f"local-{uuid.uuid4()}@test.local",
            display_name="Local User",
            role=role,
            auth_source=AuthSource.LOCAL,
            active=True,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _ensure_tenant_config(session_factory: async_sessionmaker) -> None:
    async with session_factory() as s:
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            s.add(
                TenantConfig(
                    tenant_name="Test",
                    app_display_name="Test",
                    public_url="https://collhive.example.com",
                )
            )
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
# 1. Read tool: list_users
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)

    tool = get_admin_tool("list_users")
    assert tool is not None
    assert tool.mutating is False
    assert tool.on_success_ui is None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    ids = {row.id for row in result.payload.items}
    assert target.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "list_users"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_list_users_tool_applies_filters(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)

    tool = get_admin_tool("list_users")
    result = await _run_and_drain(
        tool,
        {"search": target.email, "role": role, "auth_source": "local", "active": True},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )

    assert result.status == "success"
    assert {row.id for row in result.payload.items} == {target.id}
    assert result.payload.total == 1

    # The role filter is the fixed enum: the same search as
    # 'admin' matches nothing.
    other = await _run_and_drain(
        tool,
        {"search": target.email, "role": "admin"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert other.status == "success"
    assert other.payload.items == []


@pytest.mark.asyncio
async def test_list_users_tool_hides_dev_seed_user_when_bypass_off(db, monkeypatch):
    """Parity — the list_users tool is a one-line
    adapter over ``backend.services.admin_users.list_users``, so it
    inherits that service's own dev-seed filter (exhaustively tested in
    test_admin_users_service.py) without any tool-level filtering code of
    its own."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)

    tool = get_admin_tool("list_users")
    result = await _run_and_drain(
        tool,
        {"search": dev_user.email},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )

    assert result.status == "success"
    assert result.payload.items == []
    assert result.payload.total == 0


# ---------------------------------------------------------------------------
# 2. Registration: the six mutating Users tools
# ---------------------------------------------------------------------------


def test_mutating_users_tools_are_registered_mutating():
    for name in (
        "create_user",
        "reset_user_credential",
        "deactivate_user",
        "reactivate_user",
        "change_user_role",
        "delete_user",
        "set_user_debug",
        "set_user_detail_level",
        "set_user_usage_visibility",
    ):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


# ---------------------------------------------------------------------------
# 3. create_user: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_user_tool_confirmed_executes_via_service_and_dual_audits(session_factory):
    await _ensure_tenant_config(session_factory)
    admin = await _make_committed_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    tool = get_admin_tool("create_user")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)
    email = f"tool-created-{uuid.uuid4()}@test.local"

    result = await _run_and_drain(
        tool,
        {"email": email, "display_name": "Tool Created", "role": role},
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload.user.email == email
    assert "/setup/" in result.payload.setup_link
    new_user_id = result.payload.user.id

    async with session_factory() as s:
        persisted = await s.get(User, new_user_id)
        assert persisted is not None

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_CREATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["user_id"] == str(new_user_id)
        assert action_rows[0].status == "confirmed"

        trace_rows = await _trace_rows(s, audit_event_id)
        assert any(r.event_type == TraceEventType.TOOL_RESULT for r in trace_rows)


@pytest.mark.asyncio
async def test_create_user_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    tool = get_admin_tool("create_user")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)
    email = f"should-never-exist-{uuid.uuid4()}@test.local"

    before_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()

    result = await _run_and_drain(
        tool,
        {"email": email, "display_name": "Nope", "role": role},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    assert after_count == before_count

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.asyncio
async def test_create_user_tool_with_no_confirm_cb_blocks_outright(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    tool = get_admin_tool("create_user")

    before_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()

    result = await _run_and_drain(
        tool,
        {
            "email": f"blocked-{uuid.uuid4()}@test.local",
            "display_name": "Blocked",
            "role": role,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )

    assert result.status == "confirm_required"
    after_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    assert after_count == before_count


# ---------------------------------------------------------------------------
# The one-time link is never logged into audit_trace_events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_link_never_appears_in_trace_events(session_factory):
    await _ensure_tenant_config(session_factory)
    admin = await _make_committed_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)

    create_tool = get_admin_tool("create_user")
    reset_tool = get_admin_tool("reset_user_credential")

    create_event_id = uuid.uuid4()
    create_result = await _run_and_drain(
        create_tool,
        {
            "email": f"linktest-{uuid.uuid4()}@test.local",
            "display_name": "Link Test",
            "role": role,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=create_event_id),
        confirmed=True,
    )
    assert create_result.status == "success"
    created_link = create_result.payload.setup_link
    created_token = created_link.rsplit("/", 1)[-1]

    reset_event_id = uuid.uuid4()
    reset_result = await _run_and_drain(
        reset_tool,
        {"user_id": str(target.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=reset_event_id),
        confirmed=True,
    )
    assert reset_result.status == "success"
    reset_link = reset_result.payload.setup_link
    reset_token = reset_link.rsplit("/", 1)[-1]

    async with session_factory() as s:
        create_rows = await _trace_rows(s, create_event_id)
        reset_rows = await _trace_rows(s, reset_event_id)

        for row in create_rows + reset_rows:
            payload_str = str(row.payload)
            assert created_token not in payload_str
            assert reset_token not in payload_str
            assert "/setup/" not in payload_str

        # Also confirm the audit_admin_actions row (the OTHER audit write
        # these mutations produce) never carries the link either.
        actions = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type.in_(
                            [
                                AdminActionType.USER_CREATED.value,
                                AdminActionType.USER_CREDENTIAL_RESET.value,
                            ]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for action in actions:
            payload_str = str(action.confirmed_payload)
            assert created_token not in payload_str
            assert reset_token not in payload_str
            assert "/setup/" not in payload_str


# ---------------------------------------------------------------------------
# 4. deactivate_user / reactivate_user / change_user_role / delete_user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivate_user_tool_confirmed_executes_and_audits(session_factory):
    # A real local admin, not the SSO stub — see
    # _make_committed_local_admin_user's own docstring.
    admin = await _make_committed_local_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)
    tool = get_admin_tool("deactivate_user")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload.active is False

    async with session_factory() as s:
        assert (await s.get(User, target.id)).active is False
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_DEACTIVATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_deactivate_user_tool_refuses_when_it_would_leave_zero_active_admins(db):
    """Tool-level pin, mirroring
    test_change_user_role_tool_refuses_when_it_would_leave_zero_active_admins
    above -- the service-layer guard itself is exhaustively tested in
    test_admin_users_service.py; this proves the `deactivate_user` TOOL
    surfaces the identical ConflictError message."""
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(
        db, role=admin_role, password_hash="argon2-fake-hash"
    )  # the only active admin now
    caller = await _make_local_user(db, role=non_admin_role)
    tool = get_admin_tool("deactivate_user")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id)},
        actor=caller,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "active admin" in result.error.lower()

    persisted = await db.get(User, target.id)
    assert persisted.active is True  # unchanged


@pytest.mark.asyncio
async def test_reactivate_user_tool_confirmed_executes_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    async with session_factory() as s:
        target = User(
            email=f"inactive-{uuid.uuid4()}@test.local",
            display_name="Inactive",
            role=role,
            auth_source=AuthSource.LOCAL,
            active=False,
        )
        s.add(target)
        await s.commit()
        await s.refresh(target)
    tool = get_admin_tool("reactivate_user")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload.active is True

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_REACTIVATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_change_user_role_tool_confirmed_executes_and_audits(session_factory):
    # See test_deactivate_user_tool_confirmed_executes_and_audits' own comment.
    admin = await _make_committed_local_admin_user(session_factory)
    target = await _make_committed_local_user(session_factory, role="user")
    tool = get_admin_tool("change_user_role")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id), "role": "admin"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload.role == "admin"

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_ROLE_CHANGED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_change_user_role_tool_refuses_when_it_would_leave_zero_active_admins(db):
    """Tool-level pin for the service-layer
    guard is exhaustively tested in test_admin_users_service.py; this one
    test proves the tool inherits it (the tool is a one-line adapter over
    the same service call, so this is a thin, high-value check, not
    duplication)."""
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    # A REAL way in (password set): without a password (or a live setup link) target
    # would already NOT count before this action, and the guard's fix
    # correctly lets an action through when it isn't what causes the
    # zero-admin state — so this test needs target to genuinely be the
    # platform's one counting admin for the guard to have anything to do.
    target = await _make_local_user(
        db, role=admin_role, password_hash="argon2-fake-hash"
    )  # the only active admin now
    caller = await _make_local_user(db, role=non_admin_role)
    tool = get_admin_tool("change_user_role")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id), "role": non_admin_role},
        actor=caller,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "active admin" in result.error.lower()

    persisted = await db.get(User, target.id)
    assert persisted.role == admin_role  # unchanged


@pytest.mark.asyncio
async def test_change_user_role_tool_refuses_dev_seed_user_as_target(db, monkeypatch):
    """Parity — demoting the dev-bypass seed user (always an admin)
    is refused through the tool too, since it is a one-line
    adapter over the same service function."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    tool = get_admin_tool("change_user_role")

    result = await _run_and_drain(
        tool,
        {"user_id": str(dev_user.id), "role": "user"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "always an admin" in result.error.lower()

    persisted = await db.get(User, dev_user.id)
    assert persisted.role == "admin"  # unchanged


@pytest.mark.asyncio
async def test_delete_user_tool_confirmed_executes_and_audits(session_factory):
    # See test_deactivate_user_tool_confirmed_executes_and_audits' own comment.
    admin = await _make_committed_local_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)
    tool = get_admin_tool("delete_user")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload == {"deleted": True, "user_id": str(target.id)}

    async with session_factory() as s:
        assert await s.get(User, target.id) is None
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_DELETED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_delete_user_tool_refuses_when_it_would_leave_zero_active_admins(db):
    """Tool-level pin, mirroring
    test_change_user_role_tool_refuses_when_it_would_leave_zero_active_admins
    above -- proves the `delete_user` TOOL surfaces the identical
    ConflictError message the service-layer guard raises."""
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(
        db, role=admin_role, password_hash="argon2-fake-hash"
    )  # the only active admin now
    caller = await _make_local_user(db, role=non_admin_role)
    tool = get_admin_tool("delete_user")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id)},
        actor=caller,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "active admin" in result.error.lower()

    persisted = await db.get(User, target.id)
    assert persisted is not None  # unchanged, still there


@pytest.mark.asyncio
async def test_delete_user_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    tool = get_admin_tool("delete_user")
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    still_there = await db.get(User, target.id)
    assert still_there is not None

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


# ---------------------------------------------------------------------------
# 5. set_user_debug — same service function as the endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_user_debug_tool_confirmed_executes_and_audits(session_factory):
    admin = await _make_committed_local_admin_user(session_factory)
    target = await _make_committed_local_user(session_factory, role="user")
    tool = get_admin_tool("set_user_debug")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id), "debug_enabled": True},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload.debug_enabled is True

    async with session_factory() as s:
        assert (await s.get(User, target.id)).debug_enabled is True
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_DEBUG_ENABLED_CHANGED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].confirmed_payload["previous_debug_enabled"] is False
        assert rows[0].confirmed_payload["debug_enabled"] is True


@pytest.mark.asyncio
async def test_set_user_debug_tool_declined_via_confirm_cb_changes_nothing(db):
    admin = await _make_admin_user(db)
    target = await _make_local_user(db, role="user")
    tool = get_admin_tool("set_user_debug")
    calls: list = []

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id), "debug_enabled": True},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_make_confirm_cb(False, calls),
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    assert (await db.get(User, target.id)).debug_enabled is False
    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


# ---------------------------------------------------------------------------
# set_user_usage_visibility - same service function as the endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_user_usage_visibility_tool_confirmed_executes_and_audits(session_factory):
    admin = await _make_committed_local_admin_user(session_factory)
    target = await _make_committed_local_user(session_factory, role="user")
    tool = get_admin_tool("set_user_usage_visibility")

    result = await _run_and_drain(
        tool,
        {
            "user_id": str(target.id),
            "show_model": True,
            "show_tokens": False,
            "show_cost": True,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    assert result.payload.usage.model_dump() == {"model": True, "tokens": False, "cost": True}
    async with session_factory() as s:
        row = await s.get(User, target.id)
        assert (row.usage_show_model, row.usage_show_tokens, row.usage_show_cost) == (
            True,
            False,
            True,
        )
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type
                        == AdminActionType.USER_USAGE_VISIBILITY_CHANGED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].confirmed_payload["previous_usage"] == {
            "model": False,
            "tokens": False,
            "cost": False,
        }
        assert rows[0].confirmed_payload["usage"] == {"model": True, "tokens": False, "cost": True}


@pytest.mark.asyncio
async def test_set_user_usage_visibility_tool_declined_changes_nothing(db):
    admin = await _make_admin_user(db)
    target = await _make_local_user(db, role="user")
    tool = get_admin_tool("set_user_usage_visibility")
    calls: list = []

    result = await _run_and_drain(
        tool,
        {
            "user_id": str(target.id),
            "show_model": False,
            "show_tokens": True,
            "show_cost": False,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_make_confirm_cb(False, calls),
    )

    assert result.status == "declined"
    assert calls
    assert (await db.get(User, target.id)).usage_show_tokens is False


# ---------------------------------------------------------------------------
# set_user_detail_level - same service function as the endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_user_detail_level_tool_confirmed_executes_and_audits(session_factory):
    admin = await _make_committed_local_admin_user(session_factory)
    target = await _make_committed_local_user(session_factory, role="user")
    tool = get_admin_tool("set_user_detail_level")

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id), "detail_level": "technical"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "success"
    async with session_factory() as s:
        assert (await s.get(User, target.id)).detail_level == "technical"
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.USER_DETAIL_LEVEL_CHANGED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_set_user_detail_level_tool_declined_changes_nothing(db):
    admin = await _make_admin_user(db)
    target = await _make_local_user(db, role="user")
    tool = get_admin_tool("set_user_detail_level")
    calls: list = []

    result = await _run_and_drain(
        tool,
        {"user_id": str(target.id), "detail_level": "plain"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_make_confirm_cb(False, calls),
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    assert (await db.get(User, target.id)).detail_level is None
    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []
