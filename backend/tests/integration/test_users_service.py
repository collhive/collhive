"""Integration tests for the users SERVICE layer.

Proves the extraction in ``backend/services/users.py`` is directly callable
and HTTP-agnostic. Mirrors ``test_audit_service.py``'s fixture pattern.

  1. list_stale_clients() returns [] when there is no tenant_config row, and
     when min_version_updated_at was never set — no cutoff exists.
  2. With a cutoff set: users whose last_seen_at is NULL or older than the
     cutoff are returned; users seen after the cutoff are not.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.services.users import list_stale_clients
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
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession, *, last_seen_at: datetime | None) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Stale Test User",
        sso_subject=f"sub-{uid}",
        role="user",
        last_seen_at=last_seen_at,
    )
    db.add(user)
    await db.flush()
    return user


async def _set_tenant_config(db: AsyncSession, *, min_version_updated_at: datetime | None) -> None:
    """Replace whatever tenant_config row exists (single-row table by convention)."""
    await db.execute(delete(TenantConfig))
    db.add(
        TenantConfig(
            tenant_name="Test Tenant",
            app_display_name="Test App",
            min_app_version="1.2.3" if min_version_updated_at is not None else None,
            min_version_updated_at=min_version_updated_at,
        )
    )
    await db.flush()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_tenant_config_row_returns_empty(db):
    await db.execute(delete(TenantConfig))
    await _make_user(db, last_seen_at=None)
    assert await list_stale_clients() == []


@pytest.mark.asyncio
async def test_no_cutoff_returns_empty(db):
    await _set_tenant_config(db, min_version_updated_at=None)
    await _make_user(db, last_seen_at=None)
    assert await list_stale_clients() == []


@pytest.mark.asyncio
async def test_stale_and_never_seen_returned_fresh_excluded(db):
    cutoff = datetime.now(UTC) - timedelta(days=1)
    await _set_tenant_config(db, min_version_updated_at=cutoff)

    never_seen = await _make_user(db, last_seen_at=None)
    stale = await _make_user(db, last_seen_at=cutoff - timedelta(hours=1))
    fresh = await _make_user(db, last_seen_at=cutoff + timedelta(hours=1))

    result = await list_stale_clients()
    ids = {r.id for r in result}
    assert never_seen.id in ids
    assert stale.id in ids
    assert fresh.id not in ids

    by_id = {r.id: r for r in result}
    assert by_id[never_seen.id].last_seen_at is None
    assert by_id[never_seen.id].email == never_seen.email
