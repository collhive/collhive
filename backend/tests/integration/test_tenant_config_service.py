"""Integration tests for the Tenant Config SERVICE layer.

Proves the extraction in ``backend/services/tenant_config.py`` is directly
callable and HTTP-agnostic — this is what the Admin Control MCP tools
(``backend/admin_agent/tools/tenant_config.py`` /
``tenant_config_write.py``) call instead of going through the REST layer.
Mirrors ``test_llm_models_service.py``'s / ``test_system_config_service.py``'s
structure/fixture patterns exactly.

``tenant_config`` is a singleton row, seeded by migration ``0001`` — no
factory helper needed, every test starts from the row the migration inserts.

  1. get_tenant_config() returns the singleton row.
  2. update_tenant_config() persists a partial patch AND writes a
     CONFIG_FIX_APPLIED audit row; unset fields are left untouched
     (exclude_unset semantics).
  3. update_tenant_config() with a scheme-less public_url/frontend_url
     raises ValidationError(422); http:// in production raises too.
  4. update_tenant_config() setting oidc_issuer validates OIDC discovery
     BEFORE committing (mocked via httpx.MockTransport, mirroring
     test_http_wrapper_dispatch.py's pattern) and calls clear_oidc_cache()
     on success — even when oidc_issuer is set to an empty/falsy value
     (module-level "new_issuer" flag fires on model_fields_set membership,
     not truthiness — preserved from the pre-refactor router).
  5. A failed discovery (non-200 / missing keys / request error) raises
     ValidationError and does NOT commit the change.

Audit-row tests use a COMMITTED session (``session_factory``), not the
per-test rolled-back ``db`` fixture — ``write_admin_action`` is
fire-and-forget (``asyncio.create_task``) and opens its own DB session, so
the actor it references via FK must already be committed and visible to
that other session.

``set_auth_sources()`` tests, below the ``update_tenant_config``
ones:

  6. 'oidc' requires BOTH oidc_issuer+oidc_client_id configured AND an
     active bootstrap admin with a password — each missing condition on
     its own raises ConflictError (409) naming what's missing; both
     present succeeds.
  7. 'local' requires an active local admin who has ACTUALLY SET A
     PASSWORD (``require_password=True``) — zero active local admins, or
     one with no password, both raise 409; an inactive one doesn't count
     either.
  8. 'both' is ALWAYS allowed — even with no OIDC config, no bootstrap
     admin, AND no local admin, the one combination that would refuse
     both other values.
  9. A successful change persists and writes a CONFIG_FIX_APPLIED audit
     row (mirrors test 2 above for update_tenant_config).
 10. Switching TO 'oidc' bumps credential_version for every active,
     non-bootstrap local user (ending their sessions) but leaves the
     bootstrap admin's alone; a redundant re-submission of 'oidc' while
     already 'oidc' does not re-bump.
 11. The 'local' guard's count and the write are serialized (FOR UPDATE
     on tenant_config) against a concurrent deactivate_user, closing
     the TOCTOU window with a real interleaving
     — reproduced with two genuinely concurrent connections via
     ``session_factory``, not just documented.
"""

import asyncio
import os
import types
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    TenantAuthSources,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.schemas.tenant import TenantConfigPatch
from backend.services import _auth_shared
from backend.services import tenant_config as tenant_config_service_mod
from backend.services.errors import ConflictError, ValidationError
from backend.services.tenant_config import (
    get_tenant_config,
    set_auth_sources,
    update_tenant_config,
)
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
# Session factory for committed reads/writes (audit-row tests)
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


