"""Tests for the OAuth refresh state machine + self-healing scopes.

Covers:

  - `backend/oauth/runtime.py::call_mcp_tool_with_auth` — the token-refresh /
    401-retry-once / insufficient-scope state machine. `test_identity_proxy.py`
    already covers the STORAGE side of item 4 (decrypt/expiry/isolation) — do
    NOT re-cover that here. This file covers the ORCHESTRATION: which branch
    fires for which (token, status, http-status) combination, and that a 401
    triggers exactly one refresh-then-retry, never a loop.
  - `backend/identity/tokens.py::_handle_invalid_grant` / `_handle_transient` —
    exercised for REAL (not mocked) against a real oauth_tokens row, because
    the two headline security assertions for this pass are behavioural, not
    orchestration: invalid_grant DELETES the token row, a transient failure
    does NOT.
  - `backend/oauth/runtime.py::_extract_missing_scopes` / `_handle_insufficient_scope`
    (item 6) — the former is a pure function tested directly; the latter is
    exercised for real against a real DB to assert the audit row + exception.
  - The admin `oauth_scopes` eager-delete-tokens-on-change behaviour
    (`backend/api/admin/mcp_servers.py::patch_mcp_server`), which is item 6's
    "admin config change forces re-consent" half.

Orchestration tests mock the MCP call and the token get/refresh helpers by
patching them where `runtime.py` imports them (patch-where-imported, per
docs/claude-roles/CLAUDE-CODER.md): `get_or_refresh_token`, `_handle_invalid_grant`,
`_handle_transient` are named-imported from `backend.identity.tokens` into
`backend.oauth.runtime`'s namespace, so the patch target is
`backend.oauth.runtime.<name>`; `mcp_client` is imported as a module alias
(`from backend.mcp_client import client as mcp_client`), so the patch target is
`backend.oauth.runtime.mcp_client.call_tool`.

Requires a real PostgreSQL instance with pgcrypto (collhive_test database) for
the real-DB sections; migrations applied once per session.
"""

