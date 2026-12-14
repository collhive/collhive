"""Integration tests for the OAuth consent CSRF/confused-deputy defense and
the consent-to-initiator binding.

Targets `backend/oauth/consent.py::begin_consent` + `complete_consent` —
the highest-value item in the security-critical cluster. Tests the
`complete_consent` validation ladder rung by rung: malformed state, unknown
state, expired TTL (+ row deletion), the state/server mismatch confused-deputy
check, the happy-path code->token exchange + encrypted upsert, one-time-use
(second callback with the same state), and IdP-non-2xx handling.

``complete_consent`` no longer writes ``oauth_tokens`` — it keeps
the result unclaimed (encrypted) on the pending row and returns a one-time
claim handle; ``claim_consent`` stores the token only for the user who started
the consent. The tests below drive both halves, the HTTP channels (the
callback's redirect, the done page, the claim endpoint) and THE attack: a
consent started by user A, completed in someone else's browser, claimed by
anyone but A, stores nothing.

Requires a real PostgreSQL instance with pgcrypto (collhive_test database).
Migrations are applied once per session. Because `complete_consent` commits
internally (state deletion, token upsert, audit row), tests that exercise a
successful/committing path use a committed `session_factory` (fresh engine
per test, mirroring `test_mobile_oauth_return.py`); tests that only exercise
early-exit validation rungs (which raise before any commit) use the ordinary
rolled-back `db` fixture.

Mocking: the httpx token-exchange call is mocked by patching
`backend.oauth.consent.httpx.AsyncClient` (patch-where-imported — consent.py
does `import httpx` at module scope, so this redirects only calls made from
inside that module). `oauth_client_secret` is a REAL pgcrypto-encrypted
column, decrypted in-DB by `complete_consent` itself via `pgp_sym_decrypt` —
seeded here via a raw `UPDATE ... SET oauth_client_secret = pgp_sym_encrypt(...)`,
mirroring `test_mobile_oauth_return.py::_make_oauth_server_committed`.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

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
from backend.oauth.consent import (
    ConsentClaimRefused,
    begin_consent,
    claim_consent,
    claim_handle_sha256,
    complete_consent,
)
from backend.tests.fixtures.oauth_consent import stream_via_post
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db():
    """Per-test rolled-back transaction — for validation-ladder rungs that
    raise before any commit happens."""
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
    """Fresh-engine sessionmaker for tests that must commit (begin_consent /
    the happy-path + one-time-use complete_consent flow)."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


async def _make_oauth_server(
    db: AsyncSession, *, with_secret: bool = True, name: str = "server"
) -> McpServer:
    server = McpServer(
        display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="oauth",
        oauth_client_id="client-123",
        oauth_authorize_url="https://idp.example.com/authorize",
        oauth_token_url="https://idp.example.com/token",
        oauth_scopes=["read", "write"],
    )
    db.add(server)
    await db.flush()
    if with_secret:
        await db.execute(
            text(
                "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt(:secret, :key)"
                " WHERE id = :id"
            ),
            {"secret": "client-secret-xyz", "key": KEY, "id": str(server.id)},
        )
    return server


async def _make_pending(
    db: AsyncSession,
    user: User,
    server: McpServer,
    *,
    reason: str = "initial",
    expires_at: datetime | None = None,
) -> OauthConsentPending:
    pending = OauthConsentPending(
        state=uuid.uuid4(),
        user_id=user.id,
        mcp_server_id=server.id,
        original_request_context={"reason": reason},
        expires_at=expires_at or (datetime.now(UTC) + timedelta(minutes=5)),
    )
    db.add(pending)
    await db.flush()
    return pending


async def _ensure_public_url(db_or_maker) -> None:
    from backend.db.models.tenant import TenantConfig

    async def _set(s: AsyncSession) -> None:
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test Tenant",
                app_display_name="Test App",
                public_url="https://collhive.example.com",
            )
            s.add(cfg)
        else:
            cfg.public_url = "https://collhive.example.com"
        await s.flush()

    if isinstance(db_or_maker, AsyncSession):
        await _set(db_or_maker)
    else:
        async with db_or_maker() as s:
            await _set(s)
            await s.commit()