async def _make_local_admin_user(
    db: AsyncSession,
    *,
    active: bool = True,
    is_bootstrap_admin: bool = False,
    password_hash: str | None = "not-a-real-hash",
) -> User:
    """An ``auth_source=local`` admin user — what
    ``set_auth_sources``'s 'local' guard (``count_admins_able_to_sign_in``; previously
    ``count_active_local_admins``) is looking for. Distinct from
    ``_make_admin_user`` above, which makes an SSO (``sso_subject``-bearing)
    admin — the guard must NOT count those. ``password_hash=None`` makes a local admin who exists
    but cannot actually sign in right now."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"local-admin-{uid}@test.local",
        display_name="Local Admin",
        role="admin",
        auth_source="local",
        active=active,
        is_bootstrap_admin=is_bootstrap_admin,
        password_hash=password_hash,
    )
    db.add(user)
    await db.flush()
    return user


async def _make_committed_local_admin_user(
    session_factory: async_sessionmaker,
    *,
    active: bool = True,
    is_bootstrap_admin: bool = False,
    password_hash: str | None = "not-a-real-hash",
) -> User:
    """Committed-session counterpart of ``_make_local_admin_user`` — for
    tests that need the row visible to a genuinely SEPARATE connection
    (audit-row checks, the concurrent-writers test)."""
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-local-admin-{uid}@test.local",
            display_name="Committed Local Admin",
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


async def _delete_committed_user(session_factory: async_sessionmaker, user: User) -> None:
    """Cleanup for the committed-session helper users above — these rows are NOT rolled back like
    the ``db``
    fixture's, so a local admin left lying around after one test can
    silently satisfy ANOTHER test's 'at least one active local admin'
    guard check, or collide on the ``is_bootstrap_admin`` partial unique
    index if a later test also creates one."""
    async with session_factory() as s:
        await s.execute(sa_delete(User).where(User.id == user.id))
        await s.commit()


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


def _mock_httpx(monkeypatch, handler) -> None:
    """Patch tenant_config service's `httpx` name to a stand-in whose
    AsyncClient routes through httpx.MockTransport(handler).

    Mirrors test_http_wrapper_dispatch.py's `_mock_httpx` — patches the
    module-level name as *imported into backend/services/tenant_config.py*,
    not the global `httpx` module, so nothing else in the process is
    affected.
    """
    real_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_async_client(transport=httpx.MockTransport(handler))

    fake_httpx = types.SimpleNamespace(AsyncClient=_factory)
    monkeypatch.setattr(tenant_config_service_mod, "httpx", fake_httpx)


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


def _discovery_handler(*, status_code: int = 200, missing_keys: bool = False):
    def handler(request: httpx.Request) -> httpx.Response:
        if missing_keys:
            return httpx.Response(status_code, json={})
        return httpx.Response(
            status_code,
            json={
                "authorization_endpoint": "https://idp.example.com/auth",
                "jwks_uri": "https://idp.example.com/jwks",
            },
        )

    return handler


# ---------------------------------------------------------------------------
# get_tenant_config()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_tenant_config_returns_singleton_row(db):
    await _ensure_tenant_config(db)
    result = await get_tenant_config()
    assert result.id is not None
    assert result.app_display_name


# ---------------------------------------------------------------------------
# update_tenant_config() — happy path + audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_tenant_config_persists_changes_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    await _ensure_tenant_config_committed(session_factory)

    before = asyncio.all_tasks()
    result = await update_tenant_config(
        admin, TenantConfigPatch(welcome_message="Welcome via service")
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.welcome_message == "Welcome via service"

    async with session_factory() as s:
        refetched = await get_tenant_config()
        assert refetched.welcome_message == "Welcome via service"

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a CONFIG_FIX_APPLIED audit row"
        assert audit_row.confirmed_payload["welcome_message"] == "Welcome via service"


@pytest.mark.asyncio
async def test_update_tenant_config_only_touches_supplied_fields(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    before = await get_tenant_config()

    result = await update_tenant_config(admin, TenantConfigPatch(support_email="help@example.com"))

    assert result.support_email == "help@example.com"
    assert result.app_display_name == before.app_display_name  # untouched field preserved


# ---------------------------------------------------------------------------
# update_tenant_config() — public_url / frontend_url validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_tenant_config_public_url_no_scheme_raises_validation_error(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    with pytest.raises(ValidationError) as exc_info:
        await update_tenant_config(admin, TenantConfigPatch(public_url="example.com"))
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_update_tenant_config_frontend_url_http_in_production_raises_validation_error(
    db, monkeypatch
):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValidationError):
        await update_tenant_config(admin, TenantConfigPatch(frontend_url="http://chat.example.com"))


@pytest.mark.asyncio
async def test_update_tenant_config_valid_frontend_url_strips_trailing_slash(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    result = await update_tenant_config(
        admin, TenantConfigPatch(frontend_url="  https://chat.example.com/  ")
    )
    assert result.frontend_url == "https://chat.example.com"


# ---------------------------------------------------------------------------
# update_tenant_config() — OIDC discovery validation + cache clear
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_tenant_config_valid_oidc_issuer_validates_and_clears_cache(db, monkeypatch):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    _mock_httpx(monkeypatch, _discovery_handler())

    with patch.object(tenant_config_service_mod, "clear_oidc_cache") as mock_clear:
        result = await update_tenant_config(
            admin, TenantConfigPatch(oidc_issuer="https://idp.example.com")
        )

    assert result.oidc_issuer == "https://idp.example.com"
    mock_clear.assert_called_once()


@pytest.mark.asyncio
async def test_update_tenant_config_oidc_issuer_cleared_to_null_still_clears_cache(db):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    # oidc_issuer explicitly present (in model_fields_set) but falsy — the
    # pre-refactor router still fired clear_oidc_cache() in this case, and
    # skipped the discovery HTTP call entirely (no mock needed here).
    with patch.object(tenant_config_service_mod, "clear_oidc_cache") as mock_clear:
        result = await update_tenant_config(admin, TenantConfigPatch(oidc_issuer=None))

    assert result.oidc_issuer is None
    mock_clear.assert_called_once()


@pytest.mark.asyncio
async def test_update_tenant_config_oidc_discovery_non_200_raises_and_does_not_commit(
    db, monkeypatch
):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    _mock_httpx(monkeypatch, _discovery_handler(status_code=500))

    with pytest.raises(ValidationError) as exc_info:
        await update_tenant_config(admin, TenantConfigPatch(oidc_issuer="https://idp.example.com"))
    assert exc_info.value.status_code == 422

    refetched = await get_tenant_config()
    assert refetched.oidc_issuer != "https://idp.example.com"


@pytest.mark.asyncio
async def test_update_tenant_config_oidc_discovery_missing_keys_raises(db, monkeypatch):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)
    _mock_httpx(monkeypatch, _discovery_handler(missing_keys=True))

    with pytest.raises(ValidationError):
        await update_tenant_config(admin, TenantConfigPatch(oidc_issuer="https://idp.example.com"))


@pytest.mark.asyncio
async def test_update_tenant_config_oidc_discovery_request_error_raises(db, monkeypatch):
    admin = await _make_admin_user(db)
    await _ensure_tenant_config(db)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _mock_httpx(monkeypatch, handler)

    with pytest.raises(ValidationError):
        await update_tenant_config(admin, TenantConfigPatch(oidc_issuer="https://idp.example.com"))


# ---------------------------------------------------------------------------
# set_auth_sources() — guard rails
# ---------------------------------------------------------------------------


# --- 'oidc' guard: needs BOTH full OIDC config AND a working
# bootstrap admin -------------------------------------------------------


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_no_oidc_config_at_all_raises_conflict(db):
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = None
    cfg.oidc_client_id = None

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.OIDC)
    assert "issuer and client ID" in str(exc_info.value)
    assert "bootstrap admin" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_issuer_without_client_id_raises_conflict(db):
    """Issuer alone is not enough — TenantConfigResponse.oidc (and so the
    login pages' SSO button) stays None without a client_id too."""
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = "https://idp.example.com"
    cfg.oidc_client_id = None
    await _make_local_admin_user(db, is_bootstrap_admin=True)  # satisfies condition (b) alone

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.OIDC)
    assert "issuer and client ID" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_full_config_but_no_bootstrap_admin_raises_conflict(db):
    """Full OIDC config, but zero bootstrap admins — the OIDC-lockout
    recovery path this whole guard exists to protect wouldn't exist."""
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = "https://idp.example.com"
    cfg.oidc_client_id = "some-client-id"

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.OIDC)
    assert "bootstrap admin" in str(exc_info.value)
    assert "issuer and client ID" not in str(exc_info.value), (
        "the issuer/client_id problem must not be reported when it isn't the one that's missing"
    )


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_bootstrap_admin_without_password_raises_conflict(db):
    """A bootstrap admin row exists but never completed their setup link
    (no password) — the recovery path is not actually walkable yet."""
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = "https://idp.example.com"
    cfg.oidc_client_id = "some-client-id"
    await _make_local_admin_user(db, is_bootstrap_admin=True, password_hash=None)

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.OIDC)
    assert "bootstrap admin" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_inactive_bootstrap_admin_raises_conflict(db):
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = "https://idp.example.com"
    cfg.oidc_client_id = "some-client-id"
    await _make_local_admin_user(db, is_bootstrap_admin=True, active=False)

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.OIDC)
    assert "bootstrap admin" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_full_config_and_active_bootstrap_admin_succeeds(db):
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = "https://idp.example.com"
    cfg.oidc_client_id = "some-client-id"
    await _make_local_admin_user(db, is_bootstrap_admin=True)

    result = await set_auth_sources(admin, TenantAuthSources.OIDC)

    assert result.auth_sources == TenantAuthSources.OIDC


