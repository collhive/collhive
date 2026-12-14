"""Integration tests for local (email + password) accounts.

Covers POST /api/auth/local/login (cookie + bearer transport), POST
/api/auth/local/setup (token in the BODY), POST
/api/auth/me/password, the credential_version session-staleness
chokepoint, the in-process login rate limiter (per-IP keying + success
clearing the per-email bucket), the exactly-one
bootstrap-admin schema invariant, the
auth_sources=oidc bootstrap-admin exception, bootstrap idempotence, the
production boot guard, and the no-plaintext-in-logs /
no-enumeration invariants.

Requires a real PostgreSQL instance. Routes under test go through the
service-layer session seam (``backend/services/_session.py``), which the
suite's autouse ``patch_app_db_session`` fixture (``conftest.py``) already
redirects to the test database — no local ``get_db`` override needed here
(mirrors ``test_cookie_auth_fallback.py``'s simpler pattern, not
``test_native_auth.py``'s, since nothing here needs a second override).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.auth.password as password_module
from backend.auth.password import hash_password
from backend.auth.rate_limit import reset_all as reset_rate_limits
from backend.auth.session import _COOKIE_NAME
from backend.constants import (
    LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS,
    LOGIN_RATE_LIMIT_PER_IP_MAX_ATTEMPTS,
    MIN_LOCAL_PASSWORD_LENGTH,
)
from backend.db.constants import AuthSource, TenantAuthSources
from backend.db.models.identity import User, UserSetupToken
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.services import auth_local as auth_local_service
from backend.services._auth_shared import get_setup_token_by_hash
from backend.services.errors import InternalStateError, ValidationError
from backend.tests.integration.conftest import ASYNC_URL

_PASSWORD = "correct-horse-battery"
assert len(_PASSWORD) >= MIN_LOCAL_PASSWORD_LENGTH


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine(ASYNC_URL)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def sf(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def _isolated_rate_limits():
    """Every test starts with a clean rate-limit bucket set — these buckets are
    process-global (in-process, by design; see backend/auth/rate_limit.py)."""
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    for var in ("ENVIRONMENT", "BOOTSTRAP_ADMIN_EMAIL"):
        monkeypatch.delenv(var, raising=False)


async def _ensure_tenant_config(sf: async_sessionmaker, *, auth_sources: str = "local") -> None:
    async with sf() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url="https://collhive.example.com",
                auth_sources=auth_sources,
            )
            s.add(cfg)
        else:
            cfg.public_url = "https://collhive.example.com"
            cfg.auth_sources = auth_sources
        await s.commit()


async def _make_local_user(
    sf: async_sessionmaker,
    *,
    password: str | None = _PASSWORD,
    active: bool = True,
    is_admin: bool = False,
    is_bootstrap_admin: bool = False,
) -> User:
    async with sf() as s:
        await s.flush()
        user = User(
            email=f"local-{uuid.uuid4()}@test.com",
            display_name="Local User",
            role="admin" if is_admin else "user",
            auth_source=AuthSource.LOCAL,
            active=active,
            password_hash=hash_password(password) if password else None,
            is_bootstrap_admin=is_bootstrap_admin,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _clear_bootstrap_admin_flag(sf: async_sessionmaker) -> None:
    """Test isolation: this file's ``_clean_slate`` truncation is
    MODULE-scoped (real commits, not a rolled-back transaction — several
    tests in this file mint real users), and ``is_bootstrap_admin`` is
    schema-enforced to AT MOST ONE ``true`` row across the whole table.
    Call this before any test that asserts "no bootstrap admin exists yet"
    or that mints one via ``mint_bootstrap_admin``, so it starts from a
    clean slate regardless of what an earlier test in this module left
    behind."""
    async with sf() as s:
        await s.execute(
            sa.update(User).where(User.is_bootstrap_admin == True).values(is_bootstrap_admin=False)  # noqa: E712
        )
        await s.commit()


def _client(app, *, client_host: str | None = None) -> AsyncClient:
    transport_kwargs = {"app": app}
    if client_host is not None:
        transport_kwargs["client"] = (client_host, 12345)
    return AsyncClient(transport=ASGITransport(**transport_kwargs), base_url="http://test")


# ---------------------------------------------------------------------------
# Login happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_bearer_happy_path(sf):
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["transport"] == "bearer"
        assert body["token"]

        me = await client.get("/api/me", headers={"Authorization": f"Bearer {body['token']}"})
        assert me.status_code == 200
        assert me.json()["email"] == user.email
        # /api/me carries the fixed role, a plain string.
        assert me.json()["role"] == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_admin", "role", "admin_status"), [(False, "user", 403), (True, "admin", 200)]
)
async def test_admin_gate_follows_users_role_on_a_real_session(sf, is_admin, role, admin_status):
    """The admin dependency (``get_admin_user``) reads ``users.role``
    a real bearer session for a ``role='user'`` account gets
     403 on an admin route, an ``admin`` gets 200 — decided by the row, not
     by anything the test hands the app. /api/me reports the same role."""
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf, is_admin=is_admin)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        assert resp.status_code == 200, resp.text
        headers = {"Authorization": f"Bearer {resp.json()['token']}"}

        me = await client.get("/api/me", headers=headers)
        assert me.json()["role"] == role
        assert me.json()["is_dev_seed"] is False
        admin = await client.get("/api/admin/users", headers=headers)
        assert admin.status_code == admin_status, admin.text


@pytest.mark.asyncio
async def test_login_cookie_happy_path(sf):
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "cookie"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["transport"] == "cookie"
        assert _COOKIE_NAME in resp.cookies
        assert "collhive_csrf" in resp.cookies

        me = await client.get("/api/auth/web/me")
        assert me.status_code == 200
        assert me.json()["email"] == user.email


@pytest.mark.asyncio
async def test_login_wrong_password_rejected(sf):
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": "not-the-password", "transport": "bearer"},
        )
    assert resp.status_code == 401
    assert "invalid email or password" in resp.text.lower()


@pytest.mark.asyncio
async def test_login_inactive_user_rejected_generically(sf):
    """An inactive account gets the SAME generic 401 as a wrong password —
    not a distinguishing 403 (no enumeration)."""
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf, active=False)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid email or password"


@pytest.mark.asyncio
async def test_login_unknown_email_rejected_generically(sf):
    await _ensure_tenant_config(sf)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": "nobody@nowhere.test", "password": _PASSWORD, "transport": "bearer"},
        )
    assert resp.status_code == 401
    assert "invalid email or password" in resp.text.lower()


@pytest.mark.asyncio
async def test_login_failure_response_identical_across_failure_reasons(sf):
    """Unknown email, inactive account, wrong password, and an
    auth_sources=oidc-blocked local user ALL produce byte-identical
    status + body."""
    await _clear_bootstrap_admin_flag(sf)
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.OIDC)
    inactive_user = await _make_local_user(sf, active=False)
    blocked_user = await _make_local_user(sf, is_admin=False)  # not the bootstrap admin
    app = create_app()

    async with _client(app) as client:
        unknown = await client.post(
            "/api/auth/local/login",
            json={
                "email": "nobody-at-all@nowhere.test",
                "password": "wrong",
                "transport": "bearer",
            },
        )
        inactive = await client.post(
            "/api/auth/local/login",
            json={"email": inactive_user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        wrong_pw = await client.post(
            "/api/auth/local/login",
            json={
                "email": blocked_user.email,
                "password": "not-the-password",
                "transport": "bearer",
            },
        )
        oidc_blocked = await client.post(
            "/api/auth/local/login",
            json={"email": blocked_user.email, "password": _PASSWORD, "transport": "bearer"},
        )

    responses = [unknown, inactive, wrong_pw, oidc_blocked]
    for resp in responses:
        assert resp.status_code == 401, resp.text
        assert resp.json() == {"detail": "Invalid email or password"}


@pytest.mark.asyncio
async def test_login_unknown_email_still_pays_argon2_verification_cost(sf, monkeypatch):
    """Pins the TIMING-PARITY MECHANISM itself
    — the previous test above pins response BODY identity only;
    the dummy-hash call that keeps response TIME comparable was unpinned.
    A wall-clock assertion would be CI-flaky, so instead this spies on
    ``verify_password_async`` and asserts it is AWAITED EXACTLY ONCE, with
    the fixed dummy hash, on the unknown-email path — the same Argon2
    primitive a real wrong-password attempt pays for.

    Patched on ``backend.auth.password`` itself (not
    ``backend.services.auth_local``): ``local_login``'s unknown-email
    branch calls ``verify_dummy_password_async``, which calls
    ``verify_password_async`` via its OWN module's global name — that is
    the actual call site per docs/claude-roles/CLAUDE-CODER.md's "patch where imported" rule,
    not auth_local.py's separately-imported reference to the same function
    (which this branch never calls directly).

    Mutation-proved: removing the dummy-hash call on the unknown-email
    branch (exactly the regression this guards) turns this red
    with no clock involved.
    """
    await _ensure_tenant_config(sf)
    app = create_app()

    spy = AsyncMock(wraps=password_module.verify_password_async)
    monkeypatch.setattr(password_module, "verify_password_async", spy)

    submitted_password = "whatever-password-value-1"
    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={
                "email": "nobody-at-all@nowhere.test",
                "password": submitted_password,
                "transport": "bearer",
            },
        )
    assert resp.status_code == 401

    spy.assert_awaited_once_with(password_module._DUMMY_PASSWORD_HASH, submitted_password)


# ---------------------------------------------------------------------------
# Rate limiting (mutation-proved: exact threshold both sides)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_rate_limit_per_email(sf):
    """The (max_attempts)th attempt still evaluates; the (max_attempts+1)th is 429.

    Mutation-proved: an off-by-one in the limiter's comparison (``>`` vs
    ``>=``) flips which attempt first gets blocked — this pins the exact
    boundary, not just "eventually blocked".
    """
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        for _ in range(LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS):
            resp = await client.post(
                "/api/auth/local/login",
                json={"email": user.email, "password": "wrong", "transport": "bearer"},
            )
            assert resp.status_code == 401, resp.text

        blocked = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
    assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_login_success_clears_the_email_rate_limit_bucket(sf):
    """A successful login clears prior failed attempts against that email
    (a) — otherwise a few wrong guesses followed by
    the correct password leaves the account still partially rate-limited."""
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        for _ in range(LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS - 1):
            resp = await client.post(
                "/api/auth/local/login",
                json={"email": user.email, "password": "wrong", "transport": "bearer"},
            )
            assert resp.status_code == 401, resp.text

        success = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        assert success.status_code == 200, success.text

        # If the bucket had NOT been cleared on success, this loop would be
        # blocked after only ONE more attempt (MAX_ATTEMPTS - 1 already
        # recorded). With the bucket cleared, all MAX_ATTEMPTS evaluate.
        for _ in range(LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS):
            resp = await client.post(
                "/api/auth/local/login",
                json={"email": user.email, "password": "wrong", "transport": "bearer"},
            )
            assert resp.status_code == 401, resp.text

        blocked = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
    assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_login_rate_limit_per_ip_keyed_by_client_host(sf):
    """Two different client hosts get INDEPENDENT per-IP buckets — one
    host being rate-limited must not affect another. Uses distinct emails throughout so only the IP
    bucket, never
    the email bucket, can be the thing blocking a request."""
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app, client_host="10.10.0.1") as client_a:
        for i in range(LOGIN_RATE_LIMIT_PER_IP_MAX_ATTEMPTS):
            resp = await client_a.post(
                "/api/auth/local/login",
                json={
                    "email": f"nobody-{i}-{uuid.uuid4()}@nowhere.test",
                    "password": "wrong",
                    "transport": "bearer",
                },
            )
            assert resp.status_code == 401, resp.text

        blocked = await client_a.post(
            "/api/auth/local/login",
            json={
                "email": f"nobody-final-{uuid.uuid4()}@nowhere.test",
                "password": "wrong",
                "transport": "bearer",
            },
        )
        assert blocked.status_code == 429

    # A DIFFERENT client host has its own, still-empty bucket.
    async with _client(app, client_host="10.10.0.2") as client_b:
        resp = await client_b.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_login_success_does_not_count_toward_per_ip_rate_limit(sf):
    """Successful logins never count toward the per-IP bucket
    — otherwise a run of legitimate sign-ins from one
    address (e.g. behind a proxy with FORWARDED_ALLOW_IPS unset) could
    exhaust the whole deployment's login budget."""
    await _ensure_tenant_config(sf)
    users = [await _make_local_user(sf) for _ in range(LOGIN_RATE_LIMIT_PER_IP_MAX_ATTEMPTS + 1)]
    app = create_app()

    async with _client(app, client_host="10.10.0.9") as client:
        for user in users:
            resp = await client.post(
                "/api/auth/local/login",
                json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
            )
            assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Stale credential_version rejected after a password change (mutation-proved)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_rejected_after_password_change(sf):
    """A bearer session minted before a password change 401s on its NEXT use
    after the change — the change bumps credential_version, and the
    session's own snapshot of it goes stale immediately (not just at its
    idle/absolute timeout)."""
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        login = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        token = login.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        # The token works before the change.
        assert (await client.get("/api/me", headers=headers)).status_code == 200

        changed = await client.post(
            "/api/auth/me/password",
            headers=headers,
            json={"current_password": _PASSWORD, "new_password": "a-new-long-password-99"},
        )
        assert changed.status_code == 200, changed.text

        # The SAME token is now stale.
        stale = await client.get("/api/me", headers=headers)
    assert stale.status_code == 401

    # A fresh login with the NEW password works.
    app2 = create_app()
    async with _client(app2) as client2:
        relogin = await client2.post(
            "/api/auth/local/login",
            json={
                "email": user.email,
                "password": "a-new-long-password-99",
                "transport": "bearer",
            },
        )
    assert relogin.status_code == 200


