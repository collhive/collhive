"""MCP OAuth against a GitHub-shaped token endpoint.

GitHub's token endpoint answers ``application/x-www-form-urlencoded`` unless
the request sends ``Accept: application/json``, and refuses a bad code or a
dead refresh token with HTTP **200** and an ``error`` field. Previously
CollHive sent no ``Accept`` and called ``resp.json()`` unconditionally, so every
GitHub consent died with a ``JSONDecodeError`` at the code exchange.

Against ``FakeOAuthProvider(token_format=...)`` behind an
``httpx.MockTransport`` installed in ``backend.oauth.discovery``,
``backend.oauth.consent`` and ``backend.identity.tokens``; the admin API is
driven over ASGI as the admin, so the real create → connect-my-account
 → callback → claim → token stored → refresh path runs.

Covers: Accept: application/json sent on the exchange and the refresh (a
fake that only answers JSON when asked); a form-encoded reply (exchange and
refresh); GitHub's 200 + ``error`` on the exchange (a readable callback page,
no token, no traceback, the mobile return URL's ``status=error``) and on the
refresh (``bad_refresh_token`` → renewal, other codes → transient); an
unreadable reply; and no token value — or IdP description — in the logs.
"""

from __future__ import annotations

import html
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.identity.tokens as identity_tokens_module
import backend.oauth.consent as consent_module
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY, OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    OauthEventType,
)
from backend.db.models.governance import AuditOauthEvent
from backend.db.models.identity import User
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.oauth.consent import TOKEN_REPLY_UNREADABLE_MESSAGE
from backend.tests.fixtures.fake_oauth_provider import FakeOAuthProvider
from backend.tests.fixtures.fake_tools_list import FakeToolsListServer
from backend.tests.fixtures.oauth_consent import claim_from_callback
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY
PUBLIC_URL = "https://collhive.example.com"
TOOLS = {"tools": [{"name": "list_issues", "inputSchema": {"type": "object"}}]}
ACCESS = "gho_ACCESS_SECRET_VALUE"
REFRESH = "ghr_REFRESH_SECRET_VALUE"
BAD_CODE = ("bad_verification_code", "The code passed is incorrect or expired.")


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


def _github(**kwargs) -> FakeOAuthProvider:
    """GitHub-like: discovery works, no self-registration, GitHub's replies."""
    kwargs.setdefault("token_format", "github")
    return FakeOAuthProvider(
        resource=f"https://mcp-{uuid.uuid4().hex[:8]}.example.com/mcp",
        registration=False,
        access_token=ACCESS,
        refresh_token=REFRESH,
        **kwargs,
    )


def _install(provider: FakeOAuthProvider, monkeypatch) -> FakeOAuthProvider:
    return provider.install(monkeypatch, consent_module, identity_tokens_module)


async def _create_server(client: AsyncClient, provider: FakeOAuthProvider) -> dict:
    resp = await client.post(
        "/api/admin/tools/mcp-servers",
        json={
            "display_name": f"GitHub {uuid.uuid4().hex[:8]}",
            "base_url": provider.resource,
            "auth_type": "oauth",
            "oauth_client_id": "Iv1.typed",
            "oauth_client_secret": "typed-secret",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _start_and_callback(client: AsyncClient, server_id: str) -> tuple[dict, httpx.Response]:
    """Connect-my-account → the IdP's redirect to the callback."""
    start = await client.post(f"/api/admin/tools/mcp-servers/{server_id}/connect-my-account")
    assert start.status_code == 200, start.text
    body = start.json()
    callback = await client.get(
        f"/api/oauth/mcp/{server_id}/callback",
        params={"code": "auth-code", "state": body["state"]},
    )
    return body, callback


async def _stored_token(db: AsyncSession, server_id) -> tuple | None:
    return (
        await db.execute(
            text(
                "SELECT pgp_sym_decrypt(access_token, :k), pgp_sym_decrypt(refresh_token, :k),"
                " expires_at, scopes FROM oauth_tokens WHERE mcp_server_id = :s"
            ),
            {"k": KEY, "s": str(server_id)},
        )
    ).one_or_none()


async def _expire(db: AsyncSession, server_id) -> None:
    await db.execute(
        text("UPDATE oauth_tokens SET expires_at = :t WHERE mcp_server_id = :s"),
        {"t": datetime.now(UTC) - timedelta(hours=1), "s": str(server_id)},
    )


def _assert_no_secret_logged(caplog, *secrets: str) -> None:
    for record in caplog.records:
        rendered = record.getMessage() + (record.exc_text or "")
        for secret in secrets:
            assert secret not in rendered, (record.name, rendered)


# ---------------------------------------------------------------------------
# Success: GitHub's JSON-when-asked, a form-encoded reply
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_github_consent_claim_and_refresh_send_accept_json(db, monkeypatch, caplog):
    """The whole admin path against GitHub's token endpoint: Accept JSON on
    the exchange and the refresh, the token stored on claim and used, and
    neither token value in any log record."""
    caplog.set_level(logging.DEBUG)
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_github(), monkeypatch)
    tools = FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])
        claimed = await claim_from_callback(client, callback)
        assert claimed["mcp_server_id"] == created["id"]

        access, refresh, expires_at, scopes = await _stored_token(db, created["id"])
        assert (access, refresh) == (ACCESS, REFRESH)
        assert expires_at is not None
        # GitHub's empty scope falls back to the configured scopes.
        assert scopes == created["oauth_scopes"]

        await _expire(db, created["id"])
        provider.access_token = "gho_REFRESHED_SECRET_VALUE"
        refreshed = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")

    assert refreshed.status_code == 200, refreshed.text
    assert [f["grant_type"] for f in provider.token_forms] == [
        "authorization_code",
        "refresh_token",
    ]
    assert [h.get("accept") for h in provider.token_headers] == [
        "application/json",
        "application/json",
    ]
    assert provider.token_reply_types == ["application/json", "application/json"]
    assert [h.get("authorization") for h in tools.headers] == ["Bearer gho_REFRESHED_SECRET_VALUE"]
    _assert_no_secret_logged(caplog, ACCESS, REFRESH, "gho_REFRESHED_SECRET_VALUE", "typed-secret")


