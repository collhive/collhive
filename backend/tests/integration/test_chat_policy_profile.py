"""Chat-policy resolution with security profiles (the per-role tier was removed).

Precedence: the global master switch gates everything; then the user's
SECURITY PROFILE's chat policy (when it overrides) > the workspace default
in ``system_config``. An overriding profile replaces the default entirely;
``enabled = false`` on it exempts its users. Real DB, rolled back.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.chat_policy import resolve_effective_policy
from backend.constants import CHAT_POLICY_DEFAULT_REFUSAL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.security_profiles import SecurityProfile
from backend.tests.fixtures.security_profiles import assign
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _setup(db: AsyncSession, *, master: bool = True) -> User:
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="0.0.0")
        db.add(config)
    config.chat_policy_enabled = master
    config.chat_policy_whitelist = None
    config.chat_policy_blacklist = "global blacklist"
    config.chat_policy_refusal_message = "global refusal"
    await db.flush()
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="U",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _profile(db: AsyncSession, user: User, **kw) -> SecurityProfile:
    profile = SecurityProfile(
        name=f"profile-{uuid.uuid4()}",
        chat_policy_override=kw.get("override", True),
        chat_policy_enabled=kw.get("enabled", True),
        chat_policy_whitelist=kw.get("whitelist"),
        chat_policy_blacklist=kw.get("blacklist", "profile blacklist"),
        chat_policy_refusal_message=kw.get("refusal_message", "profile refusal"),
    )
    db.add(profile)
    await db.flush()
    await assign(db, user.id, profile.id)
    return profile


@pytest.mark.asyncio
async def test_no_profile_uses_the_workspace_default(db):
    user = await _setup(db)
    policy = await resolve_effective_policy(user.id, db)
    assert policy is not None
    assert (policy.blacklist, policy.refusal_message) == ("global blacklist", "global refusal")


@pytest.mark.asyncio
async def test_profile_override_beats_the_workspace_default(db):
    user = await _setup(db)
    await _profile(db, user)
    policy = await resolve_effective_policy(user.id, db)
    assert (policy.blacklist, policy.refusal_message) == ("profile blacklist", "profile refusal")


@pytest.mark.asyncio
async def test_profile_without_override_inherits_the_workspace_default(db):
    user = await _setup(db)
    await _profile(db, user, override=False)
    policy = await resolve_effective_policy(user.id, db)
    assert (policy.blacklist, policy.refusal_message) == ("global blacklist", "global refusal")


@pytest.mark.asyncio
async def test_profile_override_disabled_exempts_its_users(db):
    user = await _setup(db)
    await _profile(db, user, enabled=False)
    assert await resolve_effective_policy(user.id, db) is None


@pytest.mark.asyncio
async def test_profile_refusal_falls_back_to_workspace_then_default(db):
    user = await _setup(db)
    await _profile(db, user, refusal_message=None)
    policy = await resolve_effective_policy(user.id, db)
    assert policy.refusal_message == "global refusal"
    config = await db.get(SystemConfig, 1)
    config.chat_policy_refusal_message = None
    await db.flush()
    policy = await resolve_effective_policy(user.id, db)
    assert policy.refusal_message == CHAT_POLICY_DEFAULT_REFUSAL


@pytest.mark.asyncio
async def test_master_switch_off_means_no_policy_even_with_a_profile_override(db):
    user = await _setup(db, master=False)
    await _profile(db, user)
    assert await resolve_effective_policy(user.id, db) is None


@pytest.mark.asyncio
async def test_profile_override_with_blank_lists_is_unrestricted(db):
    user = await _setup(db)
    await _profile(db, user, blacklist=None, whitelist="   ")
    assert await resolve_effective_policy(user.id, db) is None


@pytest.mark.asyncio
async def test_an_admin_is_subject_to_the_same_policy(db):
    """The role opens surfaces, never exempts: an admin with no profile
    gets the workspace default like anyone else."""
    user = await _setup(db)
    user.role = "admin"
    await db.flush()
    policy = await resolve_effective_policy(user.id, db)
    assert policy is not None
    assert policy.blacklist == "global blacklist"