@pytest.mark.asyncio
async def test_change_password_wrong_current_rejected(sf):
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    async with _client(app) as client:
        login = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        resp = await client.post(
            "/api/auth/me/password",
            headers=headers,
            json={"current_password": "wrong-current", "new_password": "another-new-password-1"},
        )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Setup token: single-use + expiry (mutation-proved); token in BODY only
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def setup_user(sf) -> User:
    async with sf() as s:
        await s.flush()
        user = User(
            email=f"setup-{uuid.uuid4()}@test.com",
            display_name="Needs Setup",
            role="user",
            auth_source=AuthSource.LOCAL,
            active=True,
            password_hash=None,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _seed_setup_token(
    sf: async_sessionmaker, user: User, *, ttl: timedelta = timedelta(hours=24)
) -> str:
    import hashlib
    import secrets

    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    async with sf() as s:
        s.add(
            UserSetupToken(
                user_id=user.id,
                token_hash=token_hash,
                expires_at=datetime.now(UTC) + ttl,
            )
        )
        await s.commit()
    return raw_token


@pytest.mark.asyncio
async def test_setup_token_sets_password_once_then_rejects_reuse(sf, setup_user):
    await _ensure_tenant_config(sf)
    raw_token = await _seed_setup_token(sf, setup_user)
    app = create_app()

    async with _client(app) as client:
        first = await client.post(
            "/api/auth/local/setup",
            json={"token": raw_token, "password": "brand-new-password-123"},
        )
        assert first.status_code == 200, first.text

        second = await client.post(
            "/api/auth/local/setup",
            json={"token": raw_token, "password": "another-password-456"},
        )
    assert second.status_code == 400

    # The password from the FIRST (successful) call is the one that sticks.
    async with _client(app) as client:
        login = await client.post(
            "/api/auth/local/login",
            json={
                "email": setup_user.email,
                "password": "brand-new-password-123",
                "transport": "bearer",
            },
        )
    assert login.status_code == 200


@pytest.mark.asyncio
async def test_setup_token_concurrent_redemption_exactly_one_succeeds(sf, setup_user):
    """Two setup_password() calls, against the SAME token, run truly
    CONCURRENTLY (asyncio.gather): exactly one succeeds, the other gets the
    generic "invalid or expired" rejection.

    Coverage regression: the
    sequential reuse test above (first call succeeds, SECOND call made
    only after the first has returned) is fully satisfied by
    ``setup_password``'s own non-consuming "already used" peek — added for
    the inactive-account check — even if the ATOMIC single-use
    guard inside ``_auth_shared.consume_setup_token`` (the ``UPDATE …
    WHERE used_at IS NULL … RETURNING``) were broken. That peek cannot
    protect against two callers racing through it at the same time — only
    the atomic UPDATE can. This test drives that race for real: each
    ``setup_password`` call opens its own DB connection (this test uses no
    ``db`` fixture, so ``conftest.py``'s ``_AppSessionFactory`` hands the
    service layer a fresh engine per call — see its own docstring), so
    Postgres itself serializes the two concurrent UPDATEs via row locking,
    not any in-process lock.

    Mutation-proved: removing ``UserSetupToken.used_at.is_(None)`` from
    ``consume_setup_token``'s WHERE clause makes BOTH concurrent calls
    succeed (both UPDATEs match by token_hash alone and "win").
    """
    await _ensure_tenant_config(sf)
    raw_token = await _seed_setup_token(sf, setup_user)

    results = await asyncio.gather(
        auth_local_service.setup_password(token=raw_token, password="first-attempt-password-1"),
        auth_local_service.setup_password(token=raw_token, password="second-attempt-password-2"),
        return_exceptions=True,
    )

    successes = [r for r in results if r is None]
    failures = [r for r in results if isinstance(r, ValidationError)]
    other_exceptions = [
        r for r in results if isinstance(r, BaseException) and not isinstance(r, ValidationError)
    ]
    assert not other_exceptions, f"unexpected exception(s): {other_exceptions!r}"
    assert len(successes) == 1, f"expected exactly one success, got: {results!r}"
    assert len(failures) == 1, f"expected exactly one rejection, got: {results!r}"
    assert failures[0].status_code == 400


@pytest.mark.asyncio
async def test_setup_token_expired_rejected(sf, setup_user):
    await _ensure_tenant_config(sf)
    raw_token = await _seed_setup_token(sf, setup_user, ttl=timedelta(hours=-1))
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/setup",
            json={"token": raw_token, "password": "brand-new-password-123"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_setup_token_unknown_rejected(sf):
    await _ensure_tenant_config(sf)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/setup",
            json={"token": "not-a-real-token", "password": "brand-new-password-123"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_setup_password_too_short_rejected(sf, setup_user):
    await _ensure_tenant_config(sf)
    raw_token = await _seed_setup_token(sf, setup_user)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/setup",
            json={"token": raw_token, "password": "short"},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_setup_token_rejected_for_inactive_account_without_consuming(sf, setup_user):
    """A setup link for a currently-INACTIVE account is rejected — with the
     SAME generic error as any other invalid token — and the token is left
     UNCONSUMED, so reactivating the account later leaves the link usable
    ."""
    await _ensure_tenant_config(sf)
    raw_token = await _seed_setup_token(sf, setup_user)
    async with sf() as s:
        u = await s.get(User, setup_user.id)
        u.active = False
        await s.commit()

    app = create_app()
    async with _client(app) as client:
        rejected = await client.post(
            "/api/auth/local/setup",
            json={"token": raw_token, "password": "brand-new-password-123"},
        )
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "Invalid or expired setup link"

    # The token was NOT consumed — reactivate the account and the SAME
    # token still works.
    async with sf() as s:
        u = await s.get(User, setup_user.id)
        u.active = True
        await s.commit()

    async with _client(app) as client:
        accepted = await client.post(
            "/api/auth/local/setup",
            json={"token": raw_token, "password": "brand-new-password-123"},
        )
    assert accepted.status_code == 200, accepted.text


# ---------------------------------------------------------------------------
# auth_sources=oidc hides local login except for THE bootstrap admin
# (gated on users.is_bootstrap_admin, not "any admin role")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oidc_only_blocks_ordinary_local_user(sf):
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.OIDC)
    user = await _make_local_user(sf, is_admin=False)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": user.email, "password": _PASSWORD, "transport": "bearer"},
        )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid email or password"


@pytest.mark.asyncio
async def test_oidc_only_blocks_non_bootstrap_admin_role_user(sf):
    """A local user with an ADMIN role but is_bootstrap_admin=False is
    blocked just like any other local user under auth_sources=oidc — the
    gate is the schema-enforced flag, not "any admin role" (previously
    ANY local admin bypassed this gate, so
    ``bootstrap-admin --email someone-else`` could mint an unlimited
    number of accounts that each bypassed the OIDC-only setting)."""
    await _clear_bootstrap_admin_flag(sf)
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.OIDC)
    admin_but_not_bootstrap = await _make_local_user(sf, is_admin=True, is_bootstrap_admin=False)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={
                "email": admin_but_not_bootstrap.email,
                "password": _PASSWORD,
                "transport": "bearer",
            },
        )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid email or password"


