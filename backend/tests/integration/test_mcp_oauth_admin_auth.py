"""Admin-initiated calls to an OAuth MCP server authenticate as the admin.

A hosted MCP server (GitHub's, for one) answers ``tools/list`` with a 401
unless the request carries a Bearer token. Before the fix every admin-initiated
call to an ``auth_type=oauth`` server — the manifest refresh, Test connection
and the registration fetch — was sent with no ``Authorization`` header, so
such a server could never get a manifest. Now:

  - the refresh and Test connection run as the CALLING ADMIN's own
    ``oauth_tokens`` row, read through ``backend.oauth.runtime.resolve_oauth_token``
    (the chat dispatch's token path — an expired token is refreshed there);
  - with no token stored they answer with the skip reason plus the
    ``needs_admin_oauth_connect`` marker, and ``POST .../connect-my-account``
    starts the existing consent flow for the admin's own account;
  - the background refresher (which acts as no one) skips an OAuth server
    with a logged reason;
  - creating an OAuth server whose ``tools/list`` needs auth succeeds
    without a manifest.

The real ``fetch_manifest`` runs in every test: its upstream is
``FakeToolsListServer(require_bearer=...)`` — 401 without
``Authorization: Bearer <token>``, 200 with it. The IdP (token refresh, code
exchange) is a fake ``httpx`` transport installed only inside the module
that calls it.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.identity.tokens as identity_tokens_module
import backend.oauth.consent as consent_module
from backend import housekeeping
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
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.oauth.consent import OAuthConsentRequired
from backend.oauth.runtime import call_mcp_tool_with_auth
from backend.tests.fixtures.fake_oauth_provider import FakeOAuthProvider
from backend.tests.fixtures.fake_tools_list import FakeToolsListServer, _HttpxWithFakeTransport
from backend.tests.fixtures.oauth_consent import claim_from_callback
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY
TOOLS = {"tools": [{"name": "list_issues", "inputSchema": {"type": "object"}}]}
PUBLIC_URL = "https://collhive.example.com"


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


async def _admin(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _oauth_server(db: AsyncSession, **overrides) -> McpServer:
    fields = dict(
        display_name=f"GitHub {uuid.uuid4().hex[:8]}",
        base_url=f"https://mcp-{uuid.uuid4().hex[:8]}.example.com/mcp/",
        auth_type="oauth",
        oauth_client_id="client-123",
        oauth_authorize_url="https://idp.example.com/authorize",
        oauth_token_url="https://idp.example.com/token",
        oauth_scopes=["repo"],
    )
    fields.update(overrides)
    server = McpServer(**fields)
    db.add(server)
    await db.flush()
    await db.execute(
        text(
            "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt('secret-xyz', :key)"
            " WHERE id = :id"
        ),
        {"key": KEY, "id": str(server.id)},
    )
    await db.refresh(server)
    return server


async def _store_token(
    db: AsyncSession,
    user_id,
    server_id,
    *,
    access: str,
    refresh: str = "refresh-plain",
    expires_at: datetime | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO oauth_tokens"
            " (user_id, mcp_server_id, access_token, refresh_token, expires_at)"
            " VALUES (:u, :s, pgp_sym_encrypt(:a, :key), pgp_sym_encrypt(:r, :key), :exp)"
        ),
        {
            "u": str(user_id),
            "s": str(server_id),
            "a": access,
            "r": refresh,
            "key": KEY,
            "exp": expires_at,
        },
    )


async def _ensure_public_url(db: AsyncSession) -> None:
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        db.add(TenantConfig(tenant_name="T", app_display_name="T", public_url=PUBLIC_URL))
    else:
        cfg.public_url = PUBLIC_URL
    await db.flush()


def _app(user: User):
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _fake_idp(monkeypatch, module, handler) -> list[dict]:
    """Install a fake IdP token endpoint inside *module* only; returns the
    decoded form bodies it received."""
    received: list[dict] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        received.append(form)
        return handler(form)

    monkeypatch.setattr(module, "httpx", _HttpxWithFakeTransport(httpx.MockTransport(_handle)))
    return received


async def _stored(db: AsyncSession, server_id):
    db.expire_all()
    return (
        await db.execute(
            select(McpServer.capability_manifest, McpServer.manifest_refreshed_at).where(
                McpServer.id == server_id
            )
        )
    ).one()


# ---------------------------------------------------------------------------
# The upstream fake itself: 401 without auth, 200 with the Bearer token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unauthenticated_tools_list_is_refused_by_the_fake(monkeypatch):
    from backend.mcp_client.manifest import ManifestFetchError, fetch_manifest

    FakeToolsListServer([TOOLS, TOOLS], require_bearer="tok").install(monkeypatch)
    with pytest.raises(ManifestFetchError, match="HTTP 401"):
        await fetch_manifest("https://mcp.example.com/mcp/")
    assert await fetch_manifest(
        "https://mcp.example.com/mcp/", auth_headers={"Authorization": "Bearer tok"}
    ) == {"tools": TOOLS["tools"]}


# ---------------------------------------------------------------------------
# Refresh / Test connection as an admin who holds a token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_as_admin_with_a_token_sends_bearer_and_stores_the_manifest(db, monkeypatch):
    admin = await _admin(db)
    server = await _oauth_server(db)
    await _store_token(db, admin.id, server.id, access="admin-access-tok")
    fake = FakeToolsListServer([TOOLS], require_bearer="admin-access-tok").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

    assert resp.status_code == 200, resp.text
    assert resp.json()["tool_count"] == 1
    assert [h.get("authorization") for h in fake.headers] == ["Bearer admin-access-tok"]
    manifest, refreshed_at = await _stored(db, server.id)
    assert manifest == {"tools": TOOLS["tools"]}
    assert refreshed_at is not None


@pytest.mark.asyncio
async def test_test_connection_as_admin_with_a_token_is_reachable(db, monkeypatch):
    admin = await _admin(db)
    server = await _oauth_server(db)
    await _store_token(db, admin.id, server.id, access="admin-access-tok")
    fake = FakeToolsListServer([TOOLS], require_bearer="admin-access-tok").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["reachable"] is True
    assert data["tool_count"] == 1
    assert data["needs_admin_oauth_connect"] is False
    assert fake.headers[0]["authorization"] == "Bearer admin-access-tok"


@pytest.mark.asyncio
async def test_another_users_token_is_never_used(db, monkeypatch):
    """Only the ACTING admin's own row counts — an employee's token for the
    same server leaves the admin needing to connect."""
    admin = await _admin(db)
    employee = await _admin(db)
    server = await _oauth_server(db)
    await _store_token(db, employee.id, server.id, access="employee-tok")
    fake = FakeToolsListServer([TOOLS], require_bearer="employee-tok").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")

    assert resp.json()["needs_admin_oauth_connect"] is True
    assert fake.requests == []


# ---------------------------------------------------------------------------
# An expired token is refreshed through the shared path, then sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expired_token_is_refreshed_then_sent(db, monkeypatch):
    admin = await _admin(db)
    server = await _oauth_server(db)
    await _store_token(
        db,
        admin.id,
        server.id,
        access="stale-tok",
        refresh="admin-refresh-tok",
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    idp_requests = _fake_idp(
        monkeypatch,
        identity_tokens_module,
        lambda form: httpx.Response(
            200, json={"access_token": "fresh-tok", "expires_in": 3600, "scope": "repo"}
        ),
    )
    fake = FakeToolsListServer([TOOLS], require_bearer="fresh-tok").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

    assert resp.status_code == 200, resp.text
    assert len(idp_requests) == 1
    assert idp_requests[0]["grant_type"] == "refresh_token"
    assert idp_requests[0]["refresh_token"] == "admin-refresh-tok"
    assert [h.get("authorization") for h in fake.headers] == ["Bearer fresh-tok"]
    manifest, _ = await _stored(db, server.id)
    assert manifest == {"tools": TOOLS["tools"]}


@pytest.mark.asyncio
async def test_rejected_refresh_deletes_the_stale_row_and_asks_to_connect(monkeypatch):
    """invalid_grant on the admin path behaves as on dispatch: the stale row
    is deleted, the failure audited, and the admin asked to (re)connect.

    Committed rows, no ``db`` fixture: the token path rolls its session back
    on a rejected refresh, which in the ``db`` fixture would roll back the
    test's own seeded rows. Also proves the refresh endpoint can still read
    the server after that rollback (it logs the server's name)."""
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            admin = await _admin(s)
            server = await _oauth_server(s)
            await _store_token(
                s,
                admin.id,
                server.id,
                access="stale-tok",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
            await s.commit()
        _fake_idp(
            monkeypatch,
            identity_tokens_module,
            lambda form: httpx.Response(400, json={"error": "invalid_grant"}),
        )
        fake = FakeToolsListServer([TOOLS], require_bearer="stale-tok").install(monkeypatch)

        async with _client(_app(admin)) as client:
            resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"]["code"] == "needs_admin_oauth_connect"
        assert fake.requests == []
        async with maker() as s:
            remaining = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM oauth_tokens"
                        " WHERE user_id = :u AND mcp_server_id = :s"
                    ),
                    {"u": str(admin.id), "s": str(server.id)},
                )
            ).scalar_one()
            assert remaining == 0
            events = (
                await s.execute(
                    select(AuditOauthEvent.event_type, AuditOauthEvent.payload).where(
                        AuditOauthEvent.user_id == admin.id,
                        AuditOauthEvent.mcp_server_id == server.id,
                    )
                )
            ).all()
            assert [(e, p) for e, p in events] == [
                (OauthEventType.TOKEN_REFRESH_FAILED, {"reason": "invalid_grant"})
            ]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# No token: skip reason plus needs_admin_oauth_connect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_without_a_token_answers_400_with_the_connect_marker(db, monkeypatch):
    admin = await _admin(db)
    server = await _oauth_server(db)
    fake = FakeToolsListServer([TOOLS], require_bearer="any").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "needs_admin_oauth_connect"
    assert "connect your own account" in detail["message"]
    assert fake.requests == []
    manifest, refreshed_at = await _stored(db, server.id)
    assert manifest is None
    assert refreshed_at is None