@pytest.mark.asyncio
async def test_a_token_endpoint_that_only_answers_json_when_asked(db, monkeypatch):
    """No Accept header → this endpoint answers an HTML page; CollHive must ask."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _github(token_format="json")
    inner = provider._route

    def json_only_when_asked(request: httpx.Request, url: str) -> httpx.Response:
        if url == provider.token_url and request.headers.get("accept") != "application/json":
            return httpx.Response(406, text="<html>Not Acceptable</html>")
        return inner(request, url)

    provider._route = json_only_when_asked
    _install(provider, monkeypatch)
    FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])
        await claim_from_callback(client, callback)
        await _expire(db, created["id"])
        refreshed = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")

    assert refreshed.status_code == 200, refreshed.text
    assert len(provider.token_forms) == 2


@pytest.mark.asyncio
async def test_form_encoded_reply_is_read_on_the_exchange_and_the_refresh(db, monkeypatch):
    """A legacy IdP that answers form-encoded even when asked for JSON."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_github(token_format="form"), monkeypatch)
    FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])
        await claim_from_callback(client, callback)
        access, refresh, expires_at, _ = await _stored_token(db, created["id"])
        assert (access, refresh) == (ACCESS, REFRESH)
        # expires_in=3600 arrived as a string and was coerced.
        remaining = expires_at - datetime.now(UTC)
        assert timedelta(minutes=55) < remaining <= timedelta(hours=1)

        await _expire(db, created["id"])
        provider.access_token = "form-refreshed"
        refreshed = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")
        access, _, _, _ = await _stored_token(db, created["id"])

    assert refreshed.status_code == 200, refreshed.text
    assert access == "form-refreshed"
    assert all(
        t.startswith("application/x-www-form-urlencoded") for t in provider.token_reply_types
    )
    assert len(provider.token_reply_types) == 2


# ---------------------------------------------------------------------------
# The exchange refused: a readable callback page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token_format", ["github", "form", "json"])
@pytest.mark.asyncio
async def test_github_200_error_on_the_exchange_shows_a_readable_page(
    db, monkeypatch, caplog, token_format
):
    caplog.set_level(logging.DEBUG)
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_github(token_format=token_format, token_error=BAD_CODE), monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        body, callback = await _start_and_callback(client, created["id"])

    assert callback.status_code == 200
    assert "text/html" in callback.headers["content-type"]
    page = html.unescape(callback.text)
    assert (
        f"Could not complete connection: {created['display_name']} refused the sign-in: "
        "The code passed is incorrect or expired. (bad_verification_code)"
    ) in page
    assert "Traceback" not in callback.text
    assert "collhive_claim" not in callback.text
    assert await _stored_token(db, created["id"]) is None
    pending = await db.get(OauthConsentPending, uuid.UUID(body["state"]))
    assert pending is not None and pending.completed_at is None

    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "code exchange failed" in r.getMessage()
    ]
    assert warnings == [
        f"OAuth code exchange failed for server {created['id']}: idp_error, HTTP 200,"
        " IdP error bad_verification_code"
    ]
    # The IdP's description is shown, never logged.
    _assert_no_secret_logged(caplog, BAD_CODE[1], "typed-secret")