@pytest.mark.asyncio
async def test_oidc_only_still_allows_bootstrap_admin(sf):
    """The OIDC-lockout recovery path: THE bootstrap admin can always log
    in, even when auth_sources=oidc hides local login for everyone else."""
    await _clear_bootstrap_admin_flag(sf)
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.OIDC)
    admin = await _make_local_user(sf, is_admin=True, is_bootstrap_admin=True)
    app = create_app()

    async with _client(app) as client:
        resp = await client.post(
            "/api/auth/local/login",
            json={"email": admin.email, "password": _PASSWORD, "transport": "bearer"},
        )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Bootstrap admin: idempotence + exactly-one-ever (schema-enforced)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_admin_idempotent_reissues_link_and_invalidates_old(sf):
    await _clear_bootstrap_admin_flag(sf)
    await _ensure_tenant_config(sf)
    email = f"bootstrap-{uuid.uuid4()}@test.com"

    first = await auth_local_service.mint_bootstrap_admin(
        email, public_url="https://collhive.example.com"
    )
    assert first.created is True
    assert first.email == email
    # The bootstrap admin is a users.role='admin' row.
    async with sf() as s:
        minted = (await s.execute(sa.select(User).where(User.email == email))).scalar_one()
        assert minted.role == "admin"
        assert minted.is_bootstrap_admin is True

    second = await auth_local_service.mint_bootstrap_admin(
        email, public_url="https://collhive.example.com"
    )
    assert second.created is False
    assert second.email == email
    assert second.setup_token != first.setup_token

    app = create_app()
    async with _client(app) as client:
        old_link_attempt = await client.post(
            "/api/auth/local/setup",
            json={"token": first.setup_token, "password": "whatever-password-1"},
        )
        assert old_link_attempt.status_code == 400

        new_link_attempt = await client.post(
            "/api/auth/local/setup",
            json={"token": second.setup_token, "password": "whatever-password-1"},
        )
    assert new_link_attempt.status_code == 200


