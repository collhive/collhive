"""Integration tests for the ``auth_sources`` admin setting.

Covers the REST surface only — the guard-rail business logic itself is
tested directly against the service layer in ``test_tenant_config_service.py``
(``set_auth_sources`` tests). Mirrors ``test_frontend_url.py``'s pattern for
driving ``backend/api/admin/tenant.py`` through a real ASGI app with a
committed session (the route calls ``db.commit()`` internally).

  1. PATCH /api/admin/tenant/auth-sources requires authentication.
  2. Happy path: 'both' → 200, persisted, returned in the response.
  3. 'oidc' with no oidc_issuer/client_id configured → 409, unchanged in
     the DB; with full config but no active bootstrap admin with
     a password → also 409; with both present → 200.
  4. 'local' with zero active local admins → 409, unchanged in the DB;
     with an active local admin who has no password → also 409;
     with a real one → 200.
  5. GET /api/admin/tenant/config includes auth_sources.
  6. GET /api/tenant/config (public, unauthenticated) includes auth_sources —
     the login pages read this before sign-in.
  7. PATCH
     /api/admin/tenant/config clearing oidc_client_id while auth_sources
     is 'oidc' and the only admin-role user is an SSO account (no
     bootstrap admin) → 409, oidc_client_id unchanged in the DB; the same
     clear succeeds (200) once a bootstrap admin with a password exists.
"""

import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app
from backend.tests.integration.conftest import make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def engine_committed():
    """This used to be
    a plain (sync-generator) ``@pytest.fixture`` that never disposed the
    engine it created — the underlying asyncpg connection was left for the
    garbage collector to reclaim at some ARBITRARY later point instead of
    at this fixture's own teardown, occasionally still "idle in
    transaction" when it went, which the NEXT test file's session-scoped
    ``_clean_slate`` ``TRUNCATE`` (``conftest.py``) then blocked on forever
    (ACCESS EXCLUSIVE waiting behind that connection's ACCESS SHARE) — a
    deterministic hang on the exact six-file selection this module's own
    docstring names. Disposing in a ``finally`` (not just after the
    ``yield``) makes teardown run even if the test itself raised.
    """
    eng = create_async_engine(ASYNC_URL)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture
def session_factory(engine_committed):
    return async_sessionmaker(engine_committed, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN", "ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)


async def _ensure_tenant_config_committed(
    sf: async_sessionmaker,
    *,
    oidc_issuer: str | None = None,
    oidc_client_id: str | None = None,
    auth_sources: str | None = None,
) -> None:
    async with sf() as s:
        result = await s.execute(sa.select(TenantConfig).limit(1))
        cfg = result.scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(tenant_name="Test", app_display_name="Test")
            s.add(cfg)
        cfg.oidc_issuer = oidc_issuer
        cfg.oidc_client_id = oidc_client_id
        if auth_sources is not None:
            cfg.auth_sources = auth_sources
        await s.commit()