@pytest.mark.asyncio
async def test_an_rfc_400_error_without_a_description_names_the_code(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _github(token_format="json")
    provider.overrides[provider.token_url] = httpx.Response(400, json={"error": "invalid_grant"})
    _install(provider, monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])

    assert f"{created['display_name']} refused the sign-in: invalid_grant</p>" in html.unescape(
        callback.text
    )


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, text="<html>Sign in</html>", headers={"Content-Type": "text/html"}),
        httpx.Response(
            200, content=b'{"access_token": "gho_', headers={"Content-Type": "application/json"}
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_unreadable_exchange_reply_shows_the_unreadable_message(
    db, monkeypatch, caplog, reply
):
    caplog.set_level(logging.DEBUG)
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _github()
    provider.overrides[provider.token_url] = reply
    _install(provider, monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])

    assert callback.status_code == 200
    assert f"Could not complete connection: {TOKEN_REPLY_UNREADABLE_MESSAGE}" in html.unescape(
        callback.text
    )
    assert "Traceback" not in callback.text
    assert await _stored_token(db, created["id"]) is None
    assert any(
        "code exchange failed" in r.getMessage()
        and "unreadable, HTTP 200, IdP error None" in r.getMessage()
        for r in caplog.records
    )
    _assert_no_secret_logged(caplog, "gho_", "Sign in")


@pytest.mark.asyncio
async def test_exchange_refused_with_a_mobile_return_url_redirects_status_error(db, monkeypatch):
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(_github(token_error=BAD_CODE), monkeypatch)

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        start = await client.post(
            f"/api/admin/tools/mcp-servers/{created['id']}/connect-my-account"
        )
        state = start.json()["state"]
        registered = await client.post(
            f"/api/oauth/pending/{state}/mobile-return",
            json={"return_url": "collhive://oauth-done"},
        )
        assert registered.status_code == 204, registered.text
        callback = await client.get(
            f"/api/oauth/mcp/{created['id']}/callback",
            params={"code": "auth-code", "state": state},
        )

    assert callback.status_code == 302
    location = callback.headers["location"]
    assert location == "collhive://oauth-done?status=error"
    assert await _stored_token(db, created["id"]) is None


# ---------------------------------------------------------------------------
# The refresh refused: GitHub's 200 + error, mapped like RFC errors
# ---------------------------------------------------------------------------


async def _committed_server_with_expired_token(maker, monkeypatch, provider) -> tuple[User, dict]:
    """Committed rows (the token path rolls its session back on a refusal):
    an admin, a GitHub server created through the API, a consented token,
    then expired."""
    async with maker() as s:
        admin = await _admin(s)
        await _ensure_public_url(s)
        await s.commit()
    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])
        await claim_from_callback(client, callback)
    async with maker() as s:
        await _expire(s, created["id"])
        await s.commit()
    return admin, created