import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    OauthEventType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AuditOauthEvent
from backend.db.models.identity import User
from backend.identity.tokens import OAuthTransientError, _handle_invalid_grant, _handle_transient
from backend.main import create_app
from backend.mcp_client.client import McpCallError
from backend.oauth.consent import OAuthConsentRequired
from backend.oauth.runtime import (
    _extract_missing_scopes,
    _handle_insufficient_scope,
    call_mcp_tool_with_auth,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db():
    """Per-test rolled-back transaction."""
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


@pytest_asyncio.fixture
async def session_factory():
    """Fresh-engine sessionmaker for tests whose code path commits internally
    (`_handle_invalid_grant`, `_handle_transient`, `write_audit_oauth_event`)."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fake_server(**kwargs) -> McpServer:
    """A plain, never-persisted McpServer attribute container — used only by
    orchestration tests where all DB-touching collaborators are mocked."""
    defaults: dict = dict(
        id=uuid.uuid4(),
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type="oauth",
        oauth_scopes=["read"],
    )
    defaults.update(kwargs)
    return McpServer(**defaults)


def _mcp_error(status_code: int, message: str = "error", headers: dict | None = None):
    return McpCallError(message, status_code=status_code, response_headers=headers or {})


async def _make_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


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


async def _make_oauth_server(
    db: AsyncSession, *, oauth_scopes: list[str] | None = None
) -> McpServer:
    server = McpServer(
        display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="oauth",
        oauth_client_id="client-123",
        oauth_authorize_url="https://idp.example.com/authorize",
        oauth_token_url="https://idp.example.com/token",
        oauth_scopes=oauth_scopes if oauth_scopes is not None else ["read"],
    )
    db.add(server)
    await db.flush()
    await db.execute(
        text(
            "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt('secret-xyz', :key)"
            " WHERE id = :id"
        ),
        {"key": KEY, "id": str(server.id)},
    )
    # The raw UPDATE above bypasses the ORM, so the in-memory identity-mapped
    # object (which a later db.get() in the same session would return as-is)
    # still shows the pre-update value — refresh so callers see it for real.
    await db.refresh(server)
    return server


async def _store_token(
    db: AsyncSession,
    user_id,
    server_id,
    *,
    access: str = "access-plain",
    refresh: str = "refresh-plain",
) -> None:
    await db.execute(
        text(
            "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, refresh_token)"
            " VALUES (:u, :s, pgp_sym_encrypt(:a, :key), pgp_sym_encrypt(:r, :key))"
        ),
        {"u": str(user_id), "s": str(server_id), "a": access, "r": refresh, "key": KEY},
    )


async def _token_row_exists(db: AsyncSession, user_id, server_id) -> bool:
    result = await db.execute(
        text("SELECT 1 FROM oauth_tokens WHERE user_id = :u AND mcp_server_id = :s"),
        {"u": str(user_id), "s": str(server_id)},
    )
    return result.first() is not None


def _make_app(user: User, db: AsyncSession):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


# ===========================================================================
# _extract_missing_scopes — pure function
# ===========================================================================


class TestExtractMissingScopes:
    def test_from_www_authenticate_header(self):
        exc = _mcp_error(
            403,
            "insufficient_scope",
            headers={
                "www-authenticate": (
                    'Bearer error="insufficient_scope", scope="calendar.write mail.send"'
                )
            },
        )
        assert _extract_missing_scopes(exc) == ["calendar.write", "mail.send"]

    def test_from_json_body_scope_field(self):
        exc = _mcp_error(403, '{"error":"insufficient_scope","scope":"read write"}')
        assert _extract_missing_scopes(exc) == ["read", "write"]

    def test_from_json_body_required_scopes_field(self):
        exc = _mcp_error(403, '{"error":"insufficient_scope","required_scopes":["a.b","c.d"]}')
        assert _extract_missing_scopes(exc) == ["a.b", "c.d"]

    def test_dedupes_preserving_order(self):
        exc = _mcp_error(
            403,
            '{"scope":"a b"}',
            headers={"www-authenticate": 'Bearer scope="a b c"'},
        )
        assert _extract_missing_scopes(exc) == ["a", "b", "c"]

    def test_no_scope_info_returns_empty_list(self):
        exc = _mcp_error(403, "insufficient_scope")
        assert _extract_missing_scopes(exc) == []


# ===========================================================================
# call_mcp_tool_with_auth — orchestration (mocked collaborators)
# ===========================================================================


@pytest.mark.asyncio
class TestCallMcpToolWithAuthOrchestration:
    async def test_no_token_raises_consent_required_initial(self):
        server = _fake_server()
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=(None, "no_token")),
            ) as mock_get,
            patch("backend.oauth.runtime.mcp_client.call_tool", new=AsyncMock()) as mock_call,
            pytest.raises(OAuthConsentRequired) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value.reason == "initial"
        mock_get.assert_awaited_once()
        mock_call.assert_not_called()

    async def test_invalid_grant_on_initial_call_routes_to_handler(self):
        server = _fake_server()
        raised = OAuthConsentRequired(server.id, server.display_name, reason="renewal")
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=(None, "invalid_grant")),
            ),
            patch(
                "backend.oauth.runtime._handle_invalid_grant",
                new=AsyncMock(side_effect=raised),
            ) as mock_handle,
            patch("backend.oauth.runtime.mcp_client.call_tool", new=AsyncMock()) as mock_call,
            pytest.raises(OAuthConsentRequired) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value.reason == "renewal"
        mock_handle.assert_awaited_once()
        mock_call.assert_not_called()

    async def test_transient_on_initial_call_routes_to_handler(self):
        server = _fake_server()
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=(None, "transient")),
            ),
            patch(
                "backend.oauth.runtime._handle_transient",
                new=AsyncMock(side_effect=OAuthTransientError("down")),
            ) as mock_handle,
            patch("backend.oauth.runtime.mcp_client.call_tool", new=AsyncMock()) as mock_call,
            pytest.raises(OAuthTransientError),
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        mock_handle.assert_awaited_once()
        mock_call.assert_not_called()

    async def test_happy_path_returns_result_single_call(self):
        server = _fake_server()
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=("tok-1", "ok")),
            ) as mock_get,
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(return_value={"ok": True}),
            ) as mock_call,
        ):
            result = await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {"a": 1})

        assert result == {"ok": True}
        assert mock_get.await_count == 1
        assert mock_call.await_count == 1
        _, kwargs = mock_call.call_args
        assert kwargs["auth_headers"] == {"Authorization": "Bearer tok-1"}

    async def test_401_triggers_exactly_one_refresh_then_retry(self):
        """Headline orchestration assertion: a 401 causes exactly one refresh
        + one retry — never a loop."""
        server = _fake_server()
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(side_effect=[("tok-1", "ok"), ("tok-2", "ok")]),
            ) as mock_get,
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(side_effect=[_mcp_error(401, "unauthorized"), {"ok": True}]),
            ) as mock_call,
        ):
            result = await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert result == {"ok": True}
        assert mock_get.await_count == 2
        assert mock_call.await_count == 2
        # Second call used the freshly-refreshed token.
        _, second_kwargs = mock_call.call_args_list[1]
        assert second_kwargs["auth_headers"] == {"Authorization": "Bearer tok-2"}

    async def test_non_401_mcp_error_is_reraised_not_swallowed(self):
        server = _fake_server()
        original = _mcp_error(500, "internal server error")
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=("tok-1", "ok")),
            ) as mock_get,
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(side_effect=original),
            ) as mock_call,
            pytest.raises(McpCallError) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value is original
        # No refresh-and-retry attempted for a non-401 error.
        assert mock_get.await_count == 1
        assert mock_call.await_count == 1

    async def test_insufficient_scope_403_on_first_attempt_routes_to_handler(self):
        server = _fake_server()
        exc = _mcp_error(403, "insufficient_scope: missing calendar.write")
        raised = OAuthConsentRequired(server.id, server.display_name, reason="insufficient_scope")
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=("tok-1", "ok")),
            ),
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(side_effect=exc),
            ) as mock_call,
            patch(
                "backend.oauth.runtime._handle_insufficient_scope",
                new=AsyncMock(side_effect=raised),
            ) as mock_handle,
            pytest.raises(OAuthConsentRequired) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value.reason == "insufficient_scope"
        mock_handle.assert_awaited_once()
        called_args = mock_handle.call_args.args
        assert called_args[2] is server
        assert called_args[3] == "tool"
        # No 401 retry loop entered for a scope failure.
        assert mock_call.await_count == 1

    async def test_403_without_insufficient_scope_not_routed_to_scope_handler(self):
        """A generic 403 (not scope-related) must NOT be routed to
        _handle_insufficient_scope — it should re-raise as-is."""
        server = _fake_server()
        exc = _mcp_error(403, "forbidden: no access")
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(return_value=("tok-1", "ok")),
            ),
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(side_effect=exc),
            ),
            patch(
                "backend.oauth.runtime._handle_insufficient_scope", new=AsyncMock()
            ) as mock_handle,
            pytest.raises(McpCallError) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value is exc
        mock_handle.assert_not_called()

    async def test_second_attempt_no_token_after_401_uses_renewal_reason(self):
        """Subtle branch: the FIRST no_token maps to reason='initial', but a
        no_token discovered on the post-401 refresh attempt maps to
        reason='renewal' (different code path, same status string)."""
        server = _fake_server()
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(side_effect=[("tok-1", "ok"), (None, "no_token")]),
            ) as mock_get,
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(side_effect=_mcp_error(401, "unauthorized")),
            ) as mock_call,
            pytest.raises(OAuthConsentRequired) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value.reason == "renewal"
        assert mock_get.await_count == 2
        assert mock_call.await_count == 1

    async def test_insufficient_scope_403_on_retry_after_401_also_routed(self):
        server = _fake_server()
        exc_401 = _mcp_error(401, "unauthorized")
        exc_403 = _mcp_error(403, "insufficient_scope")
        raised = OAuthConsentRequired(server.id, server.display_name, reason="insufficient_scope")
        with (
            patch(
                "backend.oauth.runtime.get_or_refresh_token",
                new=AsyncMock(side_effect=[("tok-1", "ok"), ("tok-2", "ok")]),
            ),
            patch(
                "backend.oauth.runtime.mcp_client.call_tool",
                new=AsyncMock(side_effect=[exc_401, exc_403]),
            ) as mock_call,
            patch(
                "backend.oauth.runtime._handle_insufficient_scope",
                new=AsyncMock(side_effect=raised),
            ) as mock_handle,
            pytest.raises(OAuthConsentRequired) as excinfo,
        ):
            await call_mcp_tool_with_auth(object(), uuid.uuid4(), server, "tool", {})

        assert excinfo.value.reason == "insufficient_scope"
        assert mock_call.await_count == 2
        mock_handle.assert_awaited_once()


# ===========================================================================
# _handle_invalid_grant / _handle_transient — REAL, against a real token row.
# These are THE headline security assertions for this pass: invalid_grant
# deletes the token, a transient failure must NOT.
# ===========================================================================


@pytest.mark.asyncio
async def test_handle_invalid_grant_deletes_token_and_audits(session_factory):
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        await _store_token(db, user.id, server.id)
        await db.commit()
        user_id, server_id = user.id, server.id

    async with session_factory() as db:
        server_obj = await db.get(McpServer, server_id)
        with pytest.raises(OAuthConsentRequired) as excinfo:
            await _handle_invalid_grant(db, user_id, server_obj)

    assert excinfo.value.reason == "renewal"

    async with session_factory() as db:
        # HEADLINE: the token row is gone.
        assert await _token_row_exists(db, user_id, server_id) is False

        audit_row = (
            await db.execute(
                select(AuditOauthEvent).where(
                    AuditOauthEvent.user_id == user_id,
                    AuditOauthEvent.mcp_server_id == server_id,
                )
            )
        ).scalar_one()
        assert audit_row.event_type == OauthEventType.TOKEN_REFRESH_FAILED
        assert audit_row.payload == {"reason": "invalid_grant"}


@pytest.mark.asyncio
async def test_handle_transient_keeps_token_and_audits(session_factory):
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        await _store_token(db, user.id, server.id, access="keep-me-access")
        await db.commit()
        user_id, server_id = user.id, server.id

    async with session_factory() as db:
        server_obj = await db.get(McpServer, server_id)
        with pytest.raises(OAuthTransientError):
            await _handle_transient(db, user_id, server_obj)

    async with session_factory() as db:
        # HEADLINE: the token row is KEPT — a transient IdP outage must never
        # nuke a still-possibly-valid token.
        assert await _token_row_exists(db, user_id, server_id) is True
        decrypted = (
            await db.execute(
                text(
                    "SELECT pgp_sym_decrypt(access_token, :key) FROM oauth_tokens"
                    " WHERE user_id = :u AND mcp_server_id = :s"
                ),
                {"key": KEY, "u": str(user_id), "s": str(server_id)},
            )
        ).scalar_one()
        assert decrypted == "keep-me-access"

        audit_row = (
            await db.execute(
                select(AuditOauthEvent).where(
                    AuditOauthEvent.user_id == user_id,
                    AuditOauthEvent.mcp_server_id == server_id,
                )
            )
        ).scalar_one()
        assert audit_row.event_type == OauthEventType.TOKEN_REFRESH_FAILED
        assert audit_row.payload == {"reason": "transient"}


# ===========================================================================
# _handle_insufficient_scope — REAL (item 6), against a real DB.
# ===========================================================================


@pytest.mark.asyncio
async def test_handle_insufficient_scope_real_audits_and_raises(session_factory):
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db, oauth_scopes=["read"])
        await db.commit()
        user_id, server_id, server_name, server_display = (
            user.id,
            server.id,
            server.display_name,
            server.display_name,
        )

    exc = _mcp_error(
        403,
        "insufficient_scope",
        headers={"www-authenticate": 'Bearer scope="calendar.write"'},
    )

    async with session_factory() as db:
        server_obj = await db.get(McpServer, server_id)
        with pytest.raises(OAuthConsentRequired) as excinfo:
            await _handle_insufficient_scope(db, user_id, server_obj, "send_invite", exc)

    assert excinfo.value.reason == "insufficient_scope"
    assert excinfo.value.mcp_server_id == server_id
    assert excinfo.value.mcp_server_name == server_display

    async with session_factory() as db:
        audit_row = (
            await db.execute(
                select(AuditOauthEvent).where(
                    AuditOauthEvent.user_id == user_id,
                    AuditOauthEvent.mcp_server_id == server_id,
                )
            )
        ).scalar_one()
        assert audit_row.event_type == OauthEventType.OAUTH_MISSING_SCOPE_OBSERVED
        assert audit_row.payload["missing_scopes"] == ["calendar.write"]
        assert audit_row.payload["tool_name"] == "send_invite"
        assert audit_row.payload["server_name"] == server_name
        assert audit_row.payload["currently_configured_scopes"] == ["read"]


# ===========================================================================
# Admin oauth_scopes change eagerly deletes tokens (item 6, admin-side half).
# ===========================================================================


@pytest.mark.asyncio
async def test_admin_scope_change_deletes_existing_tokens(db):
    admin = await _make_admin_user(db)
    server = await _make_oauth_server(db, oauth_scopes=["read"])
    other_user = await _make_user(db)
    await _store_token(db, other_user.id, server.id)
    await db.flush()
    assert await _token_row_exists(db, other_user.id, server.id) is True

    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/tools/mcp-servers/{server.id}",
            json={"oauth_scopes": ["read", "write"]},
        )

    assert resp.status_code == 200
    assert await _token_row_exists(db, other_user.id, server.id) is False


@pytest.mark.asyncio
async def test_admin_patch_without_scope_change_keeps_tokens(db):
    admin = await _make_admin_user(db)
    server = await _make_oauth_server(db, oauth_scopes=["read"])
    other_user = await _make_user(db)
    await _store_token(db, other_user.id, server.id)
    await db.flush()

    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/tools/mcp-servers/{server.id}",
            json={"display_name": "Renamed Server"},
        )

    assert resp.status_code == 200
    # No scope change → tokens must survive (contrast case).
    assert await _token_row_exists(db, other_user.id, server.id) is True