@pytest.mark.asyncio
async def test_bootstrap_admin_second_mint_different_email_reissues_existing_not_a_second_account(
    sf,
):
    """Exactly one bootstrap admin can ever exist.
    Minting with a DIFFERENT email while one already exists does NOT
    create a second account — it re-issues a fresh link for the EXISTING
    one and reports that account's own email, not the requested one."""
    await _clear_bootstrap_admin_flag(sf)
    await _ensure_tenant_config(sf)
    first_email = f"bootstrap-first-{uuid.uuid4()}@test.com"
    second_email = f"bootstrap-second-{uuid.uuid4()}@test.com"

    first = await auth_local_service.mint_bootstrap_admin(
        first_email, public_url="https://collhive.example.com"
    )
    assert first.created is True

    second = await auth_local_service.mint_bootstrap_admin(
        second_email, public_url="https://collhive.example.com"
    )
    assert second.created is False
    assert second.requested_email == second_email
    # Re-issued for the EXISTING account, not a new one under the requested email.
    assert second.email == first_email

    async with sf() as s:
        never_created = (
            await s.execute(sa.select(User).where(User.email == second_email))
        ).scalar_one_or_none()
        assert never_created is None

        bootstrap_admins_query = (
            sa.select(sa.func.count()).select_from(User).where(User.is_bootstrap_admin == True)  # noqa: E712
        )
        bootstrap_admins = (await s.execute(bootstrap_admins_query)).scalar_one()
        assert bootstrap_admins == 1