@pytest.mark.asyncio
async def test_github_bad_refresh_token_on_200_asks_to_reconnect(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    provider = _install(_github(), monkeypatch)
    tools = FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)
    try:
        admin, created = await _committed_server_with_expired_token(maker, monkeypatch, provider)
        provider.token_error = (
            "bad_refresh_token",
            "The refresh token passed is incorrect or expired.",
        )
        provider.token_error_grant = "refresh_token"

        async with _client(admin) as client:
            refreshed = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")

        assert refreshed.status_code == 400, refreshed.text
        assert refreshed.json()["detail"]["code"] == "needs_admin_oauth_connect"
        assert provider.token_headers[-1]["accept"] == "application/json"
        assert tools.requests == []
        async with maker() as s:
            assert await _stored_token(s, created["id"]) is None
            events = (
                await s.execute(
                    select(AuditOauthEvent.event_type, AuditOauthEvent.payload).where(
                        AuditOauthEvent.mcp_server_id == uuid.UUID(created["id"]),
                        AuditOauthEvent.event_type == OauthEventType.TOKEN_REFRESH_FAILED,
                    )
                )
            ).all()
            assert [(e, p) for e, p in events] == [
                (OauthEventType.TOKEN_REFRESH_FAILED, {"reason": "invalid_grant"})
            ]
        assert any(
            r.levelno == logging.WARNING
            and r.getMessage()
            == f"Token refresh failed for server {created['id']}: idp_error, HTTP 200,"
            " IdP error bad_refresh_token"
            for r in caplog.records
        )
        _assert_no_secret_logged(caplog, ACCESS, REFRESH, "The refresh token passed")
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "refusal",
    [
        {
            "token_error": (
                "incorrect_client_credentials",
                "The client_id and/or client_secret passed are incorrect.",
            )
        },
        {
            "override": httpx.Response(
                200, text="<html>oops</html>", headers={"Content-Type": "text/html"}
            )
        },
        {
            "override": httpx.Response(
                400, text="Bad Request", headers={"Content-Type": "text/plain"}
            )
        },
    ],
    ids=["github-200-other-error", "unreadable-200", "400-not-json"],
)
@pytest.mark.asyncio
async def test_other_refresh_refusals_stay_transient_and_keep_the_token(monkeypatch, refusal):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    provider = _install(_github(), monkeypatch)
    FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)
    try:
        admin, created = await _committed_server_with_expired_token(maker, monkeypatch, provider)
        if "token_error" in refusal:
            provider.token_error = refusal["token_error"]
            provider.token_error_grant = "refresh_token"
        else:
            provider.overrides[provider.token_url] = refusal["override"]

        async with _client(admin) as client:
            refreshed = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")

        assert refreshed.status_code == 503, refreshed.text
        assert "Temporary failure refreshing OAuth token" in refreshed.json()["detail"]
        async with maker() as s:
            assert await _stored_token(s, created["id"]) is not None
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# The IdP's description is escaped; expires_in is clamped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_error_description_with_markup_is_escaped_on_the_page(db, monkeypatch):
    """The raw page — not html.unescape'd — carries the description escaped."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _install(
        _github(token_error=("bad_verification_code", "<img src=x onerror=alert(1)>")),
        monkeypatch,
    )

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])

    assert callback.status_code == 200
    assert "&lt;img src=x onerror=alert(1)&gt;" in callback.text
    assert "<img" not in callback.text


def _token_reply_with_expiry(provider: FakeOAuthProvider, expires_in) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        provider.token_forms.append(form)
        return httpx.Response(
            200,
            json={
                "access_token": f"tok-{len(provider.token_forms)}",
                "refresh_token": REFRESH,
                "expires_in": expires_in,
                "scope": "repo,read:org",
                "token_type": "bearer",
            },
        )

    provider.overrides[provider.token_url] = reply


@pytest.mark.parametrize(
    ("expires_in", "expect_ten_years"),
    [(99999999999999, True), (-3600, False), (0, False)],
    ids=["huge", "negative", "zero"],
)
@pytest.mark.asyncio
async def test_expires_in_is_clamped_on_the_exchange_and_the_refresh(
    db, monkeypatch, expires_in, expect_ten_years
):
    """A huge expires_in is capped at ten years (it used to overflow
    timedelta); <= 0 is stored as no expiry (it used to store an
    already-expired token). GitHub's comma-separated scope is split."""
    admin = await _admin(db)
    await _ensure_public_url(db)
    provider = _github(token_format="json")
    _token_reply_with_expiry(provider, expires_in)
    _install(provider, monkeypatch)
    FakeToolsListServer(lambda body: TOOLS).install(monkeypatch)

    def assert_expiry(expires_at) -> None:
        if expect_ten_years:
            remaining = expires_at - datetime.now(UTC)
            ten_years = timedelta(seconds=OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS)
            assert ten_years - timedelta(minutes=5) < remaining <= ten_years
        else:
            assert expires_at is None

    async with _client(admin) as client:
        created = await _create_server(client, provider)
        _, callback = await _start_and_callback(client, created["id"])
        await claim_from_callback(client, callback)
        access, _, expires_at, scopes = await _stored_token(db, created["id"])
        assert access == "tok-1"
        assert scopes == ["repo", "read:org"]
        assert_expiry(expires_at)

        await _expire(db, created["id"])
        refreshed = await client.post(f"/api/admin/tools/mcp-servers/{created['id']}/refresh")
        access, _, expires_at, scopes = await _stored_token(db, created["id"])

    assert refreshed.status_code == 200, refreshed.text
    assert [f["grant_type"] for f in provider.token_forms] == [
        "authorization_code",
        "refresh_token",
    ]
    assert access == "tok-2"
    assert scopes == ["repo", "read:org"]
    assert_expiry(expires_at)
