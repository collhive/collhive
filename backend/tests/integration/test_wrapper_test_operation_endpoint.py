"""Integration tests for the admin wrapper test-operations endpoint.

Target: POST /api/admin/tools/api-wrappers/{wrapper_id}/operations/{op_name}/test
(backend/api/admin/api_wrappers.py::test_operation).

Covers:
  1. 412 not_connected — the acting admin has no OAuth token for the wrapper's
     mcp_server (auth_type="oauth", no oauth_tokens row) → 412 with
     {"error": "not_connected", "wrapper_name": ...}. Headline behaviour.
     (No "connection_url" — dropped, there is no admin-portal
     "connect your account" page to point at.)
  2. Happy path — with `dispatch_operation` MOCKED to succeed, the endpoint
     appends a row to api_wrapper_operation_tests (status='success') AND
     writes an audit_admin_actions row (action_type='wrapper_operation_tested').
  3. Failed dispatch — `dispatch_operation` mocked to return a FAILED
     DispatchResult (see the note below) still records a
     status='failed' health row and returns 200 with a structured failure,
     never a 500.
  4. Non-admin caller → 403 (real get_admin_user dependency, not overridden).
  5. Unknown wrapper / unknown operation → 404.

The failed-dispatch case is not modelled as "dispatch_operation mocked to raise
WrapperDispatchError". Reading
backend/api_wrappers/runtime.py::dispatch_operation, its own docstring says
"Never raises; errors are captured in DispatchResult.error_message" — it
already catches every transport error and returns a FAILED DispatchResult,
and the endpoint has no try/except around the call (it just awaits and reads
`.success`). Mocking dispatch_operation to actually *raise* would produce an
unhandled exception → a real 500, contradicting the "not a 500"
rule above. So the failed-dispatch test mocks dispatch_operation to *return*
`DispatchResult(success=False, error_message=...)`, matching its real
contract — this is what "failed dispatch" means for a caller of this
function in production.

Audit-row verification note (matches test_admin_automation_blocks.py's convention):
`write_admin_action` is fire-and-forget (`asyncio.create_task`, its own DB session via
`backend.telemetry.writer.AsyncSessionLocal`, patched session-wide by
conftest.py to a fresh *committing* engine against the test DB — NOT the
rolled-back-transaction session some other test files use). For its insert to
succeed, the referenced admin_user_id must be a REAL, COMMITTED row — so
this file does NOT use the rolled-back-transaction `db` fixture pattern.
Every fixture here commits for real (via a fresh `session_factory` per test,
mirroring test_local_dispatch.py); a `_drain()` helper awaits the scheduled
background task before asserting on the audit row. No exemption from
migration/schema wipe: the session-scoped `applied_migrations` fixture below
still drops+recreates `public` once for this file, same as every other
integration test file.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api_wrappers.runtime import DispatchResult
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.api_wrappers import ApiWrapper, ApiWrapperOperationTest
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Committed session factory (fresh engine per test)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _drain() -> None:
    """Let scheduled fire-and-forget background tasks (write_admin_action) finish."""
    for _ in range(10):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _make_committed_user(session_factory: async_sessionmaker, *, is_admin: bool) -> User:
    uid = uuid.uuid4()
    async with session_factory() as session:
        await session.flush()
        user = User(
            email=f"user-{uid}@test.local",
            display_name="Test User",
            sso_subject=f"sub-{uid}",
            role="admin" if is_admin else "user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _make_committed_wrapper(
    session_factory: async_sessionmaker,
    *,
    auth_type: str | None,
    operations: list[dict],
) -> tuple[McpServer, ApiWrapper]:
    async with session_factory() as session:
        server = McpServer(
            display_name=f"Test Wrapper Server {uuid.uuid4().hex[:8]}",
            base_url="https://api.example.com",
            kind="wrapper",
            auth_type=auth_type,
            capability_manifest={"tools": [{"name": o["name"]} for o in operations]},
        )
        session.add(server)
        await session.flush()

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
        session.add(wrapper)
        await session.commit()
        await session.refresh(server)
        await session.refresh(wrapper)
        return server, wrapper


def _op(name: str = "list-items") -> dict:
    return {
        "name": name,
        "description": "",
        "method": "GET",
        "path": "/items",
        "parameters": [],
        "response_shape": None,
        "enabled": True,
    }


def _make_app(user: User, session_factory: async_sessionmaker):
    """Only overrides get_current_user — get_admin_user runs FOR REAL.

    The override reads the caller's COMMITTED ``users.role`` and builds the
    Actor from it (`make_actor(user, is_admin=None)` derives every field, including
    `is_admin`, from the row), so `get_admin_user`'s 403/200 outcome is
    decided by real DB state — not by a boolean this test handed itself.
    Admin authorization is genuinely exercised here, unlike
    the create/patch wrapper CRUD tests, which bypass the gate."""
    app = create_app()

    async def override_user():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = override_user
    return app


# ---------------------------------------------------------------------------
# Case 1 — 412 not_connected (headline behaviour)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_not_connected_returns_412(session_factory):
    admin = await _make_committed_user(session_factory, is_admin=True)
    server, wrapper = await _make_committed_wrapper(
        session_factory, auth_type="oauth", operations=[_op("list-items")]
    )
    app = _make_app(admin, session_factory)

    # No oauth_tokens row exists for (admin, server) — the token is omitted.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/tools/api-wrappers/{wrapper.id}/operations/list-items/test",
            json={"arguments": {}},
        )

    assert resp.status_code == 412, resp.text
    body = resp.json()["detail"]
    assert body["error"] == "not_connected"
    # No admin-portal "connect" destination exists — the payload must
    # not hand clients a URL for a page that was never built.
    assert "connection_url" not in body


@pytest.mark.asyncio
async def test_not_connected_does_not_record_a_test_row(session_factory):
    """A 412 short-circuits before dispatch — no health-log row should appear."""
    admin = await _make_committed_user(session_factory, is_admin=True)
    server, wrapper = await _make_committed_wrapper(
        session_factory, auth_type="oauth", operations=[_op("list-items")]
    )
    app = _make_app(admin, session_factory)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/tools/api-wrappers/{wrapper.id}/operations/list-items/test",
            json={"arguments": {}},
        )
    assert resp.status_code == 412

    async with session_factory() as session:
        result = await session.execute(
            select(ApiWrapperOperationTest).where(ApiWrapperOperationTest.wrapper_id == wrapper.id)
        )
        rows = result.scalars().all()
    assert rows == []


# ---------------------------------------------------------------------------
# Case 2 — happy path: dispatch_operation mocked to succeed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_successful_test_records_health_row_and_audit_row(session_factory):
    admin = await _make_committed_user(session_factory, is_admin=True)
    server, wrapper = await _make_committed_wrapper(
        session_factory, auth_type=None, operations=[_op("list-items")]
    )
    app = _make_app(admin, session_factory)

    mock_result = DispatchResult(
        success=True, response={"items": [1, 2, 3]}, latency_ms=42, error_message=None
    )
    with patch(
        "backend.services.api_wrappers.dispatch_operation",
        new=AsyncMock(return_value=mock_result),
    ) as mock_dispatch:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/admin/tools/api-wrappers/{wrapper.id}/operations/list-items/test",
                json={"arguments": {"q": "x"}},
            )
        await _drain()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "success"
    assert body["latency_ms"] == 42
    assert body["error_message"] is None
    mock_dispatch.assert_awaited_once()

    # 1. api_wrapper_operation_tests row (health log)
    async with session_factory() as session:
        result = await session.execute(
            select(ApiWrapperOperationTest).where(ApiWrapperOperationTest.wrapper_id == wrapper.id)
        )
        test_rows = result.scalars().all()
    assert len(test_rows) == 1
    assert test_rows[0].status == "success"
    assert test_rows[0].operation_name == "list-items"
    assert test_rows[0].tested_by_user_id == admin.id
    assert test_rows[0].latency_ms == 42

    # 2. audit_admin_actions row (the TRUE admin-action audit trail)
    async with session_factory() as session:
        result = await session.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == "wrapper_operation_tested",
            )
        )
        action_rows = result.scalars().all()
    assert len(action_rows) == 1
    assert action_rows[0].status == "confirmed"
    assert action_rows[0].confirmed_payload["wrapper_id"] == str(wrapper.id)
    assert action_rows[0].confirmed_payload["operation_name"] == "list-items"


# ---------------------------------------------------------------------------
# Case 3 — failed dispatch: structured failure, not a 500
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_dispatch_records_red_health_row_not_500(session_factory):
    admin = await _make_committed_user(session_factory, is_admin=True)
    server, wrapper = await _make_committed_wrapper(
        session_factory, auth_type=None, operations=[_op("list-items")]
    )
    app = _make_app(admin, session_factory)

    mock_result = DispatchResult(
        success=False, response=None, latency_ms=17, error_message="HTTP 503 from upstream: boom"
    )
    with patch(
        "backend.services.api_wrappers.dispatch_operation",
        new=AsyncMock(return_value=mock_result),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/admin/tools/api-wrappers/{wrapper.id}/operations/list-items/test",
                json={"arguments": {}},
            )
        await _drain()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "failed"
    assert body["error_message"] == "HTTP 503 from upstream: boom"
    assert body["response_preview"] is None

    async with session_factory() as session:
        result = await session.execute(
            select(ApiWrapperOperationTest).where(ApiWrapperOperationTest.wrapper_id == wrapper.id)
        )
        test_rows = result.scalars().all()
    assert len(test_rows) == 1
    assert test_rows[0].status == "failed"
    assert test_rows[0].error_message == "HTTP 503 from upstream: boom"

    async with session_factory() as session:
        result = await session.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == "wrapper_operation_tested",
            )
        )
        action_rows = result.scalars().all()
    assert len(action_rows) == 1
    assert action_rows[0].status == "failed"


# ---------------------------------------------------------------------------
# Case 4 — non-admin caller rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_admin_caller_rejected(session_factory):
    non_admin = await _make_committed_user(session_factory, is_admin=False)
    server, wrapper = await _make_committed_wrapper(
        session_factory, auth_type=None, operations=[_op("list-items")]
    )
    app = _make_app(non_admin, session_factory)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/tools/api-wrappers/{wrapper.id}/operations/list-items/test",
            json={"arguments": {}},
        )

    assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# Case 5 — not-found paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_wrapper_returns_404(session_factory):
    admin = await _make_committed_user(session_factory, is_admin=True)
    app = _make_app(admin, session_factory)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/tools/api-wrappers/{uuid.uuid4()}/operations/anything/test",
            json={"arguments": {}},
        )

    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_unknown_operation_returns_404(session_factory):
    admin = await _make_committed_user(session_factory, is_admin=True)
    server, wrapper = await _make_committed_wrapper(
        session_factory, auth_type=None, operations=[_op("list-items")]
    )
    app = _make_app(admin, session_factory)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/tools/api-wrappers/{wrapper.id}/operations/does-not-exist/test",
            json={"arguments": {}},
        )

    assert resp.status_code == 404, resp.text
