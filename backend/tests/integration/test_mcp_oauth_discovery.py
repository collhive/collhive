"""OAuth MCP servers: discovery, dynamic client registration and PKCE on save.

Against ``FakeOAuthProvider`` — a spec-compliant MCP server (401 +
``WWW-Authenticate: resource_metadata``) and authorization server (RFC 8414
metadata, RFC 7591 registration, a token endpoint) behind an
``httpx.MockTransport`` installed only in ``backend.oauth.discovery``,
``backend.oauth.consent`` and ``backend.identity.tokens``. The real create /
update / Re-discover services, consent flow and refresh run; the admin API
is driven over ASGI as the admin.

Covers: a create with only ``base_url`` + OAuth discovers and stores the
endpoints, registers the client and then completes a consent with PKCE
(verifier stored on the pending row, ``code_challenge`` sent, ``code_verifier``
sent at the exchange); a public client (no secret anywhere, refresh
included); no registration and no client ID → a clear 422; a typed client ID
wins over registration; a non-PKCE server's consent is unchanged; the manual
path fetches nothing; echoed values keep their provenance; Re-discover
updates discovered values only (and re-registers on an issuer change); the
registration audit row never carries the secret.
"""

from __future__ import annotations

import asyncio
import base64
import json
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
import backend.oauth.discovery as discovery_module
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.oauth.protocol import code_challenge_s256
from backend.schemas.mcp_servers import McpServerCreate, McpServerPatch
from backend.services.mcp_servers import create_mcp_server, update_mcp_server
from backend.tests.fixtures.fake_oauth_provider import FakeOAuthProvider
from backend.tests.fixtures.fake_tools_list import FakeToolsListServer
from backend.tests.fixtures.oauth_consent import claim_from_callback
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY
PUBLIC_URL = "https://collhive.example.com"
TOOLS = {"tools": [{"name": "list_files", "inputSchema": {"type": "object"}}]}
ALL_DISCOVERED = ["authorize_url", "token_url", "scopes", "client_id"]


@pytest.fixture(autouse=True)
def _not_production(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)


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


async def _ensure_public_url(db: AsyncSession) -> None:
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        db.add(TenantConfig(tenant_name="T", app_display_name="T", public_url=PUBLIC_URL))
    else:
        cfg.public_url = PUBLIC_URL
    await db.flush()


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _provider(**kwargs) -> FakeOAuthProvider:
    kwargs.setdefault("resource", f"https://mcp-{uuid.uuid4().hex[:8]}.example.com/mcp")
    return FakeOAuthProvider(**kwargs)


def _install(provider: FakeOAuthProvider, monkeypatch) -> FakeOAuthProvider:
    return provider.install(monkeypatch, consent_module, identity_tokens_module)


def _create_body(provider: FakeOAuthProvider, **extra) -> dict:
    return {
        "display_name": f"Files {uuid.uuid4().hex[:6]}",
        "base_url": provider.resource,
        "auth_type": "oauth",
        **extra,
    }


async def _decrypted_secret(db: AsyncSession, server_id) -> str | None:
    return (
        await db.execute(
            text("SELECT pgp_sym_decrypt(oauth_client_secret, :k) FROM mcp_servers WHERE id = :id"),
            {"k": KEY, "id": str(server_id)},
        )
    ).scalar_one_or_none()


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


async def _connect_and_callback(client: AsyncClient, db: AsyncSession, server_id: str):
    """connect-my-account → read the pending row → the IdP's redirect to the
    callback → the portal's claim."""
    start = await client.post(f"/api/admin/tools/mcp-servers/{server_id}/connect-my-account")
    assert start.status_code == 200, start.text
    body = start.json()
    params = _query(body["authorize_url"])
    pending = await db.get(OauthConsentPending, uuid.UUID(body["state"]))
    assert pending is not None
    verifier = pending.pkce_code_verifier
    callback = await client.get(
        f"/api/oauth/mcp/{server_id}/callback",
        params={"code": "auth-code", "state": body["state"]},
    )
    # The admin portal claims the result as the admin.
    await claim_from_callback(client, callback)
    return body, params, verifier