def _mock_token_response(
    *,
    status_code: int = 200,
    access_token: str = "access-tok-123",
    refresh_token: str | None = "refresh-tok-456",
    expires_in: int | None = 3600,
    scope: str | None = "read write",
    json_body: dict | None = None,
):
    body = (
        json_body
        if json_body is not None
        else {
            "access_token": access_token,
            "token_type": "Bearer",
        }
    )
    if json_body is None:
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        if expires_in is not None:
            body["expires_in"] = expires_in
        if scope is not None:
            body["scope"] = scope
    return httpx.Response(
        status_code, json=body, request=httpx.Request("POST", "https://idp.example.com/token")
    )


def _patch_httpx_post(response: httpx.Response):
    """Patch consent.py's `httpx.AsyncClient` to return `response` from .post().

    Patches the module-level name as imported into consent.py (`import httpx`),
    per docs/claude-roles/CLAUDE-CODER.md's patch-where-imported rule.
    """
    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(return_value=response)
    mock_http.stream = stream_via_post(mock_http.post)
    return patch("backend.oauth.consent.httpx.AsyncClient", return_value=mock_http), mock_http


async def _decrypt_oauth_token_column(
    db: AsyncSession, column: str, user_id, mcp_server_id
) -> str | None:
    result = await db.execute(
        text(
            f"SELECT pgp_sym_decrypt({column}, :key) FROM oauth_tokens"  # noqa: S608
            " WHERE user_id = :u AND mcp_server_id = :s"
        ),
        {"key": KEY, "u": str(user_id), "s": str(mcp_server_id)},
    )
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# complete_consent — validation ladder (no commit reached; rolled-back db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_state_returns_400(db):
    server = await _make_oauth_server(db)

    with pytest.raises(Exception) as excinfo:
        await complete_consent(db, server.id, code="abc", state_str="not-a-uuid")

    assert excinfo.value.status_code == 400
    assert "Invalid state parameter" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_unknown_state_returns_400(db):
    server = await _make_oauth_server(db)
    unknown_state = str(uuid.uuid4())

    with pytest.raises(Exception) as excinfo:
        await complete_consent(db, server.id, code="abc", state_str=unknown_state)

    assert excinfo.value.status_code == 400
    assert "Invalid or expired state" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_expired_state_returns_400_and_deletes_row(db):
    user = await _make_user(db)
    server = await _make_oauth_server(db)
    past = datetime.now(UTC) - timedelta(seconds=1)
    pending = await _make_pending(db, user, server, expires_at=past)
    state_str = str(pending.state)

    with pytest.raises(Exception) as excinfo:
        await complete_consent(db, server.id, code="abc", state_str=state_str)

    assert excinfo.value.status_code == 400
    assert "expired" in str(excinfo.value.detail).lower()

    # The pending row must be deleted so a stale state can never be replayed.
    still_there = await db.get(OauthConsentPending, pending.state)
    assert still_there is None


@pytest.mark.asyncio
async def test_state_server_mismatch_returns_400_confused_deputy(db):
    """THE confused-deputy check: a state minted for server A cannot complete
    a callback for server B."""
    user = await _make_user(db)
    server_a = await _make_oauth_server(db, name="server-a")
    server_b = await _make_oauth_server(db, name="server-b")
    pending = await _make_pending(db, user, server_a)
    state_str = str(pending.state)

    with (
        patch("backend.oauth.consent.httpx.AsyncClient") as mock_client_cls,
        pytest.raises(Exception) as excinfo,
    ):
        await complete_consent(db, server_b.id, code="abc", state_str=state_str)

    assert excinfo.value.status_code == 400
    assert "State / server mismatch" in str(excinfo.value.detail)
    # No token exchange must have been attempted.
    mock_client_cls.assert_not_called()

    # Pending row is left as-is by the mismatch rung (only the ttl-expiry and
    # success rungs delete it) — pin actual behaviour.
    still_there = await db.get(OauthConsentPending, pending.state)
    assert still_there is not None
    assert still_there.mcp_server_id == server_a.id