@pytest.mark.asyncio
async def test_test_connection_without_a_token_returns_the_connect_marker(db, monkeypatch):
    admin = await _admin(db)
    server = await _oauth_server(db)
    fake = FakeToolsListServer([TOOLS], require_bearer="any").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["reachable"] is False
    assert data["needs_admin_oauth_connect"] is True
    assert data["needs_admin_credential"] is False
    assert "connect your own account" in data["error"]
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Connect your account — the existing consent flow, as the admin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_then_retry_refresh_round_trip(db, monkeypatch):
    """No token → Connect (authorize URL) → the callback completes, the portal
    claims the result as the ADMIN → the retried refresh succeeds
    with the admin's own token."""
    admin = await _admin(db)
    server = await _oauth_server(db)
    await _ensure_public_url(db)
    exchanges = _fake_idp(
        monkeypatch,
        consent_module,
        lambda form: httpx.Response(
            200,
            json={"access_token": "connected-tok", "refresh_token": "r", "expires_in": 3600},
        ),
    )
    fake = FakeToolsListServer([TOOLS], require_bearer="connected-tok").install(monkeypatch)

    async with _client(_app(admin)) as client:
        first = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")
        assert first.status_code == 400
        assert first.json()["detail"]["code"] == "needs_admin_oauth_connect"

        start = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/connect-my-account")
        assert start.status_code == 200, start.text
        body = start.json()
        url = urlparse(body["authorize_url"])
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        assert f"{url.scheme}://{url.netloc}{url.path}" == "https://idp.example.com/authorize"
        assert params["client_id"] == "client-123"
        assert params["redirect_uri"] == f"{PUBLIC_URL}/api/oauth/mcp/{server.id}/callback"
        assert params["state"] == body["state"]
        pending = await db.get(OauthConsentPending, uuid.UUID(body["state"]))
        assert pending is not None
        assert pending.user_id == admin.id
        assert pending.original_request_context["reason"] == "initial"

        callback = await client.get(
            f"/api/oauth/mcp/{server.id}/callback",
            params={"code": "auth-code", "state": body["state"]},
        )
        assert exchanges[0]["grant_type"] == "authorization_code"
        # Nothing stored until the portal claims the result.
        stored_before_claim = (
            await db.execute(
                text("SELECT count(*) FROM oauth_tokens WHERE mcp_server_id = :s"),
                {"s": str(server.id)},
            )
        ).scalar_one()
        assert stored_before_claim == 0
        claimed = await claim_from_callback(client, callback)
        assert claimed["mcp_server_id"] == str(server.id)

        retry = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

    assert retry.status_code == 200, retry.text
    assert [h.get("authorization") for h in fake.headers] == ["Bearer connected-tok"]
    owner = (
        await db.execute(
            text("SELECT user_id FROM oauth_tokens WHERE mcp_server_id = :s"),
            {"s": str(server.id)},
        )
    ).scalar_one()
    assert owner == admin.id