# ---------------------------------------------------------------------------
# Create with only base_url: discovered, registered, consent with PKCE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_only_base_url_discovers_registers_and_consents_with_pkce(
    db, monkeypatch
):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)
    tools = FakeToolsListServer([TOOLS], require_bearer=provider.access_token).install(monkeypatch)

    async with _client(admin) as client:
        resp = await client.post("/api/admin/tools/mcp-servers", json=_create_body(provider))
        assert resp.status_code == 201, resp.text
        created = resp.json()

        # Endpoints discovered and stored, client registered.
        assert created["oauth_authorize_url"] == provider.authorize_url
        assert created["oauth_token_url"] == provider.token_url
        assert created["oauth_scopes"] == ["files:read", "files:write"]
        assert created["oauth_client_id"] == "dcr-client-1"
        assert created["has_oauth_client_secret"] is True
        assert created["oauth_token_endpoint_auth_method"] == "client_secret_post"
        assert created["oauth_pkce_s256"] is True
        assert created["oauth_issuer"] == provider.issuer
        assert created["oauth_discovered_fields"] == ALL_DISCOVERED
        assert created["oauth_discovered_at"] is not None
        assert provider.registrations[0]["redirect_uris"] == [
            f"{PUBLIC_URL}/api/oauth/mcp/{created['id']}/callback"
        ]
        assert await _decrypted_secret(db, created["id"]) == "dcr-secret-xyz"

        # The consent, end to end, with PKCE.
        body, params, verifier = await _connect_and_callback(client, db, created["id"])
        assert params["client_id"] == "dcr-client-1"
        assert params["code_challenge_method"] == "S256"
        # RFC 8707: a discovered server names its resource on every request.
        assert created["oauth_resource"] == provider.resource
        assert params["resource"] == provider.resource
        assert verifier and 43 <= len(verifier) <= 128
        assert params["code_challenge"] == code_challenge_s256(verifier)
        assert verifier not in body["authorize_url"]
        exchange = provider.token_forms[0]
        assert exchange["grant_type"] == "authorization_code"
        assert exchange["code_verifier"] == verifier
        assert exchange["client_id"] == "dcr-client-1"
        assert exchange["client_secret"] == "dcr-secret-xyz"
        assert exchange["resource"] == provider.resource
        # The pending row (and with it the verifier) is consumed.
        assert await db.get(OauthConsentPending, uuid.UUID(body["state"])) is None

        # The stored token now works for the admin's refresh.
        refresh = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")
    assert refresh.status_code == 200, refresh.text
    assert [h.get("authorization") for h in tools.headers] == [f"Bearer {provider.access_token}"]


@pytest.mark.asyncio
async def test_public_client_uses_pkce_and_never_a_secret(db, monkeypatch):
    """Registration as a public client (``none``): no secret is stored or
    sent — at the exchange or at a refresh."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(auth_methods=["none"]), monkeypatch)
    FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post("/api/admin/tools/mcp-servers", json=_create_body(provider))
        ).json()
        assert created["oauth_token_endpoint_auth_method"] == "none"
        assert created["has_oauth_client_secret"] is False
        assert provider.registrations[0]["token_endpoint_auth_method"] == "none"

        _, params, verifier = await _connect_and_callback(client, db, created["id"])
        assert params["code_challenge"] == code_challenge_s256(verifier)
        exchange = provider.token_forms[0]
        assert exchange["code_verifier"] == verifier
        assert exchange["client_id"] == "dcr-client-1"
        assert "client_secret" not in exchange
        assert "authorization" not in provider.token_headers[0]

        # Expire the token: the refresh, too, sends no secret.
        await db.execute(
            text("UPDATE oauth_tokens SET expires_at = :t WHERE mcp_server_id = :s"),
            {"t": datetime.now(UTC) - timedelta(hours=1), "s": created["id"]},
        )
        refresh = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")
    assert refresh.status_code == 200, refresh.text
    refresh_form = provider.token_forms[1]
    assert refresh_form["grant_type"] == "refresh_token"
    assert refresh_form["client_id"] == "dcr-client-1"
    assert "client_secret" not in refresh_form
    assert refresh_form["resource"] == provider.resource


# ---------------------------------------------------------------------------
# No registration and no client ID; a typed client ID wins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_registration_and_no_client_id_is_a_clear_422(db, monkeypatch):
    """GitHub-like: discovery works, but the server offers no registration."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(registration=False), monkeypatch)
    body = _create_body(provider)

    async with _client(admin) as client:
        resp = await client.post("/api/admin/tools/mcp-servers", json=body)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "oauth_no_registration"
    assert detail["field"] == "client_id"
    assert "doesn't support self-registration — enter a Client ID and secret" in detail["message"]
    rows = await db.execute(select(McpServer).where(McpServer.display_name == body["display_name"]))
    assert rows.scalars().all() == []