# --- 'local' guard: an admin who can't actually sign in
# (no password) does not count -------------------------------------------


@pytest.mark.asyncio
async def test_set_auth_sources_local_with_zero_active_local_admins_raises_conflict(db):
    admin = await _make_admin_user(db)  # an SSO admin — must not count
    await _ensure_tenant_config(db)

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.LOCAL)
    assert "no active local admin" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_auth_sources_local_with_active_local_admin_succeeds(db):
    admin = await _make_admin_user(db)
    await _make_local_admin_user(db)
    await _ensure_tenant_config(db)

    result = await set_auth_sources(admin, TenantAuthSources.LOCAL)

    assert result.auth_sources == TenantAuthSources.LOCAL


@pytest.mark.asyncio
async def test_set_auth_sources_local_bootstrap_admin_counts(db):
    """The guard's 'the bootstrap admin counts' clause — a lone
    ``is_bootstrap_admin=True`` local admin (with a password set) is
    enough on its own."""
    admin = await _make_admin_user(db)
    await _make_local_admin_user(db, is_bootstrap_admin=True)
    await _ensure_tenant_config(db)

    result = await set_auth_sources(admin, TenantAuthSources.LOCAL)

    assert result.auth_sources == TenantAuthSources.LOCAL


@pytest.mark.asyncio
async def test_set_auth_sources_local_inactive_local_admin_does_not_count(db):
    admin = await _make_admin_user(db)
    await _make_local_admin_user(db, active=False)
    await _ensure_tenant_config(db)

    with pytest.raises(ConflictError):
        await set_auth_sources(admin, TenantAuthSources.LOCAL)