@pytest.mark.asyncio
async def test_missing_client_secret_returns_500(db):
    await _ensure_public_url(db)
    user = await _make_user(db)
    server = await _make_oauth_server(db, with_secret=False)
    pending = await _make_pending(db, user, server)
    state_str = str(pending.state)

    with pytest.raises(Exception) as excinfo:
        await complete_consent(db, server.id, code="abc", state_str=state_str)

    assert excinfo.value.status_code == 500
    assert "client secret" in str(excinfo.value.detail).lower()


# ---------------------------------------------------------------------------
# complete_consent — IdP token-exchange failure (mocked httpx, committed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idp_non_2xx_surfaces_as_400(session_factory):
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        pending = await _make_pending(db, user, server)
        state_str = str(pending.state)
        await db.commit()

    error_response = _mock_token_response(
        status_code=400, json_body={"error": "invalid_grant", "error_description": "bad code"}
    )
    patcher, mock_http = _patch_httpx_post(error_response)

    async with session_factory() as db:
        with patcher, pytest.raises(Exception) as excinfo:
            await complete_consent(db, server.id, code="bad-code", state_str=state_str)

    assert excinfo.value.status_code == 400
    # An IdP refusal carrying an ``error`` field names it (with
    # its description) instead of the bare "IdP returned HTTP 400".
    assert (
        str(excinfo.value.detail)
        == f"{server.display_name} refused the sign-in: bad code (invalid_grant)"
    )

    # Not swallowed as a 500 — surfaced with the IdP's own error.
    # Pending row must NOT be consumed by a failed exchange (still one-time-use-able
    # is moot here since it's an outright failure, but pin: no partial deletion).
    async with session_factory() as db:
        still_there = await db.get(OauthConsentPending, pending.state)
        assert still_there is not None


@pytest.mark.asyncio
async def test_token_response_missing_access_token_returns_400(session_factory):
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        pending = await _make_pending(db, user, server)
        state_str = str(pending.state)
        await db.commit()

    ok_but_empty = _mock_token_response(json_body={"token_type": "Bearer"})
    patcher, _ = _patch_httpx_post(ok_but_empty)

    async with session_factory() as db:
        with patcher, pytest.raises(Exception) as excinfo:
            await complete_consent(db, server.id, code="abc", state_str=state_str)

    assert excinfo.value.status_code == 400
    assert "missing access_token" in str(excinfo.value.detail).lower()