@pytest.mark.asyncio
async def test_bootstrap_admin_refuses_to_repurpose_non_admin_email(sf):
    await _clear_bootstrap_admin_flag(sf)
    await _ensure_tenant_config(sf)
    existing = await _make_local_user(sf, is_admin=False)

    with pytest.raises(InternalStateError):
        await auth_local_service.mint_bootstrap_admin(
            existing.email, public_url="https://collhive.example.com"
        )


# ---------------------------------------------------------------------------
# seed_tenant_config: fresh-install auth_sources default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_tenant_config_fresh_install_defaults_local_without_oidc(sf, monkeypatch):
    """A brand-new install's first-boot seed with no OIDC_ISSUER configured
    lands on auth_sources='local' — unchanged behaviour, pinned here
    alongside its OIDC counterpart below."""
    monkeypatch.setenv("PUBLIC_URL", "https://collhive.example.com")
    monkeypatch.delenv("OIDC_ISSUER", raising=False)
    async with sf() as s:
        await s.execute(sa.delete(TenantConfig))
        await s.commit()

    from backend import db as db_pkg  # noqa: PLC0415
    from backend.db.seed import seed_tenant_config  # noqa: PLC0415

    with patch.object(db_pkg.seed, "AsyncSessionLocal", sf):
        await seed_tenant_config()

    async with sf() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
    assert cfg.auth_sources == "local"