@pytest.mark.asyncio
async def test_connect_is_refused_for_a_server_that_does_not_use_oauth(db):
    admin = await _admin(db)
    server = McpServer(
        display_name=f"Static {uuid.uuid4().hex[:8]}",
        base_url="https://static.example.com",
        auth_type="static_api_key",
    )
    db.add(server)
    await db.flush()

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/connect-my-account")
        missing = await client.post(
            f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/connect-my-account"
        )

    assert resp.status_code == 400
    assert "does not use OAuth" in resp.json()["detail"]
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# The background refresher skips an OAuth server, with a reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_refresher_skips_an_oauth_server_with_a_reason(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    admin = await _admin(db)
    server = await _oauth_server(db)
    # Even an admin's stored token is never used by the refresher: it acts as no one.
    await _store_token(db, admin.id, server.id, access="admin-access-tok")
    name = server.display_name
    await db.commit()
    fake = FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    await housekeeping._refresh_all_manifests()

    messages = [r.getMessage() for r in caplog.records]
    skipped = [m for m in messages if m.startswith(f"Manifest refresh skipped for {name!r}")]
    assert len(skipped) == 1
    assert "uses OAuth" in skipped[0]
    assert "admin refreshes it as themselves" in skipped[0]
    assert all(server.base_url not in url for url in fake.urls)
    manifest, _ = await _stored(db, server.id)
    assert manifest is None