async def _make_admin_user_committed(sf: async_sessionmaker) -> User:
    async with sf() as s:
        uid = uuid.uuid4()
        await s.flush()
        user = User(
            email=f"admin-{uid}@test.local",
            display_name="Test Admin",
            sso_subject=f"sub-admin-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_local_admin_user_committed(
    sf: async_sessionmaker,
    *,
    active: bool = True,
    is_bootstrap_admin: bool = False,
    password_hash: str | None = "not-a-real-hash",
) -> User:
    async with sf() as s:
        uid = uuid.uuid4()
        await s.flush()
        user = User(
            email=f"local-admin-{uid}@test.local",
            display_name="Local Admin",
            role="admin",
            auth_source="local",
            active=active,
            is_bootstrap_admin=is_bootstrap_admin,
            password_hash=password_hash,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _delete_committed_user(sf: async_sessionmaker, user: User) -> None:
    """Cleanup for ``_make_local_admin_user_committed`` — these committed rows are NOT rolled back,
    so a
    bootstrap admin left lying around collides with the next test's
    ``is_bootstrap_admin`` unique index, and any leftover active local
    admin would silently satisfy a later test's own guard check."""
    async with sf() as s:
        await s.execute(sa.delete(User).where(User.id == user.id))
        await s.commit()


def _make_app_with_db(sf: async_sessionmaker, admin_user: User | None = None):
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db

    if admin_user is not None:

        async def override_admin():
            return make_actor(admin_user)

        app.dependency_overrides[get_current_user] = override_admin
        app.dependency_overrides[get_admin_user] = override_admin

    return app


# ---------------------------------------------------------------------------
# 1. Auth required
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_auth_sources_requires_authentication(session_factory):
    await _ensure_tenant_config_committed(session_factory)
    app = _make_app_with_db(session_factory)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/auth-sources", json={"auth_sources": "both"})

    assert resp.status_code in (401, 403)


# ---------------------------------------------------------------------------
# 2. Happy path — 'both' always succeeds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_auth_sources_both_returns_200_and_persists(session_factory):
    await _ensure_tenant_config_committed(session_factory, oidc_issuer=None)
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/auth-sources", json={"auth_sources": "both"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["auth_sources"] == "both"

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        assert cfg.auth_sources == "both"


# ---------------------------------------------------------------------------
# 3. 'oidc' with no issuer configured -> 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_auth_sources_oidc_without_issuer_returns_409(session_factory):
    await _ensure_tenant_config_committed(session_factory, oidc_issuer=None)
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/auth-sources", json={"auth_sources": "oidc"})

    assert resp.status_code == 409, resp.text
    assert "oidc" in resp.json()["detail"].lower()

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        assert cfg.auth_sources != "oidc"


# ---------------------------------------------------------------------------
# 4. 'local' with zero active local admins -> 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_auth_sources_local_without_active_local_admin_returns_409(session_factory):
    # Starts at 'oidc' (not the column's own 'local' default) so the
    # post-failure assertion below actually proves nothing was written,
    # rather than trivially matching a default that was never touched.
    await _ensure_tenant_config_committed(session_factory, auth_sources="oidc")
    admin = await _make_admin_user_committed(session_factory)  # SSO admin, doesn't count
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/auth-sources", json={"auth_sources": "local"})

    assert resp.status_code == 409, resp.text
    assert "local" in resp.json()["detail"].lower()

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        assert cfg.auth_sources == "oidc"


@pytest.mark.asyncio
async def test_patch_auth_sources_local_with_active_local_admin_returns_200(session_factory):
    await _ensure_tenant_config_committed(session_factory)
    local_admin = await _make_local_admin_user_committed(session_factory)
    try:
        admin = await _make_admin_user_committed(session_factory)
        app = _make_app_with_db(session_factory, admin_user=admin)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/admin/tenant/auth-sources", json={"auth_sources": "local"}
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["auth_sources"] == "local"
    finally:
        await _delete_committed_user(session_factory, local_admin)


@pytest.mark.asyncio
async def test_patch_auth_sources_local_admin_without_password_returns_409(session_factory):
    """An active local admin who never completed
    their setup link (no password) must not satisfy the 'local' guard."""
    await _ensure_tenant_config_committed(session_factory, auth_sources="oidc")
    local_admin = await _make_local_admin_user_committed(session_factory, password_hash=None)
    try:
        admin = await _make_admin_user_committed(session_factory)
        app = _make_app_with_db(session_factory, admin_user=admin)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/admin/tenant/auth-sources", json={"auth_sources": "local"}
            )

        assert resp.status_code == 409, resp.text
        assert "local" in resp.json()["detail"].lower()
    finally:
        await _delete_committed_user(session_factory, local_admin)


# ---------------------------------------------------------------------------
# 4b. 'oidc' requires a working bootstrap admin too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_auth_sources_oidc_full_config_but_no_bootstrap_admin_returns_409(
    session_factory,
):
    # Explicit, known starting value (not the column default, and not
    # whatever a PRIOR test in this file happened to leave behind) so the
    # "unchanged" assertion below actually proves something.
    await _ensure_tenant_config_committed(
        session_factory,
        oidc_issuer="https://idp.example.com",
        oidc_client_id="some-client-id",
        auth_sources="both",
    )
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/auth-sources", json={"auth_sources": "oidc"})

    assert resp.status_code == 409, resp.text
    assert "bootstrap admin" in resp.json()["detail"].lower()

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        assert cfg.auth_sources != "oidc"