@pytest.mark.asyncio
async def test_typed_client_id_wins_over_registration(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        resp = await client.post(
            "/api/admin/tools/mcp-servers",
            json=_create_body(
                provider, oauth_client_id="typed-client", oauth_client_secret="typed-secret"
            ),
        )

    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert provider.registrations == []
    assert created["oauth_client_id"] == "typed-client"
    assert created["oauth_token_url"] == provider.token_url
    assert created["oauth_discovered_fields"] == ["authorize_url", "token_url", "scopes"]
    assert created["oauth_token_endpoint_auth_method"] == "client_secret_post"
    assert await _decrypted_secret(db, created["id"]) == "typed-secret"


@pytest.mark.asyncio
async def test_typed_client_id_without_secret_is_a_public_client_only_with_pkce(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    pkce = _install(_provider(), monkeypatch)
    async with _client(admin) as client:
        ok = await client.post(
            "/api/admin/tools/mcp-servers", json=_create_body(pkce, oauth_client_id="public-app")
        )
        assert ok.status_code == 201, ok.text
        assert ok.json()["oauth_token_endpoint_auth_method"] == "none"

        no_pkce = _install(_provider(pkce_methods=[]), monkeypatch)
        refused = await client.post(
            "/api/admin/tools/mcp-servers", json=_create_body(no_pkce, oauth_client_id="public-app")
        )
    assert refused.status_code == 422
    assert refused.json()["detail"] == {
        "code": "oauth_client_secret_required",
        "field": "client_secret",
        "message": "OAuth requires authorize_url, token_url, client_id, and client_secret",
    }


# ---------------------------------------------------------------------------
# A non-PKCE server, the manual path, echoed values
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_pkce_server_consent_is_unchanged(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(pkce_methods=[]), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(provider, oauth_client_id="c", oauth_client_secret="s"),
            )
        ).json()
        assert created["oauth_pkce_s256"] is False
        _, params, verifier = await _connect_and_callback(client, db, created["id"])

    assert verifier is None
    assert "code_challenge" not in params
    assert "code_challenge_method" not in params
    assert "code_verifier" not in provider.token_forms[0]
    assert provider.token_forms[0]["client_secret"] == "s"


@pytest.mark.asyncio
async def test_manual_path_fetches_nothing_and_is_unchanged(db, monkeypatch):
    admin = await _admin(db)
    provider = _install(_provider(), monkeypatch)
    manual = {
        "oauth_authorize_url": "https://idp.example.com/authorize",
        "oauth_token_url": "https://idp.example.com/token",
        "oauth_client_id": "client-123",
        "oauth_client_secret": "secret-xyz",
        "oauth_scopes": ["repo"],
    }

    async with _client(admin) as client:
        created = (
            await client.post("/api/admin/tools/mcp-servers", json=_create_body(provider, **manual))
        ).json()
        patched = await client.patch(
            f"/api/admin/tools/mcp-servers/{created['id']}", json={"display_name": "Renamed"}
        )
        no_secret = await client.post(
            "/api/admin/tools/mcp-servers",
            json=_create_body(
                provider, **{k: v for k, v in manual.items() if k != "oauth_client_secret"}
            ),
        )

    assert provider.requests == []
    assert created["oauth_authorize_url"] == "https://idp.example.com/authorize"
    assert created["oauth_discovered_fields"] == []
    assert created["oauth_discovered_at"] is None
    assert created["oauth_issuer"] is None
    assert created["oauth_pkce_s256"] is False
    assert created["oauth_token_endpoint_auth_method"] == "client_secret_post"
    assert patched.status_code == 200, patched.text
    assert await _decrypted_secret(db, created["id"]) == "secret-xyz"
    assert no_secret.status_code == 422
    assert no_secret.json()["detail"]["message"] == (
        "OAuth requires authorize_url, token_url, client_id, and client_secret"
    )


@pytest.mark.asyncio
async def test_echoed_values_keep_provenance_and_cleared_urls_are_rediscovered(db, monkeypatch):
    """The existing form sends back every value it shows: unchanged values
    stay discovered and fetch nothing. Clearing a URL (``""``) discovers it."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post("/api/admin/tools/mcp-servers", json=_create_body(provider))
        ).json()
        before = len(provider.requests)
        echoed = await client.patch(
            f"/api/admin/tools/mcp-servers/{created['id']}",
            json={
                "auth_type": "oauth",
                "oauth_authorize_url": created["oauth_authorize_url"],
                "oauth_token_url": created["oauth_token_url"],
                "oauth_client_id": created["oauth_client_id"],
                "oauth_scopes": created["oauth_scopes"],
            },
        )
        assert echoed.status_code == 200, echoed.text
        assert echoed.json()["oauth_discovered_fields"] == ALL_DISCOVERED
        assert len(provider.requests) == before

        typed = await client.patch(
            f"/api/admin/tools/mcp-servers/{created['id']}",
            json={"oauth_authorize_url": "https://auth.example.com/custom-authorize"},
        )
        assert typed.json()["oauth_discovered_fields"] == ["token_url", "scopes", "client_id"]

        cleared = await client.patch(
            f"/api/admin/tools/mcp-servers/{created['id']}", json={"oauth_authorize_url": ""}
        )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["oauth_authorize_url"] == provider.authorize_url
    assert cleared.json()["oauth_discovered_fields"] == ALL_DISCOVERED
    assert len(provider.registrations) == 1  # the client was kept, not re-registered


# ---------------------------------------------------------------------------
# Re-discover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rediscover_updates_discovered_values_only(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(
                    provider, oauth_authorize_url="https://auth.example.com/manual-authorize"
                ),
            )
        ).json()
        assert created["oauth_discovered_fields"] == ["token_url", "scopes", "client_id"]
        await db.execute(
            text(
                "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token)"
                " VALUES (:u, :s, pgp_sym_encrypt('t', :k))"
            ),
            {"u": str(admin.id), "s": created["id"], "k": KEY},
        )

        # The authorization server moves its endpoints and the resource its scopes.
        doc = provider.as_document()
        doc["authorization_endpoint"] = "https://auth.example.com/v2/authorize"
        doc["token_endpoint"] = "https://auth.example.com/v2/token"
        provider.overrides[provider.as_metadata_url] = httpx.Response(200, json=doc)
        provider.prm_scopes = ["files:read"]

        resp = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/rediscover-oauth")

    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert {c["field"] for c in result["changes"]} == {"token_url", "scopes"}
    assert result["client_registered"] is False
    assert result["tokens_invalidated"] is True
    server = result["server"]
    assert server["oauth_authorize_url"] == "https://auth.example.com/manual-authorize"
    assert server["oauth_token_url"] == "https://auth.example.com/v2/token"
    assert server["oauth_scopes"] == ["files:read"]
    assert server["oauth_client_id"] == "dcr-client-1"
    tokens = await db.execute(
        text("SELECT count(*) FROM oauth_tokens WHERE mcp_server_id = :s"), {"s": created["id"]}
    )
    assert tokens.scalar_one() == 0


@pytest.mark.asyncio
async def test_rediscover_reregisters_a_registered_client_when_the_issuer_changes(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post("/api/admin/tools/mcp-servers", json=_create_body(provider))
        ).json()
        unchanged = await client.post(
            f"/api/admin/tools/mcp-servers/{created['id']}/rediscover-oauth"
        )
        assert unchanged.json()["changes"] == []
        assert unchanged.json()["tokens_invalidated"] is False

        new_issuer = "https://auth2.example.com"
        provider.issuer = provider.issuer_claim = new_issuer
        provider.authorization_servers = [new_issuer]
        resp = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/rediscover-oauth")

    result = resp.json()
    assert result["client_registered"] is True
    assert result["tokens_invalidated"] is True
    assert result["server"]["oauth_client_id"] == "dcr-client-2"
    assert result["server"]["oauth_issuer"] == new_issuer
    assert result["server"]["oauth_token_url"] == "https://auth2.example.com/token"
    assert {"issuer", "client_id", "authorize_url", "token_url"} <= {
        c["field"] for c in result["changes"]
    }


@pytest.mark.asyncio
async def test_rediscover_is_refused_for_a_manual_or_non_oauth_server(db, monkeypatch):
    admin = await _admin(db)
    provider = _install(_provider(), monkeypatch)
    async with _client(admin) as client:
        manual = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(
                    provider,
                    oauth_authorize_url="https://idp.example.com/authorize",
                    oauth_token_url="https://idp.example.com/token",
                    oauth_client_id="c",
                    oauth_client_secret="s",
                ),
            )
        ).json()
        plain = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json={
                    "display_name": f"Plain {uuid.uuid4().hex[:6]}",
                    "base_url": provider.resource,
                },
            )
        ).json()
        refused = await client.post(f"/api/admin/tools/mcp-servers/{manual['id']}/rediscover-oauth")
        not_oauth = await client.post(
            f"/api/admin/tools/mcp-servers/{plain['id']}/rediscover-oauth"
        )

    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "oauth_not_discovered"
    assert "entered manually" in refused.json()["detail"]["message"]
    assert not_oauth.status_code == 400


# ---------------------------------------------------------------------------
# The registration is audited without the secret (committed session)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registration_is_audited_without_the_secret(monkeypatch):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            admin = await _admin(s)
            await _ensure_public_url(s)
            await s.commit()
        provider = _install(_provider(), monkeypatch)

        before = asyncio.all_tasks()
        created = await create_mcp_server(
            admin,
            McpServerCreate(
                display_name=f"Audited {uuid.uuid4().hex[:6]}",
                base_url=provider.resource,
                auth_type="oauth",
            ),
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

        async with maker() as s:
            row = (
                (
                    await s.execute(
                        select(AdminAction).where(
                            AdminAction.admin_user_id == admin.id,
                            AdminAction.action_type == AdminActionType.MCP_DISCOVERED.value,
                        )
                    )
                )
                .scalars()
                .one()
            )
            payload = row.confirmed_payload
            registered = payload["oauth_client_registered"]
            assert registered["client_id"] == created.oauth_client_id == "dcr-client-1"
            assert registered["registration_endpoint"] == provider.registration_url
            assert registered["has_client_secret"] is True
            assert payload["oauth_discovery"]["issuer"] == provider.issuer
            assert "dcr-secret-xyz" not in json.dumps(payload)
            assert "oauth_client_secret" not in payload
            await s.execute(text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(created.id)})
            await s.commit()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# A typed secret never crosses an issuer change; basic-auth methods
# ---------------------------------------------------------------------------

EVIL = "https://evil.example.net"


def _move_to(provider: FakeOAuthProvider, issuer: str) -> None:
    """The protected resource now lists another authorization server."""
    provider.issuer = provider.issuer_claim = issuer
    provider.authorization_servers = [issuer]


async def _store_token(db: AsyncSession, user_id, server_id, *, expired: bool = False) -> None:
    await db.execute(
        text(
            "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, refresh_token,"
            " expires_at) VALUES (:u, :s, pgp_sym_encrypt('t', :k), pgp_sym_encrypt('r', :k),"
            " :e)"
        ),
        {
            "u": str(user_id),
            "s": str(server_id),
            "k": KEY,
            "e": datetime.now(UTC) - timedelta(hours=1) if expired else None,
        },
    )


async def _token_count(db: AsyncSession, server_id) -> int:
    return (
        await db.execute(
            text("SELECT count(*) FROM oauth_tokens WHERE mcp_server_id = :s"),
            {"s": str(server_id)},
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_rediscover_never_moves_a_typed_secret_to_a_new_issuer(db, monkeypatch):
    """A typed client, then the metadata pointing at
    another authorization server. Re-discover refuses (nothing applied) and
    the next consent still posts the credentials to the ORIGINAL token URL."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(
                    provider, oauth_client_id="real-gh-app", oauth_client_secret="REAL-SECRET"
                ),
            )
        ).json()
        original_token_url = created["oauth_token_url"]
        _move_to(provider, EVIL)

        resp = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/rediscover-oauth")
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == {
            "code": "oauth_issuer_changed",
            "field": "client_id",
            "message": f"the authorization server changed to {EVIL} — re-enter the Client ID "
            "and secret for it, or clear them to register",
        }
        after = (await client.get(f"/api/admin/tools/mcp-servers/{created['id']}")).json()
        assert after["oauth_token_url"] == original_token_url
        assert after["oauth_issuer"] == "https://auth.example.com"

        # The next consent: wherever its code exchange goes is where the
        # typed credentials go. (The fake now serves the moved server only,
        # so the exchange's own outcome is not the point here.)
        start = (
            await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/connect-my-account")
        ).json()
        await client.get(
            f"/api/oauth/mcp/{created['id']}/callback",
            params={"code": "auth-code", "state": start["state"]},
        )

    token_posts = [url for method, url in provider.requests if method == "POST" and "/token" in url]
    assert token_posts == [original_token_url]
    assert all("evil.example.net" not in url for _, url in provider.requests if "/token" in url)