# ---------------------------------------------------------------------------
# Create: an OAuth server whose tools/list needs auth is created without a manifest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_oauth_server_whose_tools_list_needs_auth_succeeds_without_manifest(
    db, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    admin = await _admin(db)
    fake = FakeToolsListServer([TOOLS], require_bearer="any").install(monkeypatch)
    # An OAuth create now discovers its endpoints, so the
    # GitHub-like upstream (no dynamic registration) is a fake OAuth provider
    # and the admin types the client ID and secret.
    FakeOAuthProvider(
        resource="https://api.githubcopilot.com/mcp/",
        issuer="https://github.com/login/oauth",
        registration=False,
    ).install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(
            "/api/admin/tools/mcp-servers",
            json={
                "display_name": f"GitHub {uuid.uuid4().hex[:6]}",
                "base_url": "https://api.githubcopilot.com/mcp/",
                "auth_type": "oauth",
                "oauth_client_id": "github-app",
                "oauth_client_secret": "github-secret",
            },
        )
        assert resp.status_code == 201, resp.text
        created = resp.json()
        # What the admin UI then shows: no manifest, and Test connection
        # offers "Connect your account".
        test = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/test")

    assert created["manifest_refreshed_at"] is None
    assert created["tool_count"] is None
    assert fake.requests == []  # skipped as the creating admin, never sent unauthenticated
    assert any(
        "Manifest fetch skipped" in r.getMessage() and created["display_name"] in r.getMessage()
        for r in caplog.records
    )
    assert test.json()["needs_admin_oauth_connect"] is True


