"""Integration tests for the service extractions from backend/main.py.

Covers the four database-touching pieces moved out of ``backend/main.py``'s
startup lifespan (the ``while True`` / ``asyncio.sleep`` / catch-and-log loop
bodies stayed in ``main.py``; only the database work moved):

- ``backend.services.tenant_config.check_public_url_safety``
  (was ``_check_public_url_safety``)
- ``backend.services.mcp_servers.list_native_servers_for_refresh`` /
  ``write_refreshed_manifest`` (the two database halves of
  ``_refresh_all_manifests``'s two-phase sweep)
- ``backend.services.oauth_consent.reap_expired_oauth_consent``
  (was the DELETE inside ``_oauth_consent_reaper``)
- ``backend.services.auth_native.reap_expired_native_auth_codes``
  (was the DELETE inside ``_native_auth_codes_reaper``)

Mirrors the fixture shape of ``test_local_mcp_servers_service.py`` /
``test_tenant_config_service.py``: a per-test transactional ``db`` session
published via ``_current_test_session`` so the service functions (which use
the standard ``backend.services._session`` seam, not a fire-and-forget
writer) join the same rolled-back transaction as the test's own setup rows.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpServerKind,
)
from backend.db.models.configuration import McpServer
from backend.db.models.identity import NativeAuthCode, User
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.models.tenant import TenantConfig
from backend.services.auth_native import reap_expired_native_auth_codes
from backend.services.mcp_servers import list_native_servers_for_refresh, write_refreshed_manifest
from backend.services.oauth_consent import reap_expired_oauth_consent
from backend.services.tenant_config import check_public_url_safety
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


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN", "ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_native_mcp_server(
    db: AsyncSession, *, enabled: bool = True, base_url: str = "https://mcp.example.com"
) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url=base_url,
        kind=McpServerKind.NATIVE_MCP,
        enabled=enabled,
    )
    db.add(server)
    await db.flush()
    return server


async def _ensure_tenant_config(db: AsyncSession, **overrides) -> TenantConfig:
    """Upsert the singleton tenant_config row within the given session.

    ``tenant_config`` is not seeded by any migration (only ``system_config``
    is) — mirrors ``test_tenant_config_service.py``'s ``_ensure_tenant_config``.
    """
    result = await db.execute(select(TenantConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(tenant_name="Test", app_display_name="Test", **overrides)
        db.add(cfg)
    else:
        for key, value in overrides.items():
            setattr(cfg, key, value)
    await db.flush()
    return cfg


# ---------------------------------------------------------------------------
# check_public_url_safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_public_url_safety_raises_when_null(db):
    await _ensure_tenant_config(db, public_url=None)
    with pytest.raises(RuntimeError, match="public_url is NULL"):
        await check_public_url_safety()


@pytest.mark.asyncio
async def test_check_public_url_safety_passes_when_set(db):
    await _ensure_tenant_config(db, public_url="https://collhive.example.com")
    await check_public_url_safety()  # must not raise


@pytest.mark.asyncio
async def test_check_public_url_safety_raises_http_in_production(db, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    await _ensure_tenant_config(db, public_url="http://collhive.example.com")
    with pytest.raises(RuntimeError, match="https://"):
        await check_public_url_safety()


@pytest.mark.asyncio
async def test_check_public_url_safety_allows_https_in_production(db, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    await _ensure_tenant_config(db, public_url="https://collhive.example.com")
    await check_public_url_safety()  # must not raise


# ---------------------------------------------------------------------------
# list_native_servers_for_refresh / write_refreshed_manifest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_native_servers_for_refresh_only_enabled_native(db):
    enabled_native = await _make_native_mcp_server(db, enabled=True)
    await _make_native_mcp_server(db, enabled=False)  # disabled -- excluded
    wrapper = McpServer(
        display_name=f"Wrapper Server {uuid.uuid4().hex[:8]}",
        base_url="https://wrapper.example.com",
        kind=McpServerKind.WRAPPER,
        enabled=True,
    )
    db.add(wrapper)
    await db.flush()

    servers = await list_native_servers_for_refresh()

    ids = {s.id for s in servers}
    assert enabled_native.id in ids
    assert wrapper.id not in ids  # wrong kind, excluded even though enabled

    matched = next(s for s in servers if s.id == enabled_native.id)
    assert matched.id == enabled_native.id
    assert matched.base_url == enabled_native.base_url


@pytest.mark.asyncio
async def test_write_refreshed_manifest_updates_row(db):
    server = await _make_native_mcp_server(db)
    manifest = {"tools": [{"name": "do_thing", "inputSchema": {"type": "object"}}]}

    await write_refreshed_manifest(server.id, manifest)

    result = await db.execute(select(McpServer).where(McpServer.id == server.id))
    refreshed = result.scalar_one()
    assert refreshed.capability_manifest == manifest
    assert refreshed.manifest_refreshed_at is not None


@pytest.mark.asyncio
async def test_write_refreshed_manifest_noop_for_missing_server(db):
    # No server row for this id — must not raise (mirrors the pre-refactor
    # `if s is not None:` guard in backend/main.py's original
    # _refresh_all_manifests, for the case a server is deleted mid-sweep).
    await write_refreshed_manifest(uuid.uuid4(), {"tools": []})


# ---------------------------------------------------------------------------
# reap_expired_oauth_consent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reap_expired_oauth_consent_removes_only_expired(db):
    user = await _make_user(db)
    server = await _make_native_mcp_server(db)

    now = datetime.now(UTC)
    expired = OauthConsentPending(
        state=uuid.uuid4(),
        user_id=user.id,
        mcp_server_id=server.id,
        original_request_context={},
        expires_at=now - timedelta(minutes=5),
    )
    live = OauthConsentPending(
        state=uuid.uuid4(),
        user_id=user.id,
        mcp_server_id=server.id,
        original_request_context={},
        expires_at=now + timedelta(minutes=5),
    )
    db.add_all([expired, live])
    await db.flush()

    removed = await reap_expired_oauth_consent()

    assert removed == 1
    remaining_states = {r.state for r in (await db.execute(select(OauthConsentPending))).scalars()}
    assert expired.state not in remaining_states
    assert live.state in remaining_states


@pytest.mark.asyncio
async def test_reap_expired_oauth_consent_returns_zero_when_nothing_expired(db):
    assert await reap_expired_oauth_consent() == 0


# ---------------------------------------------------------------------------
# reap_expired_native_auth_codes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reap_expired_native_auth_codes_removes_only_expired(db):
    user = await _make_user(db)

    now = datetime.now(UTC)
    expired = NativeAuthCode(
        code=uuid.uuid4(),
        user_id=user.id,
        expires_at=now - timedelta(seconds=90),
    )
    live = NativeAuthCode(
        code=uuid.uuid4(),
        user_id=user.id,
        expires_at=now + timedelta(seconds=30),
    )
    db.add_all([expired, live])
    await db.flush()

    removed = await reap_expired_native_auth_codes()

    assert removed == 1
    remaining_codes = {r.code for r in (await db.execute(select(NativeAuthCode))).scalars()}
    assert expired.code not in remaining_codes
    assert live.code in remaining_codes


@pytest.mark.asyncio
async def test_reap_expired_native_auth_codes_returns_zero_when_nothing_expired(db):
    assert await reap_expired_native_auth_codes() == 0