@pytest.mark.asyncio
async def test_patch_auth_sources_oidc_full_config_and_bootstrap_admin_returns_200(
    session_factory,
):
    await _ensure_tenant_config_committed(
        session_factory, oidc_issuer="https://idp.example.com", oidc_client_id="some-client-id"
    )
    bootstrap = await _make_local_admin_user_committed(session_factory, is_bootstrap_admin=True)
    try:
        admin = await _make_admin_user_committed(session_factory)
        app = _make_app_with_db(session_factory, admin_user=admin)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch(
                "/api/admin/tenant/auth-sources", json={"auth_sources": "oidc"}
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["auth_sources"] == "oidc"
    finally:
        await _delete_committed_user(session_factory, bootstrap)


# ---------------------------------------------------------------------------
# 5. GET /api/admin/tenant/config includes auth_sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_admin_tenant_config_includes_auth_sources(session_factory):
    await _ensure_tenant_config_committed(session_factory)
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/tenant/config")

    assert resp.status_code == 200, resp.text
    assert "auth_sources" in resp.json()


# ---------------------------------------------------------------------------
# 6. GET /api/tenant/config (public, unauthenticated) includes auth_sources
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_public_tenant_config_includes_auth_sources_no_auth_required(session_factory):
    await _ensure_tenant_config_committed(session_factory)
    app = _make_app_with_db(session_factory)  # no admin override — unauthenticated

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/tenant/config")

    assert resp.status_code == 200, resp.text
    assert "auth_sources" in resp.json()


# ---------------------------------------------------------------------------
# 7. PATCH /api/admin/tenant/config: clearing OIDC config must not leave
# nobody able to sign in — the SSO-only-deployment sequence:
# the only "admin" is an SSO user, and OIDC gets un-configured.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_tenant_config_clearing_oidc_client_id_sso_only_deployment_returns_409(
    session_factory,
):
    """auth_sources='oidc', full OIDC config, the ONLY admin-role user is
    an SSO account (no bootstrap admin at all) — clearing oidc_client_id
    through the GENERAL config PATCH (not set_auth_sources) would leave
    literally nobody able to sign in, since the SSO admin's own ability to
    authenticate depends on the very config being cleared."""
    await _ensure_tenant_config_committed(
        session_factory,
        oidc_issuer="https://idp.example.com",
        oidc_client_id="real-client-id",
        auth_sources="oidc",
    )
    admin = await _make_admin_user_committed(session_factory)  # the only admin, SSO
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/config", json={"oidc_client_id": None})

    assert resp.status_code == 409, resp.text
    assert "sign in" in resp.json()["detail"].lower()

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        assert cfg.oidc_client_id == "real-client-id"  # unchanged


@pytest.mark.asyncio
async def test_patch_tenant_config_clearing_oidc_client_id_allowed_with_bootstrap_admin(
    session_factory,
):
    """Positive control — the identical state above, but WITH an active
    bootstrap admin who has set a password: clearing the OIDC config
    succeeds, since local sign-in is still a real way in."""
    await _ensure_tenant_config_committed(
        session_factory,
        oidc_issuer="https://idp.example.com",
        oidc_client_id="real-client-id",
        auth_sources="oidc",
    )
    admin = await _make_admin_user_committed(session_factory)
    bootstrap = await _make_local_admin_user_committed(session_factory, is_bootstrap_admin=True)
    try:
        app = _make_app_with_db(session_factory, admin_user=admin)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.patch("/api/admin/tenant/config", json={"oidc_client_id": None})

        assert resp.status_code == 200, resp.text
        assert resp.json()["oidc_client_id"] is None
    finally:
        await _delete_committed_user(session_factory, bootstrap)


@pytest.mark.asyncio
async def test_patch_tenant_config_clearing_oidc_client_id_under_local_is_unaffected(
    session_factory,
):
    """The guard is deliberately a no-op under auth_sources='local' — OIDC
    fields don't factor into anyone's ability to sign in there, so an
    unrelated OIDC-field edit must never be blocked by a pre-existing,
    unrelated local-admin shortage."""
    await _ensure_tenant_config_committed(
        session_factory,
        oidc_issuer="https://idp.example.com",
        oidc_client_id="real-client-id",
        auth_sources="local",
    )
    admin = await _make_admin_user_committed(session_factory)  # SSO, doesn't count for 'local'
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch("/api/admin/tenant/config", json={"oidc_client_id": None})

    assert resp.status_code == 200, resp.text
    assert resp.json()["oidc_client_id"] is None