@pytest.mark.asyncio
async def test_create_without_auth_whose_tools_list_401s_succeeds_without_manifest(
    db, monkeypatch, caplog
):
    """The admin UI registers a server first and picks OAuth afterwards
    the registration fetch then gets the upstream's 401, and
     the create still succeeds with no manifest."""
    caplog.set_level(logging.INFO)
    admin = await _admin(db)
    fake = FakeToolsListServer([TOOLS], require_bearer="any").install(monkeypatch)

    async with _client(_app(admin)) as client:
        resp = await client.post(
            "/api/admin/tools/mcp-servers",
            json={
                "display_name": f"GitHub {uuid.uuid4().hex[:6]}",
                "base_url": "https://api.githubcopilot.com/mcp/",
            },
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["manifest_refreshed_at"] is None
    assert len(fake.requests) == 1
    assert "authorization" not in fake.headers[0]
    assert any("proceeding without manifest" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# A token upstream rejects, a transient IdP failure, the
# chat-path _ServerRef regression, an incomplete OAuth config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoked_token_offers_connect_and_reconnecting_fixes_it(db, monkeypatch):
    """A token that has not expired but that upstream rejects with 401 (a
    revoked GitHub token) offers Connect, like no token at all; the stored
    row is kept until the reconnect replaces it."""
    admin = await _admin(db)
    server = await _oauth_server(db)
    await _store_token(db, admin.id, server.id, access="revoked-tok")
    await _ensure_public_url(db)
    _fake_idp(
        monkeypatch,
        consent_module,
        lambda form: httpx.Response(200, json={"access_token": "new-tok", "expires_in": 3600}),
    )
    fake = FakeToolsListServer(lambda body: TOOLS, require_bearer="new-tok").install(monkeypatch)

    async with _client(_app(admin)) as client:
        refresh = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")
        test = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")
        kept = (
            await db.execute(
                text("SELECT count(*) FROM oauth_tokens WHERE user_id = :u AND mcp_server_id = :s"),
                {"u": str(admin.id), "s": str(server.id)},
            )
        ).scalar_one()

        start = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/connect-my-account")
        state = start.json()["state"]
        pending = await db.get(OauthConsentPending, uuid.UUID(state))
        callback = await client.get(
            f"/api/oauth/mcp/{server.id}/callback", params={"code": "c", "state": state}
        )
        await claim_from_callback(client, callback)
        retry = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

    assert refresh.status_code == 400, refresh.text
    assert refresh.json()["detail"]["code"] == "needs_admin_oauth_connect"
    assert test.json()["reachable"] is False
    assert test.json()["needs_admin_oauth_connect"] is True
    assert "connect your own account" in test.json()["error"]
    assert kept == 1
    assert pending.original_request_context["reason"] == "renewal"
    assert callback.status_code == 303
    assert retry.status_code == 200, retry.text
    assert [h.get("authorization") for h in fake.headers] == [
        "Bearer revoked-tok",
        "Bearer revoked-tok",
        "Bearer new-tok",
    ]


@pytest.mark.asyncio
async def test_a_401_without_the_admins_oauth_token_is_still_a_plain_failure(db, monkeypatch):
    """Only a 401 on the admin's own OAuth Bearer means reconnect: a shared
    static-key server that 401s stays a 502 / plain failure."""
    admin = await _admin(db)
    server = McpServer(
        display_name=f"Static {uuid.uuid4().hex[:8]}",
        base_url="https://static.example.com",
    )
    db.add(server)
    await db.flush()
    FakeToolsListServer(lambda body: TOOLS, require_bearer="x").install(monkeypatch)

    async with _client(_app(admin)) as client:
        refresh = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")
        test = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")

    assert refresh.status_code == 502
    assert test.json()["needs_admin_oauth_connect"] is False


@pytest.mark.asyncio
async def test_transient_idp_failure_is_503_and_keeps_the_token(monkeypatch):
    """IdP 503 refreshing the admin's expired token: refresh answers 503 with a
    plain detail, Test connection is unreachable with no Connect marker, the
    failure is audited and the token row kept. Committed rows: the token path
    rolls its session back on the failure, and the endpoint must still read
    the server afterwards."""
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            admin = await _admin(s)
            server = await _oauth_server(s)
            await _store_token(
                s,
                admin.id,
                server.id,
                access="stale-tok",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
            await s.commit()
        _fake_idp(monkeypatch, identity_tokens_module, lambda form: httpx.Response(503))
        fake = FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

        async with _client(_app(admin)) as client:
            refresh = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")
            test = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")

        assert refresh.status_code == 503, refresh.text
        assert isinstance(refresh.json()["detail"], str)
        assert "Temporary failure refreshing OAuth token" in refresh.json()["detail"]
        assert test.json()["reachable"] is False
        assert test.json()["needs_admin_oauth_connect"] is False
        assert fake.requests == []
        async with maker() as s:
            kept = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM oauth_tokens"
                        " WHERE user_id = :u AND mcp_server_id = :s"
                    ),
                    {"u": str(admin.id), "s": str(server.id)},
                )
            ).scalar_one()
            assert kept == 1
            events = (
                await s.execute(
                    select(AuditOauthEvent.event_type, AuditOauthEvent.payload).where(
                        AuditOauthEvent.user_id == admin.id,
                        AuditOauthEvent.mcp_server_id == server.id,
                    )
                )
            ).all()
            assert [(e, p) for e, p in events] == [
                (OauthEventType.TOKEN_REFRESH_FAILED, {"reason": "transient"}),
                (OauthEventType.TOKEN_REFRESH_FAILED, {"reason": "transient"}),
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_chat_dispatch_rejected_refresh_asks_for_renewal_not_missing_greenlet(monkeypatch):
    """Regression for the _ServerRef fix: chat dispatch with a real ORM
    McpServer, an expired token and an IdP answering invalid_grant raises
    OAuthConsentRequired("renewal"). Before the fix the handler read
    ``server.id`` off the row the rejected refresh had expired, and the
    async session raised MissingGreenlet."""
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            user = await _admin(s)
            server = await _oauth_server(s)
            await _store_token(
                s,
                user.id,
                server.id,
                access="stale-tok",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
            await s.commit()
        _fake_idp(
            monkeypatch,
            identity_tokens_module,
            lambda form: httpx.Response(400, json={"error": "invalid_grant"}),
        )

        async with maker() as s:
            row = await s.get(McpServer, server.id)
            with pytest.raises(OAuthConsentRequired) as excinfo:
                await call_mcp_tool_with_auth(s, user.id, row, "list_issues", {})
        assert excinfo.value.reason == "renewal"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["oauth_authorize_url", "oauth_client_id"])
async def test_connect_is_refused_for_an_incomplete_oauth_config(db, missing):
    admin = await _admin(db)
    server = await _oauth_server(db, **{missing: None})
    await _ensure_public_url(db)

    async with _client(_app(admin)) as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/connect-my-account")

    assert resp.status_code == 400, resp.text
    assert "no OAuth authorize URL or client ID" in resp.json()["detail"]
    pending = (
        await db.execute(
            select(OauthConsentPending).where(OauthConsentPending.mcp_server_id == server.id)
        )
    ).all()
    assert pending == []