# ---------------------------------------------------------------------------
# complete_consent — happy path + one-time use (mocked httpx, committed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_keeps_result_unclaimed_then_claim_stores_token(session_factory):
    """The callback's exchange stores NO token — the result waits,
    encrypted, on the pending row; the initiator's claim stores it."""
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        pending = await _make_pending(db, user, server, reason="initial")
        state_str = str(pending.state)
        user_id, server_id = user.id, server.id
        await db.commit()

    ok_response = _mock_token_response(
        access_token="plain-access-tok",
        refresh_token="plain-refresh-tok",
        expires_in=3600,
        scope="read write",
    )
    patcher, mock_http = _patch_httpx_post(ok_response)

    async with session_factory() as db:
        with patcher:
            handle = await complete_consent(
                db, server_id, code="auth-code-xyz", state_str=state_str
            )

    # Token exchange actually hit the mocked endpoint with the right grant.
    mock_http.post.assert_awaited_once()
    call_kwargs = mock_http.post.call_args.kwargs
    assert call_kwargs["data"]["grant_type"] == "authorization_code"
    assert call_kwargs["data"]["code"] == "auth-code-xyz"
    assert call_kwargs["data"]["client_secret"] == "client-secret-xyz"

    async with session_factory() as db:
        # Nothing stored yet, no consent audit yet.
        assert await _decrypt_oauth_token_column(db, "access_token", user_id, server_id) is None
        assert (
            await db.execute(select(AuditOauthEvent).where(AuditOauthEvent.user_id == user_id))
        ).first() is None
        row = await db.get(OauthConsentPending, pending.state)
        assert row is not None and row.completed_at is not None
        assert row.claim_handle_sha256 == claim_handle_sha256(handle)

        claimed = await claim_consent(db, handle, user_id)
        assert claimed.mcp_server_id == server_id

    async with session_factory() as db:
        # oauth_tokens row upserted, encrypted, decrypts to the plaintext exchanged.
        access = await _decrypt_oauth_token_column(db, "access_token", user_id, server_id)
        assert access == "plain-access-tok"

        refresh_row = await _decrypt_oauth_token_column(db, "refresh_token", user_id, server_id)
        assert refresh_row == "plain-refresh-tok"

        scopes, expires_at = (
            await db.execute(
                text(
                    "SELECT scopes, expires_at FROM oauth_tokens"
                    " WHERE user_id = :u AND mcp_server_id = :s"
                ),
                {"u": str(user_id), "s": str(server_id)},
            )
        ).one()
        assert scopes == ["read", "write"]
        assert expires_at > datetime.now(UTC) + timedelta(minutes=50)

        # Audit row recorded with the reason-mapped event type — at claim time.
        audit_row = (
            await db.execute(
                select(AuditOauthEvent).where(
                    AuditOauthEvent.user_id == user_id,
                    AuditOauthEvent.mcp_server_id == server_id,
                )
            )
        ).scalar_one()
        assert audit_row.event_type == OauthEventType.CONSENT_INITIAL

        # Pending row consumed (one-time use).
        gone = await db.get(OauthConsentPending, pending.state)
        assert gone is None


@pytest.mark.asyncio
async def test_second_callback_with_same_state_returns_400(session_factory):
    """One-time use: replaying a consumed state must fail, not re-exchange."""
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        pending = await _make_pending(db, user, server)
        state_str = str(pending.state)
        server_id = server.id
        await db.commit()

    ok_response = _mock_token_response()
    patcher, mock_http = _patch_httpx_post(ok_response)

    async with session_factory() as db:
        with patcher:
            await complete_consent(db, server_id, code="auth-code-1", state_str=state_str)

    # Second attempt with the SAME state — must be rejected, not re-exchanged.
    async with session_factory() as db:
        with patcher, pytest.raises(Exception) as excinfo:
            await complete_consent(db, server_id, code="auth-code-2", state_str=state_str)

    assert excinfo.value.status_code == 400
    assert "Invalid or expired state" in str(excinfo.value.detail)
    # Only the first exchange should have hit the IdP.
    assert mock_http.post.await_count == 1


@pytest.mark.asyncio
async def test_reason_renewal_maps_to_consent_renewal_event(session_factory):
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        pending = await _make_pending(db, user, server, reason="renewal")
        state_str = str(pending.state)
        user_id, server_id = user.id, server.id
        await db.commit()

    patcher, _ = _patch_httpx_post(_mock_token_response())
    async with session_factory() as db:
        with patcher:
            handle = await complete_consent(db, server_id, code="auth-code", state_str=state_str)
    async with session_factory() as db:
        await claim_consent(db, handle, user_id)

    async with session_factory() as db:
        audit_row = (
            await db.execute(
                select(AuditOauthEvent).where(
                    AuditOauthEvent.user_id == user_id,
                    AuditOauthEvent.mcp_server_id == server_id,
                )
            )
        ).scalar_one()
        assert audit_row.event_type == OauthEventType.CONSENT_RENEWAL