@pytest.mark.asyncio
async def test_seed_tenant_config_fresh_install_with_oidc_issuer_defaults_oidc(sf, monkeypatch):
    """A brand-new install's first-boot seed WITH OIDC_ISSUER configured
    lands on auth_sources='oidc' — mirrors migration 0097's own backfill
    rule for an UPGRADED deployment exactly.
    Previously this landed on 'local' regardless of OIDC_ISSUER, which
    both hid the SSO button (apps/admin's isOidcEnabled ANDs auth_sources)
    and left no local admin to fall back to — a fresh OIDC-configured
    install had no way in at all."""
    monkeypatch.setenv("PUBLIC_URL", "https://collhive.example.com")
    monkeypatch.setenv("OIDC_ISSUER", "https://idp.example.com")
    async with sf() as s:
        await s.execute(sa.delete(TenantConfig))
        await s.commit()

    from backend import db as db_pkg  # noqa: PLC0415
    from backend.db.seed import seed_tenant_config  # noqa: PLC0415

    try:
        with patch.object(db_pkg.seed, "AsyncSessionLocal", sf):
            await seed_tenant_config()

        async with sf() as s:
            cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        assert cfg.auth_sources == "oidc"
    finally:
        monkeypatch.delenv("OIDC_ISSUER", raising=False)


