"""Targeted proof.

The global `get_db` override (backend/tests/integration/conftest.py,
`_AppSessionFactory` + `_current_test_session`) makes every FastAPI route
resolve its DB session through the *current test's* transactional `db`
session, without any per-test `dependency_overrides[get_db]`. This file
proves that sharing one process-wide override across every test does NOT
weaken per-test rollback isolation: a write made through a real app route in
one test must not be visible to a later, independent test.

Order matters here: pytest runs tests within a file in declaration order by
default (no pytest-randomly / pytest-xdist configured in this repo — see
pyproject.toml), so `test_1_create_profile_via_app_route_then_roll_back`
genuinely completes (including its `db` fixture's rollback) before
`test_2_profile_from_previous_test_is_not_visible` runs.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Shared across the two ordered tests below — the unique profile name created (and
# rolled back) by test 1, checked for absence by test 2.
_profile_name_holder: dict[str, str] = {}


@pytest_asyncio.fixture
async def db():
    """Standard per-test rolled-back transaction (same pattern as every other
    integration test file — see backend/tests/integration/conftest.py)."""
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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User):
    """Build a FastAPI app with only auth overridden — deliberately NO
    `dependency_overrides[get_db]`. If the global override in conftest.py did
    not exist (or did not work), every DB read/write below would hit the
    app's *default* engine, not this test's transactional session — this is
    exactly the ad-hoc-override-forgotten bug this closes."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


@pytest.mark.asyncio
async def test_1_create_profile_via_app_route_then_roll_back(db):
    """POST /api/admin/security-profiles through a real app route, no get_db override set.

    Relies entirely on the global override to route this write into the
    test's own `db` session. The row is visible within this test (same
    session) but the `db` fixture rolls the transaction back on teardown.
    """
    admin = await _make_admin_user(db)
    app = _make_app(admin)
    name = f"isolation-proof-profile-{uuid.uuid4()}"
    _profile_name_holder["name"] = name

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/security-profiles", json={"name": name})
    assert resp.status_code == 201, resp.text

    # Visible within this same test (same session, same uncommitted transaction).
    row = (
        await db.execute(select(SecurityProfile).where(SecurityProfile.name == name))
    ).scalar_one_or_none()
    assert row is not None


@pytest.mark.asyncio
async def test_2_profile_from_previous_test_is_not_visible():
    """A completely independent connection must not see test 1's row.

    Does not use the `db` fixture at all (so `_current_test_session` is
    unset for this test) — queries collhive_test directly through a fresh
    engine, exactly like a real client would. If test 1's rollback had not
    actually happened (e.g. the shared global session somehow escaped its
    transaction boundary and committed), this row would still be here.
    """
    name = _profile_name_holder["name"]
    engine = create_async_engine(ASYNC_URL)
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as s:
            row = (
                await s.execute(select(SecurityProfile).where(SecurityProfile.name == name))
            ).scalar_one_or_none()
    finally:
        await engine.dispose()

    assert row is None, "test 1's app-routed write leaked past its rollback boundary"