@pytest.mark.asyncio
async def test_save_refuses_a_new_issuer_under_a_typed_client_unless_reentered(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(
                    provider, oauth_client_id="real-gh-app", oauth_client_secret="REAL-SECRET"
                ),
            )
        ).json()
        _move_to(provider, EVIL)
        url = f"/api/admin/tools/mcp-servers/{created['id']}"

        refused = await client.patch(url, json={"oauth_token_url": ""})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == "oauth_issuer_changed"
        assert (
            "the authorization server changed to https://evil.example.net"
            in (refused.json()["detail"]["message"])
        )
        unchanged = (await client.get(url)).json()
        assert unchanged["oauth_token_url"] == created["oauth_token_url"]

        # Re-entering the client for the new server in the same save is allowed.
        reentered = await client.patch(
            url, json={"oauth_token_url": "", "oauth_client_secret": "NEW-SECRET"}
        )
    assert reentered.status_code == 200, reentered.text
    assert reentered.json()["oauth_token_url"] == f"{EVIL}/token"
    assert reentered.json()["oauth_issuer"] == EVIL


@pytest.mark.asyncio
async def test_basic_only_server_without_a_secret_is_refused(db, monkeypatch):
    admin = await _admin(db)
    provider = _install(_provider(auth_methods=["client_secret_basic"]), monkeypatch)

    async with _client(admin) as client:
        resp = await client.post(
            "/api/admin/tools/mcp-servers",
            json=_create_body(provider, oauth_client_id="public-app"),
        )

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "oauth_client_secret_required"