# ---------------------------------------------------------------------------
# Production boot guard
# ---------------------------------------------------------------------------


async def _deactivate_every_local_admin(sf: async_sessionmaker) -> None:
    """Test isolation helper: this file's ``_clean_slate`` truncation is
    MODULE-scoped (real commits, not a rolled-back transaction — several
    tests in this file mint real admin users), so a test asserting "zero
    active local admins exist" must clear out whatever earlier tests in
    THIS file left behind rather than assume a clean table."""
    async with sf() as s:
        await s.execute(
            sa.update(User).where(User.auth_source == AuthSource.LOCAL).values(active=False)
        )
        await s.commit()


@pytest.mark.asyncio
async def test_boot_guard_raises_when_auth_sources_local_no_admin_no_bootstrap_env(sf, monkeypatch):
    """The one genuinely unrecoverable state: auth_sources=local (the ONLY
    way in) with zero active local admins AND no BOOTSTRAP_ADMIN_EMAIL to
    mint one on the next boot."""
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.LOCAL)
    await _deactivate_every_local_admin(sf)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("BOOTSTRAP_ADMIN_EMAIL", raising=False)

    with pytest.raises(RuntimeError, match="no active local admin"):
        await auth_local_service.check_local_admin_boot_safety()


@pytest.mark.asyncio
async def test_boot_guard_does_not_raise_when_bootstrap_admin_email_is_set(sf, monkeypatch):
    """auth_sources=local, zero active local admins, but
    BOOTSTRAP_ADMIN_EMAIL is set — there IS a way in (the next boot's seed
    mints one) — must not raise (decision)."""
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.LOCAL)
    await _deactivate_every_local_admin(sf)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", "admin@example.com")

    await auth_local_service.check_local_admin_boot_safety()  # must not raise


@pytest.mark.asyncio
async def test_boot_guard_passes_with_active_local_admin_in_production(sf, monkeypatch):
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.LOCAL)
    await _make_local_user(sf, is_admin=True)
    monkeypatch.setenv("ENVIRONMENT", "production")

    await auth_local_service.check_local_admin_boot_safety()  # must not raise


@pytest.mark.asyncio
async def test_boot_guard_never_raises_when_auth_sources_includes_oidc(sf, monkeypatch, caplog):
    """auth_sources in ('oidc', 'both') always has SSO as a second way in,
    so the boot guard must NEVER raise there — even with zero active local
    admins (the previous version raised for
    'both' too, composing with a fresh-OIDC-install seeding bug into a
    crash loop on exactly the deployment shape this fix is for).
    It logs a WARNING instead."""
    await _deactivate_every_local_admin(sf)
    monkeypatch.setenv("ENVIRONMENT", "production")

    for auth_sources in (TenantAuthSources.OIDC, TenantAuthSources.BOTH):
        await _ensure_tenant_config(sf, auth_sources=auth_sources)
        caplog.clear()
        with caplog.at_level("WARNING"):
            await auth_local_service.check_local_admin_boot_safety()  # must not raise
        assert any("no active local admin" in r.getMessage().lower() for r in caplog.records), (
            f"expected a WARNING for auth_sources={auth_sources}"
        )


@pytest.mark.asyncio
async def test_boot_guard_is_a_noop_outside_production(sf, monkeypatch):
    await _ensure_tenant_config(sf, auth_sources=TenantAuthSources.LOCAL)
    monkeypatch.delenv("ENVIRONMENT", raising=False)

    await auth_local_service.check_local_admin_boot_safety()  # must not raise