# ---------------------------------------------------------------------------
# begin_consent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_begin_consent_creates_pending_row_and_authorize_url(session_factory):
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user = await _make_user(db)
        server = await _make_oauth_server(db)
        await db.commit()

        authorize_url, state_str = await begin_consent(
            db, user.id, server, reason="initial", original_request_context={}
        )

        # Pending row created with the right server_id + a future expiry.
        pending = await db.get(OauthConsentPending, uuid.UUID(state_str))
        assert pending is not None
        assert pending.mcp_server_id == server.id
        assert pending.user_id == user.id
        assert pending.expires_at.replace(tzinfo=UTC) > datetime.now(UTC)
        assert pending.original_request_context["reason"] == "initial"

        # authorize_url carries state + redirect_uri + client_id.
        parsed = urlparse(authorize_url)
        qs = parse_qs(parsed.query)
        assert qs["state"] == [state_str]
        assert qs["client_id"] == [server.oauth_client_id]
        assert qs["redirect_uri"] == [
            f"https://collhive.example.com/api/oauth/mcp/{server.id}/callback"
        ]
        assert qs["response_type"] == ["code"]


# ---------------------------------------------------------------------------
# The initiating app claims the result (HTTP channels)
# ---------------------------------------------------------------------------

CLAIM_URL = "/api/oauth/consents/claim"


class _As:
    """A switchable ``get_current_user`` override: whoever ``user`` is now."""

    def __init__(self) -> None:
        self.user: User | None = None

    async def __call__(self):
        from backend.tests.integration.conftest import make_actor

        assert self.user is not None
        return make_actor(self.user)


def _app_as(who: _As):
    from backend.auth.jwt import get_current_user
    from backend.main import create_app

    app = create_app()
    app.dependency_overrides[get_current_user] = who
    return app


async def _started_consent(session_factory, *, reason: str = "initial"):
    """User A's pending consent, plus a second user B. Committed."""
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        user_a = await _make_user(db)
        user_b = await _make_user(db)
        server = await _make_oauth_server(db)
        pending = await _make_pending(db, user_a, server, reason=reason)
        await db.commit()
    return user_a, user_b, server, pending


async def _complete_callback(client, server_id, state, *, access_token="victim-access-tok"):
    """The IdP's redirect to the callback — unauthenticated, as from ANY
    browser. Returns the claim handle from the 303's fragment."""
    patcher, _ = _patch_httpx_post(_mock_token_response(access_token=access_token))
    with patcher:
        resp = await client.get(
            f"/api/oauth/mcp/{server_id}/callback",
            params={"code": "the-code", "state": str(state)},
        )
    assert resp.status_code == 303, resp.text
    location = resp.headers["location"]
    path, _, fragment = location.partition("#")
    assert path == f"/api/oauth/mcp/{server_id}/done"
    params = parse_qs(fragment)
    assert list(params) == ["collhive_claim"]
    return params["collhive_claim"][0], location


async def _token_count(session_factory, user_id, server_id) -> int:
    async with session_factory() as db:
        return (
            await db.execute(
                text("SELECT count(*) FROM oauth_tokens WHERE user_id = :u AND mcp_server_id = :s"),
                {"u": str(user_id), "s": str(server_id)},
            )
        ).scalar_one()


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", follow_redirects=False
    )


@pytest.mark.asyncio
async def test_attack_consent_completed_elsewhere_cannot_be_claimed_by_anyone_but_initiator(
    session_factory,
):
    """THE consent-forwarding attack. A starts a consent and forwards the authorize link;
    B completes it in B's browser (the unauthenticated callback). B — the
    holder of the handle — claims: refused, nothing stored for A (or B), the
    refusal audited, the result discarded. A, later holding the same handle,
    has nothing left to claim."""
    user_a, user_b, server, pending = await _started_consent(session_factory)
    who = _As()
    app = _app_as(who)
    async with _client(app) as client:
        handle, _ = await _complete_callback(client, server.id, pending.state)

        who.user = user_b
        refused = await client.post(CLAIM_URL, json={"handle": handle})
        assert refused.status_code == 400
        assert refused.json()["detail"]["code"] == "consent_claim_invalid"
        # Non-leaky: nothing about A, the server or the reason.
        assert str(user_a.id) not in refused.text
        assert "another user" not in refused.text

        who.user = user_a
        too_late = await client.post(CLAIM_URL, json={"handle": handle})
        assert too_late.status_code == 400
        assert too_late.json() == refused.json()

    assert await _token_count(session_factory, user_a.id, server.id) == 0
    assert await _token_count(session_factory, user_b.id, server.id) == 0
    async with session_factory() as db:
        assert await db.get(OauthConsentPending, pending.state) is None
        events = (
            (await db.execute(select(AuditOauthEvent).where(AuditOauthEvent.user_id == user_a.id)))
            .scalars()
            .all()
        )
        assert [e.event_type for e in events] == [OauthEventType.CONSENT_CLAIM_REFUSED]
        assert events[0].mcp_server_id == server.id
        assert events[0].payload == {
            "claimant_user_id": str(user_b.id),
            "reason": "not_initiator",
        }