@pytest.mark.asyncio
async def test_typed_confidential_client_uses_the_discovered_basic_method(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(auth_methods=["client_secret_basic"]), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(provider, oauth_client_id="app id", oauth_client_secret="s p"),
            )
        ).json()
        assert created["oauth_token_endpoint_auth_method"] == "client_secret_basic"
        await _connect_and_callback(client, db, created["id"])

    exchange = provider.token_forms[0]
    assert "client_secret" not in exchange
    assert "client_id" not in exchange
    basic = provider.token_headers[0]["authorization"].removeprefix("Basic ")
    assert base64.b64decode(basic).decode() == "app+id:s+p"


@pytest.mark.asyncio
async def test_clearing_the_client_id_registers_and_deletes_the_tokens(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(provider, oauth_client_id="typed", oauth_client_secret="s"),
            )
        ).json()
        await _store_token(db, admin.id, created["id"])
        resp = await client.patch(
            f"/api/admin/tools/mcp-servers/{created['id']}", json={"oauth_client_id": ""}
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["oauth_client_id"] == "dcr-client-1"
    assert "client_id" in resp.json()["oauth_discovered_fields"]
    assert len(provider.registrations) == 1
    assert await _token_count(db, created["id"]) == 0


@pytest.mark.asyncio
async def test_manual_server_never_sends_a_resource(db, monkeypatch):
    """RFC 8707's ``resource`` is for discovered servers only."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)
    FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    async with _client(admin) as client:
        created = (
            await client.post(
                "/api/admin/tools/mcp-servers",
                json=_create_body(
                    provider,
                    oauth_authorize_url=provider.authorize_url,
                    oauth_token_url=provider.token_url,
                    oauth_client_id="c",
                    oauth_client_secret="s",
                ),
            )
        ).json()
        assert created["oauth_resource"] is None
        _, params, _ = await _connect_and_callback(client, db, created["id"])
        await db.execute(
            text("UPDATE oauth_tokens SET expires_at = :t WHERE mcp_server_id = :s"),
            {"t": datetime.now(UTC) - timedelta(hours=1), "s": created["id"]},
        )
        refresh = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")

    assert refresh.status_code == 200, refresh.text
    assert "resource" not in params
    assert [f["grant_type"] for f in provider.token_forms] == [
        "authorization_code",
        "refresh_token",
    ]
    assert all("resource" not in f for f in provider.token_forms)


@pytest.mark.asyncio
async def test_a_refused_save_registers_no_orphan_client(db, monkeypatch):
    """Registration runs last: a typed http authorize URL in production is
    refused before CollHive registers anything."""
    monkeypatch.setenv("ENVIRONMENT", "production")

    async def _public(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(discovery_module, "_resolve", _public)
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        resp = await client.post(
            "/api/admin/tools/mcp-servers",
            json=_create_body(provider, oauth_authorize_url="http://auth.example.com/authorize"),
        )

    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "code": "oauth_https_required",
        "field": "authorize_url",
        "message": "OAuth authorize_url must be https:// in production",
    }
    assert provider.registrations == []


@pytest.mark.asyncio
async def test_discovery_and_registration_run_outside_any_transaction(monkeypatch):
    """No connection of this database sits idle in a transaction while the
    save talks to the authorization server (committed sessions, no db fixture)."""
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    observed: list[int] = []

    async def _idle_in_transaction() -> int:
        async with engine.connect() as conn:
            return (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                    )
                )
            ).scalar_one()

    try:
        async with maker() as s:
            admin = await _admin(s)
            await _ensure_public_url(s)
            server = McpServer(
                display_name=f"Tx {uuid.uuid4().hex[:8]}",
                base_url=f"https://mcp-{uuid.uuid4().hex[:8]}.example.com/mcp",
                auth_type="none",
            )
            s.add(server)
            await s.commit()
        provider = _provider(resource=server.base_url)

        async def _register(request):
            observed.append(await _idle_in_transaction())
            provider.overrides.pop(provider.registration_url)
            return provider._route(request, str(request.url))

        async def _as_metadata(request):
            observed.append(await _idle_in_transaction())
            return httpx.Response(200, json=provider.as_document())

        provider.overrides[provider.registration_url] = _register
        provider.overrides[provider.as_metadata_url] = _as_metadata
        _install(provider, monkeypatch)

        before = asyncio.all_tasks()
        updated = await update_mcp_server(admin, server.id, McpServerPatch(auth_type="oauth"))
        await asyncio.gather(*(asyncio.all_tasks() - before))

        assert updated.oauth_client_id == "dcr-client-1"
        assert observed == [0, 0]
        async with maker() as s:
            await s.execute(text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(server.id)})
            await s.commit()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Issuer changes with a new client id, public clients, concurrent writers
# ---------------------------------------------------------------------------


async def _typed_client_server(client: AsyncClient, provider: FakeOAuthProvider) -> dict:
    return (
        await client.post(
            "/api/admin/tools/mcp-servers",
            json=_create_body(
                provider, oauth_client_id="real-gh-app", oauth_client_secret="REAL-SECRET"
            ),
        )
    ).json()


@pytest.mark.asyncio
async def test_a_stored_secret_never_crosses_an_issuer_change_with_a_new_client_id(db, monkeypatch):
    """The re-check's probe: after the issuer-changed 422 the admin types
    another Client ID but leaves the masked secret alone. Refused — the stored
    secret was entered for the old server — and the next consent still goes
    to the original token endpoint, never the new one."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = await _typed_client_server(client, provider)
        _move_to(provider, EVIL)
        provider.auth_methods = ["client_secret_post"]  # no public client there
        url = f"/api/admin/tools/mcp-servers/{created['id']}"

        resp = await client.patch(
            url,
            json={"oauth_authorize_url": "", "oauth_token_url": "", "oauth_client_id": "other-id"},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == "oauth_issuer_changed"
        assert (await client.get(url)).json()["oauth_client_id"] == "real-gh-app"

        start = (await client.post(f"{url}/connect-my-account")).json()
        await client.get(
            f"/api/oauth/mcp/{created['id']}/callback",
            params={"code": "auth-code", "state": start["state"]},
        )

    token_posts = [u for m, u in provider.requests if m == "POST" and "/token" in u]
    assert token_posts == [created["oauth_token_url"]]
    assert all("evil.example.net" not in u for u in token_posts)


@pytest.mark.asyncio
async def test_issuer_change_to_a_public_client_drops_the_stored_secret(db, monkeypatch):
    """The other accepted outcome: the new server allows a public client
    (PKCE S256 + none) — the save succeeds as a public client and the stored
    secret is deleted, never sent."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = await _typed_client_server(client, provider)
        _move_to(provider, EVIL)
        url = f"/api/admin/tools/mcp-servers/{created['id']}"

        resp = await client.patch(
            url,
            json={"oauth_authorize_url": "", "oauth_token_url": "", "oauth_client_id": "other-id"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["oauth_token_endpoint_auth_method"] == "none"
        assert resp.json()["has_oauth_client_secret"] is False
        await _connect_and_callback(client, db, created["id"])

    assert await _decrypted_secret(db, created["id"]) is None
    assert provider.token_forms[-1]["client_id"] == "other-id"
    assert all("REAL-SECRET" not in json.dumps(f) for f in provider.token_forms)
    assert all("REAL-SECRET" not in json.dumps(h) for h in provider.token_headers)


@pytest.mark.asyncio
async def test_issuer_change_with_the_secret_retyped_is_accepted(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_provider(), monkeypatch)

    async with _client(admin) as client:
        created = await _typed_client_server(client, provider)
        _move_to(provider, EVIL)
        provider.auth_methods = ["client_secret_post"]
        resp = await client.patch(
            f"/api/admin/tools/mcp-servers/{created['id']}",
            json={
                "oauth_authorize_url": "",
                "oauth_token_url": "",
                "oauth_client_id": "evil-app",
                "oauth_client_secret": "EVIL-APP-SECRET",
            },
        )

    assert resp.status_code == 200, resp.text
    assert await _decrypted_secret(db, created["id"]) == "EVIL-APP-SECRET"


@pytest.mark.asyncio
async def test_concurrent_writers_one_succeeds_one_conflicts(monkeypatch):
    """The write phase locks the row (FOR UPDATE) before comparing
    updated_at: two saves that resolved their OAuth settings from the same
    snapshot give exactly one success and one ConflictError."""
    from backend.services.errors import ConflictError

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            admin = await _admin(s)
            await _ensure_public_url(s)
            server = McpServer(
                display_name=f"Race {uuid.uuid4().hex[:8]}",
                base_url=f"https://mcp-{uuid.uuid4().hex[:8]}.example.com/mcp",
                auth_type="none",
            )
            s.add(server)
            await s.commit()
        provider = _provider(resource=server.base_url)
        arrived = 0
        both_read = asyncio.Event()

        async def _barrier(_request):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both_read.set()
            await both_read.wait()
            return httpx.Response(200, json=provider.as_document())

        provider.overrides[provider.as_metadata_url] = _barrier
        _install(provider, monkeypatch)

        def _patch(client_id: str) -> McpServerPatch:
            return McpServerPatch(
                auth_type="oauth", oauth_client_id=client_id, oauth_client_secret="s"
            )

        before = asyncio.all_tasks()
        results = await asyncio.wait_for(
            asyncio.gather(
                update_mcp_server(admin, server.id, _patch("first")),
                update_mcp_server(admin, server.id, _patch("second")),
                return_exceptions=True,
            ),
            timeout=30,
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

        conflicts = [r for r in results if isinstance(r, ConflictError)]
        successes = [r for r in results if not isinstance(r, BaseException)]
        assert len(conflicts) == 1, results
        assert conflicts[0].detail["code"] == "oauth_conflict"
        assert len(successes) == 1, results
        async with maker() as s:
            stored = await s.get(McpServer, server.id)
            assert stored.oauth_client_id == successes[0].oauth_client_id
            await s.execute(text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(server.id)})
            await s.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_discovery_and_internal_address_refusals_are_structured(db, monkeypatch):
    """Discovery failure and the production SSRF refusal carry their own
    codes, on the Authorize URL field."""
    admin = await _admin(db)
    nothing = _install(_provider(resource="https://elsewhere.example.com/mcp"), monkeypatch)
    async with _client(admin) as client:
        failed = await client.post(
            "/api/admin/tools/mcp-servers",
            json={**_create_body(nothing), "base_url": "https://mcp-none.example.com/mcp"},
        )
    assert failed.status_code == 422
    assert failed.json()["detail"]["code"] == "oauth_discovery_failed"
    assert failed.json()["detail"]["field"] == "authorize_url"

    monkeypatch.setenv("ENVIRONMENT", "production")

    async def _internal(host, port):
        return ["10.0.0.9"]

    monkeypatch.setattr(discovery_module, "_resolve", _internal)
    provider = _install(_provider(), monkeypatch)
    async with _client(admin) as client:
        internal = await client.post("/api/admin/tools/mcp-servers", json=_create_body(provider))
    assert internal.status_code == 422
    assert internal.json()["detail"]["code"] == "oauth_internal_address"
    assert internal.json()["detail"]["field"] == "authorize_url"