# ---------------------------------------------------------------------------
# No plaintext credentials / setup tokens in logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_plaintext_password_or_token_in_logs(sf, caplog, monkeypatch, setup_user):
    """A REAL test of the no-credentials-in-logs invariant (the old
    version was vacuous: it never set
    LOG_REQUEST_BODIES=true, never inspected a record's `extra` fields
    [only `record.getMessage()`], and never touched the setup token at
    all). This one sets LOG_REQUEST_BODIES=true, drives a login (right AND
    wrong password), a setup call, AND a failing change-password call
    (/api/auth/me/password was once missing from
    `_NO_BODY_LOG_PATHS` despite `_maybe_log_body`'s own docstring already
    claiming "(login, change-password)" coverage), captures every emitted
    record's message AND every extra attribute on it, and asserts none of
    the secrets appear anywhere."""
    monkeypatch.setenv("LOG_REQUEST_BODIES", "true")
    await _ensure_tenant_config(sf)
    user = await _make_local_user(sf)
    app = create_app()

    secret_password = "super-secret-password-xyz"
    async with sf() as s:
        u = await s.get(User, user.id)
        u.password_hash = hash_password(secret_password)
        await s.commit()

    raw_setup_token = await _seed_setup_token(sf, setup_user)
    setup_password = "another-secret-password-abc"
    wrong_current_password = "wrong-current-pw-should-not-leak"
    attempted_new_password = "attempted-new-secret-password-1"

    with caplog.at_level(logging.DEBUG):
        async with _client(app) as client:
            login = await client.post(
                "/api/auth/local/login",
                json={"email": user.email, "password": secret_password, "transport": "bearer"},
            )
            await client.post(
                "/api/auth/local/login",
                json={"email": user.email, "password": "wrong-guess", "transport": "bearer"},
            )
            await client.post(
                "/api/auth/local/setup",
                json={"token": raw_setup_token, "password": setup_password},
            )
            # A FAILING change-password call — this is exactly the shape that
            # leaked the body: a 4xx status
            # routes through log_http_exception -> _maybe_log_body, which
            # (before this fix) logged the raw request body for any path
            # not in _NO_BODY_LOG_PATHS, and /api/auth/me/password wasn't
            # in it.
            token = login.json()["token"]
            change_resp = await client.post(
                "/api/auth/me/password",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "current_password": wrong_current_password,
                    "new_password": attempted_new_password,
                },
            )
            assert change_resp.status_code == 401, change_resp.text

    secrets_to_check = [
        secret_password,
        "wrong-guess",
        setup_password,
        raw_setup_token,
        wrong_current_password,
        attempted_new_password,
    ]
    for record in caplog.records:
        message = record.getMessage()
        for secret in secrets_to_check:
            assert secret not in message, f"{secret!r} leaked in log message: {message!r}"
        for field_name, field_value in vars(record).items():
            if not isinstance(field_value, str):
                continue
            for secret in secrets_to_check:
                assert secret not in field_value, (
                    f"{secret!r} leaked in record.{field_name} = {field_value!r}"
                )


@pytest.mark.asyncio
async def test_access_log_redacts_setup_token_path_segment(sf, caplog):
    """Defence in depth: ANY request whose path
    contains ``/setup/<something>`` has that segment redacted in both the
    access-log message and its `path` extra field — a backstop for the
    token-in-URL leak class even though the setup API itself no longer
    takes the token in the URL at all."""
    await _ensure_tenant_config(sf)
    app = create_app()

    secret_token = "SUPER-SECRET-TOKEN-VALUE-DO-NOT-LOG"
    with caplog.at_level(logging.INFO):
        async with _client(app) as client:
            await client.get(f"/api/auth/local/setup/{secret_token}")

    # Scoped to backend.* loggers only — httpx's OWN client-side request
    # log (a test-harness artifact of driving the ASGI app through a real
    # httpx client) legitimately names the raw URL it dialed; that isn't
    # part of this application's log output and isn't what this test guards.
    backend_records = [r for r in caplog.records if r.name.startswith("backend.")]
    assert backend_records, "expected at least the access-log record"
    for record in backend_records:
        message = record.getMessage()
        assert secret_token not in message, f"leaked in message: {message!r}"
        for field_name, field_value in vars(record).items():
            if isinstance(field_value, str):
                assert secret_token not in field_value, (
                    f"leaked in record.{field_name} = {field_value!r}"
                )


@pytest.mark.asyncio
async def test_setup_token_row_never_stores_raw_token(sf, setup_user):
    """user_setup_tokens.token_hash is never the raw token itself."""
    raw_token = await _seed_setup_token(sf, setup_user)
    async with sf() as s:
        row = await get_setup_token_by_hash(s, hashlib.sha256(raw_token.encode()).hexdigest())
        assert row is not None