@pytest.mark.asyncio
async def test_initiator_without_the_handle_has_nothing_to_claim(session_factory):
    """The forwarded link's handle stayed in B's browser: A's claim of any
    other handle is refused and nothing is stored on A's behalf."""
    user_a, _, server, pending = await _started_consent(session_factory)
    who = _As()
    who.user = user_a
    async with _client(_app_as(who)) as client:
        await _complete_callback(client, server.id, pending.state)
        resp = await client.post(CLAIM_URL, json={"handle": "x" * 43})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "consent_claim_invalid"
    assert await _token_count(session_factory, user_a.id, server.id) == 0
    async with session_factory() as db:
        # The result still waits (until it expires) — nothing claimed it.
        assert (await db.get(OauthConsentPending, pending.state)).completed_at is not None


@pytest.mark.asyncio
async def test_web_channel_happy_path_claim_stores_token_once(session_factory):
    """Web/admin channel: the callback 303s to the done page with the handle
    in the fragment; the initiator's claim stores the token; a second claim
    (single use) is refused."""
    user_a, _, server, pending = await _started_consent(session_factory, reason="renewal")
    who = _As()
    who.user = user_a
    async with _client(_app_as(who)) as client:
        handle, location = await _complete_callback(
            client, server.id, pending.state, access_token="a-own-tok"
        )
        # Old desktop builds treated a final URL with "code=" as success; the
        # redirect leaves none (they now report a failed connection).
        assert "code=" not in location
        done = await client.get(location.partition("#")[0])
        assert done.status_code == 200
        assert done.headers["cache-control"] == "no-store"
        assert handle not in done.text  # the page reads it from the fragment

        claimed = await client.post(CLAIM_URL, json={"handle": handle})
        assert claimed.status_code == 200, claimed.text
        assert claimed.json() == {
            "mcp_server_id": str(server.id),
            "mcp_server_display_name": server.display_name,
        }
        again = await client.post(CLAIM_URL, json={"handle": handle})
        assert again.status_code == 400
        assert again.json()["detail"]["code"] == "consent_claim_invalid"

    async with session_factory() as db:
        assert await _decrypt_oauth_token_column(db, "access_token", user_a.id, server.id) == (
            "a-own-tok"
        )
        events = (
            (await db.execute(select(AuditOauthEvent).where(AuditOauthEvent.user_id == user_a.id)))
            .scalars()
            .all()
        )
        assert [e.event_type for e in events] == [OauthEventType.CONSENT_RENEWAL]


@pytest.mark.asyncio
async def test_claim_after_the_consent_window_is_refused_and_discarded(session_factory):
    """The handle is valid only inside the consent TTL."""
    user_a, _, server, pending = await _started_consent(session_factory)
    who = _As()
    who.user = user_a
    async with _client(_app_as(who)) as client:
        handle, _ = await _complete_callback(client, server.id, pending.state)
        async with session_factory() as db:
            await db.execute(
                text(
                    "UPDATE oauth_consent_pending SET expires_at = now() - interval '1 second'"
                    " WHERE state = :s"
                ),
                {"s": str(pending.state)},
            )
            await db.commit()
        resp = await client.post(CLAIM_URL, json={"handle": handle})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "consent_claim_invalid"
    assert await _token_count(session_factory, user_a.id, server.id) == 0
    async with session_factory() as db:
        assert await db.get(OauthConsentPending, pending.state) is None