@pytest.mark.asyncio
async def test_set_auth_sources_local_admin_without_password_does_not_count(db):
    """An active local admin who never completed
    their setup link (or whose credential was just reset) cannot actually
    sign in right now, so must not satisfy the 'local' guard."""
    admin = await _make_admin_user(db)
    await _make_local_admin_user(db, password_hash=None)
    await _ensure_tenant_config(db)

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.LOCAL)
    assert "no active local admin" in str(exc_info.value)


@pytest.mark.asyncio
async def test_set_auth_sources_local_admin_with_live_setup_link_counts(db):
    """An active local
    admin with NO password but an unexpired, UNUSED setup link is a real
    way in — they can complete the link and sign in — so the 'local' guard
    must succeed, not just when a password is already set."""
    admin = await _make_admin_user(db)
    link_admin = await _make_local_admin_user(db, password_hash=None)
    await _auth_shared.create_setup_token(
        db,
        user_id=link_admin.id,
        token_hash="fake-hash-for-test",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    await db.flush()
    await _ensure_tenant_config(db)

    result = await set_auth_sources(admin, TenantAuthSources.LOCAL)

    assert result.auth_sources == TenantAuthSources.LOCAL


@pytest.mark.asyncio
async def test_set_auth_sources_local_admin_with_expired_setup_link_does_not_count(db):
    """The setup-link credit above requires it to be UNEXPIRED — an
    admin whose only link has already timed out cannot actually use it to
    sign in, so must not count."""
    admin = await _make_admin_user(db)
    link_admin = await _make_local_admin_user(db, password_hash=None)
    await _auth_shared.create_setup_token(
        db,
        user_id=link_admin.id,
        token_hash="fake-hash-for-test",
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    await db.flush()
    await _ensure_tenant_config(db)

    with pytest.raises(ConflictError) as exc_info:
        await set_auth_sources(admin, TenantAuthSources.LOCAL)
    assert "no active local admin" in str(exc_info.value)


# --- 'both': always allowed, even when the above would ALL fail ---------


@pytest.mark.asyncio
async def test_set_auth_sources_both_always_allowed_with_nothing_configured(db):
    """The one combination that would refuse both other values — 'both'
    must still succeed unconditionally: no OIDC config, no bootstrap
    admin, AND no local admin at all."""
    admin = await _make_admin_user(db)
    cfg = await _ensure_tenant_config(db)
    cfg.oidc_issuer = None
    cfg.oidc_client_id = None

    result = await set_auth_sources(admin, TenantAuthSources.BOTH)

    assert result.auth_sources == TenantAuthSources.BOTH


# --- audit row ------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_auth_sources_persists_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    async with session_factory() as s:
        result = await s.execute(select(TenantConfig).limit(1))
        cfg = result.scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(tenant_name="Test", app_display_name="Test")
            s.add(cfg)
        cfg.oidc_issuer = "https://idp.example.com"
        await s.commit()

    before = asyncio.all_tasks()
    result = await set_auth_sources(admin, TenantAuthSources.BOTH)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.auth_sources == TenantAuthSources.BOTH

    async with session_factory() as s:
        refetched = await get_tenant_config()
        assert refetched.auth_sources == TenantAuthSources.BOTH

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a CONFIG_FIX_APPLIED audit row"
        assert audit_row.confirmed_payload == {"auth_sources": "both"}


# --- Switching to 'oidc' revokes live local sessions -----------


@pytest.mark.asyncio
async def test_set_auth_sources_switching_to_oidc_bumps_credential_version_for_local_users(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    bootstrap = await _make_committed_local_admin_user(session_factory, is_bootstrap_admin=True)
    other_local = await _make_committed_local_admin_user(session_factory)
    try:
        await _ensure_tenant_config_committed(session_factory)
        async with session_factory() as s:
            result = await s.execute(select(TenantConfig).limit(1))
            cfg = result.scalar_one()
            cfg.oidc_issuer = "https://idp.example.com"
            cfg.oidc_client_id = "some-client-id"
            cfg.auth_sources = "both"  # a real transition INTO oidc, not a no-op
            await s.commit()

        bootstrap_version_before = bootstrap.credential_version
        other_version_before = other_local.credential_version

        before = asyncio.all_tasks()
        result = await set_auth_sources(admin, TenantAuthSources.OIDC)
        await asyncio.gather(*(asyncio.all_tasks() - before))

        assert result.auth_sources == TenantAuthSources.OIDC

        async with session_factory() as s:
            refreshed_bootstrap = await s.get(User, bootstrap.id)
            refreshed_other = await s.get(User, other_local.id)
            assert refreshed_bootstrap.credential_version == bootstrap_version_before, (
                "the bootstrap admin's own session must survive the switch to oidc — "
                "revoking it would defeat the OIDC-lockout recovery path"
            )
            assert refreshed_other.credential_version == other_version_before + 1, (
                "every other active non-bootstrap local user's session must end"
            )

            audit_rows = (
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
            assert any(
                row.confirmed_payload.get("revoked_local_sessions") == 1 for row in audit_rows
            ), "expected the audit payload to record exactly one revoked session"
    finally:
        await _delete_committed_user(session_factory, bootstrap)
        await _delete_committed_user(session_factory, other_local)


@pytest.mark.asyncio
async def test_set_auth_sources_oidc_to_oidc_does_not_rebump_credential_version(
    session_factory,
):
    """A redundant re-submission of 'oidc' while ALREADY 'oidc' must not
    re-revoke sessions every time an admin re-saves the same value."""
    admin = await _make_committed_admin_user(session_factory)
    bootstrap = await _make_committed_local_admin_user(session_factory, is_bootstrap_admin=True)
    other_local = await _make_committed_local_admin_user(session_factory)
    try:
        await _ensure_tenant_config_committed(session_factory)
        async with session_factory() as s:
            result = await s.execute(select(TenantConfig).limit(1))
            cfg = result.scalar_one()
            cfg.oidc_issuer = "https://idp.example.com"
            cfg.oidc_client_id = "some-client-id"
            cfg.auth_sources = "oidc"  # already oidc
            await s.commit()

        other_version_before = other_local.credential_version

        before = asyncio.all_tasks()
        result = await set_auth_sources(admin, TenantAuthSources.OIDC)
        await asyncio.gather(*(asyncio.all_tasks() - before))

        assert result.auth_sources == TenantAuthSources.OIDC

        async with session_factory() as s:
            refreshed_other = await s.get(User, other_local.id)
            assert refreshed_other.credential_version == other_version_before, (
                "re-submitting the SAME value must not re-revoke sessions"
            )
    finally:
        await _delete_committed_user(session_factory, bootstrap)
        await _delete_committed_user(session_factory, other_local)


# --- TOCTOU — the 'local' guard's count is now serialized ------
# against a concurrent deactivate_user, not merely inside "the same
# transaction" as the write (that claim, on its own, never closed the
# window — see set_auth_sources's own docstring).


@pytest.mark.asyncio
async def test_set_auth_sources_local_guard_serializes_against_concurrent_deactivate(
    session_factory,
):
    """Reproduces an interleaving with two GENUINELY
    concurrent connections (session_factory, not the rolled-back ``db``
    fixture, which shares one connection and could not race with itself).

    Forces deactivate_user to acquire the tenant_config row lock FIRST and
    hold it (via a monkeypatched pause on
    ``_auth_shared.lock_tenant_config_row``, gated by asyncio.Event —
    deterministic, no sleep-based timing) while set_auth_sources('local')
    is fired concurrently and asserted to be BLOCKED, not racing ahead.
    Once deactivate_user commits (removing the platform's last active
    local admin — there is a separate SSO admin, so the OWN "zero admins
    platform-wide" guard does not itself block this), set_auth_sources
    unblocks, re-reads the local-admin count FRESH inside its own lock,
    finds zero, and correctly raises ConflictError (409) — the unguarded
    code instead let it commit 'local' with a stale count of 1.
    """
    from backend.services import _auth_shared as auth_shared_mod
    from backend.services.admin_users import deactivate_user

    admin = await _make_committed_admin_user(session_factory)  # SSO admin — satisfies the guard
    local_admin = await _make_committed_local_admin_user(session_factory)
    try:
        await _ensure_tenant_config_committed(session_factory)
        async with session_factory() as s:
            cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one()
            cfg.auth_sources = "both"  # known starting value != 'local'
            await s.commit()

        deactivate_locked = asyncio.Event()
        release_deactivate = asyncio.Event()
        real_lock = auth_shared_mod.lock_tenant_config_row

        async def patched_lock(db):
            await real_lock(db)
            deactivate_locked.set()
            await release_deactivate.wait()

        before = asyncio.all_tasks()
        with patch.object(auth_shared_mod, "lock_tenant_config_row", patched_lock):
            deactivate_task = asyncio.create_task(deactivate_user(admin, local_admin.id))
            await asyncio.wait_for(deactivate_locked.wait(), timeout=5)

            set_auth_sources_task = asyncio.create_task(
                set_auth_sources(admin, TenantAuthSources.LOCAL)
            )
            await asyncio.sleep(0.1)
            assert not set_auth_sources_task.done(), (
                "set_auth_sources must be BLOCKED on the tenant_config row lock "
                "while deactivate_user still holds it — if it's already done, "
                "the lock isn't actually serializing the two writers"
            )

            release_deactivate.set()

            deactivate_result = await asyncio.wait_for(deactivate_task, timeout=5)
            assert deactivate_result.active is False

            with pytest.raises(ConflictError) as exc_info:
                await asyncio.wait_for(set_auth_sources_task, timeout=5)
            assert "no active local admin" in str(exc_info.value)

        # deactivate_user's write_admin_action is fire-and-forget
        # (asyncio.create_task, backend/services/audit.py) — drain it
        # before this test's session_factory fixture disposes its engine,
        # or the background task's own AsyncSessionLocal-based connection
        # can be torn down mid-transaction, left "idle in transaction"
        # holding a lock the NEXT test file's _clean_slate TRUNCATE then
        # blocks on (a real hang observed once in the full combined suite —
        # not a flake in the lock/guard logic being tested here).
        pending = asyncio.all_tasks() - before
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)

        async with session_factory() as s:
            cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one()
            assert cfg.auth_sources != "local", (
                "must NOT have flipped to 'local' with zero active local admins — "
                "that would be exactly the lockout the race would cause"
            )
    finally:
        await _delete_committed_user(session_factory, local_admin)