@pytest.mark.asyncio
async def test_claim_consent_reasons(session_factory):
    """The service-level reasons behind the one HTTP refusal."""
    user_a, user_b, server, pending = await _started_consent(session_factory)
    patcher, _ = _patch_httpx_post(_mock_token_response())
    async with session_factory() as db:
        with patcher:
            handle = await complete_consent(db, server.id, "c", str(pending.state))
    async with session_factory() as db:
        with pytest.raises(ConsentClaimRefused) as unknown:
            await claim_consent(db, "not-a-handle", user_a.id)
    assert unknown.value.reason == "unknown"
    async with session_factory() as db:
        with pytest.raises(ConsentClaimRefused) as other:
            await claim_consent(db, handle, user_b.id)
    assert other.value.reason == "not_initiator"


@pytest.mark.asyncio
async def test_unclaimed_result_is_encrypted_at_rest_and_handle_stored_only_hashed(
    session_factory,
):
    user_a, _, server, pending = await _started_consent(session_factory)
    async with _client(_app_as(_As())) as client:
        handle, _ = await _complete_callback(
            client, server.id, pending.state, access_token="secret-at-rest-tok"
        )
    async with session_factory() as db:
        row = (
            await db.execute(
                text(
                    "SELECT result_ciphertext, claim_handle_sha256, pkce_code_verifier,"
                    " pgp_sym_decrypt(result_ciphertext, :key) AS plain"
                    " FROM oauth_consent_pending WHERE state = :s"
                ),
                {"key": KEY, "s": str(pending.state)},
            )
        ).one()
    assert b"secret-at-rest-tok" not in bytes(row.result_ciphertext)
    assert b"refresh-tok-456" not in bytes(row.result_ciphertext)
    assert "secret-at-rest-tok" in row.plain  # the real key decrypts it
    assert row.claim_handle_sha256 == claim_handle_sha256(handle)
    assert handle not in row.claim_handle_sha256
    assert row.pkce_code_verifier is None


@pytest.mark.asyncio
async def test_reaper_deletes_expired_unclaimed_results(session_factory):
    from backend.services.oauth_consent import reap_expired_oauth_consent

    user_a, _, server, expired = await _started_consent(session_factory)
    async with session_factory() as db:
        live = await _make_pending(db, user_a, server)
        await db.commit()
    async with _client(_app_as(_As())) as client:
        await _complete_callback(client, server.id, expired.state)
        await _complete_callback(client, server.id, live.state)
    async with session_factory() as db:
        await db.execute(
            text(
                "UPDATE oauth_consent_pending SET expires_at = now() - interval '1 minute'"
                " WHERE state = :s"
            ),
            {"s": str(expired.state)},
        )
        await db.commit()

    assert await reap_expired_oauth_consent() >= 1

    async with session_factory() as db:
        assert await db.get(OauthConsentPending, expired.state) is None
        assert (await db.get(OauthConsentPending, live.state)).completed_at is not None


def _post_message_targets(page: str) -> list[str]:
    """The ``origins`` array the page's script posts to."""
    import json
    import re

    m = re.search(r"var origins=(\[[^\]]*\]);", page)
    assert m, page
    return json.loads(m.group(1))


@pytest.mark.asyncio
async def test_post_message_targets_only_collhive_origins_never_star(session_factory, monkeypatch):
    """The done page and the error page post to CollHive's own origins only:
    public_url, frontend_url, the admin portal (ADMIN_DOMAIN with public_url's
    scheme) and the http(s) CORS allowlist — never ``*``."""
    from backend.db.models.tenant import TenantConfig

    monkeypatch.setenv("ADMIN_DOMAIN", "admin.example.com")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://cors.example.com:8443,*,file://")
    monkeypatch.delenv("ADMIN_PORTAL_ORIGIN", raising=False)
    monkeypatch.delenv("WEB_ALLOWED_ORIGIN", raising=False)
    await _ensure_public_url(session_factory)
    async with session_factory() as db:
        cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one()
        previous_frontend = cfg.frontend_url
        cfg.frontend_url = "https://chat.example.com/"
        await db.commit()
    expected = [
        "https://collhive.example.com",
        "https://chat.example.com",
        "https://admin.example.com",
        "https://cors.example.com:8443",
    ]
    try:
        async with _client(_app_as(_As())) as client:
            server_id = uuid.uuid4()
            done = await client.get(f"/api/oauth/mcp/{server_id}/done")
            error = await client.get(
                f"/api/oauth/mcp/{server_id}/callback", params={"error": "access_denied"}
            )
        for page in (done.text, error.text):
            targets = _post_message_targets(page)
            assert targets == expected
            assert "*" not in targets
            assert "'*'" not in page and '"*"' not in page
            assert "postMessage(msg,origins[i])" in page
        assert "collhive_claim" in done.text
        assert "collhive-oauth-callback" in done.text
    finally:
        async with session_factory() as db:
            cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one()
            cfg.frontend_url = previous_frontend
            await db.commit()


@pytest.mark.asyncio
async def test_done_page_strips_the_handle_before_any_opener_check(session_factory):
    """The fragment is removed from the address bar
    and history FIRST — a forwarded-link tab (no opener) must not keep
    ``#collhive_claim=…`` for someone to ask for. The no-opener copy is the
    page's default; the opener copy is shown only by the script."""
    await _ensure_public_url(session_factory)
    async with _client(_app_as(_As())) as client:
        server_id = uuid.uuid4()
        done = (await client.get(f"/api/oauth/mcp/{server_id}/done")).text
        error = (
            await client.get(f"/api/oauth/mcp/{server_id}/callback", params={"error": "denied"})
        ).text
    for page in (done, error):
        script = page[page.index("<script>") :]
        strip = script.index("history.replaceState(null,'',window.location.pathname)")
        assert strip < script.index("window.opener")
        # The handle is read before the strip, so the opener still gets it.
        if page is done:
            assert script.index("collhive_claim") < strip
    assert "<div id='collhive-opener' hidden>" in done
    assert "<div id='collhive-no-opener'>" in done
    assert "Nothing was connected. Close this tab." in done
    assert "update the app" in done


@pytest.mark.asyncio
async def test_no_loopback_post_message_origins_in_production(session_factory, monkeypatch):
    """A production install with no
    CORS_ALLOW_ORIGINS falls back to the dev defaults (localhost:3000/3001/
    5173) — those never become postMessage targets in production."""
    from backend.services.oauth_consent import consent_message_origins

    await _ensure_public_url(session_factory)
    monkeypatch.delenv("ADMIN_DOMAIN", raising=False)
    dev_defaults = [
        "https://localhost:3000",
        "http://localhost:3001",
        "http://127.0.0.1:5173",
        "http://[::1]:8000",
        "http://app.localhost",
    ]

    monkeypatch.setenv("ENVIRONMENT", "production")
    assert "https://collhive.example.com" in await consent_message_origins(dev_defaults)
    for origin in await consent_message_origins(dev_defaults):
        assert "localhost" not in origin and "127.0.0.1" not in origin and "::1" not in origin

    monkeypatch.setenv("ENVIRONMENT", "dev")
    assert set(dev_defaults) <= set(await consent_message_origins(dev_defaults))


@pytest.mark.asyncio
async def test_claim_body_never_logged(session_factory, caplog, monkeypatch):
    """With LOG_REQUEST_BODIES=true a refused claim
    (a 400) must not log its body — the handle."""
    import logging

    monkeypatch.setenv("LOG_REQUEST_BODIES", "true")
    user_a, _, _, _ = await _started_consent(session_factory)
    who = _As()
    who.user = user_a
    secret_handle = "leaky-claim-handle-0123456789"
    with caplog.at_level(logging.DEBUG):
        async with _client(_app_as(who)) as client:
            resp = await client.post(CLAIM_URL, json={"handle": secret_handle})
    assert resp.status_code == 400
    assert any("credential-bearing route" in r.getMessage() for r in caplog.records)
    for record in caplog.records:
        assert secret_handle not in record.getMessage()
        for value in vars(record).values():
            if isinstance(value, str):
                assert secret_handle not in value
