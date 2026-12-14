"""Integration tests for the dev-bypass seed admin (the seed
ROLE and every role-side refusal went with the roles table).

The seed is one ``users`` row identified by ``sso_subject = 'dev:bypass'``
(never by email, which ``DEV_AUTH_EMAIL`` can change), with
``role = 'admin'``. Covers:
  1. ``is_dev_seed_user``: the identity predicate.
  2. ``get_or_create_dev_admin``: first-call seed shape (role 'admin', no
     roles table involved), idempotence, and lazy reactivation of a
     previously-deactivated row.
  3. ``count_admins_able_to_sign_in``/``admin_would_be_able_to_sign_in``
     both exclude the dev-seed user unconditionally
     — even when its auth_source/
     ``oidc_configured`` combination would otherwise count it — and AGREE
     with each other on the same user.
  4. ``seed_dev_admin_deactivation`` (``backend/db/seed.py``'s boot step):
     deactivates the seed user when the bypass is off, is idempotent, is a
     no-op when the bypass is on, and a no-op when no seed user exists yet.
  5. ``seed_all()`` itself actually calls ``seed_dev_admin_deactivation()``.
  7. The dev admin's persona connections: connected to every
     persona when first seeded, and to any persona created since at every
     boot with the bypass on; a no-op with the bypass off.

``list_users``/``change_role``/``reactivate_user``/``delete_user`` filtering
and refusals for the seed user are covered in ``test_admin_users_service.py``.
"""

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.dev import get_or_create_dev_admin
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TenantAuthSources,
)
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.db.seed import (
    seed_all,
    seed_dev_admin_deactivation,
    seed_dev_admin_persona_connections,
)
from backend.main import create_app
from backend.services import _auth_shared
from backend.services._dev_seed import DEV_SSO_SUBJECT, is_dev_seed_user
from backend.tests.fixtures.persona_access import persona_model_id, set_persona_models
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Fixtures — mirrors test_admin_users_service.py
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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _delete_committed_dev_seed_rows(session_factory) -> None:
    """Best-effort cleanup of any COMMITTED dev-seed row this file's own
    ``session_factory``-based tests created — those tests, unlike the
    rolled-back ``db`` fixture ones, genuinely persist to the shared test
    database, so each such test must leave it as it found it."""
    async with session_factory() as s:
        result = await s.execute(select(User).where(User.sso_subject == DEV_SSO_SUBJECT))
        user = result.scalar_one_or_none()
        if user is None:
            return
        await s.delete(user)
        await s.commit()


@pytest_asyncio.fixture(autouse=True)
async def _clean_committed_dev_seed_state(session_factory):
    """Runs before AND after every test in this file — a stray committed
    dev-seed row (left behind by a failed prior run of one of the
    ``seed_dev_admin_deactivation``/``seed_all`` tests below, which use a
    genuinely committed session) must not leak into, or survive, any
    other test."""
    await _delete_committed_dev_seed_rows(session_factory)
    yield
    await _delete_committed_dev_seed_rows(session_factory)


# ---------------------------------------------------------------------------
# 1. is_dev_seed_user
# ---------------------------------------------------------------------------


def test_is_dev_seed_user_true_for_the_bypass_sso_subject():
    user = User(email="x@test.local", display_name="x", sso_subject=DEV_SSO_SUBJECT, role="admin")
    assert is_dev_seed_user(user) is True


def test_is_dev_seed_user_false_for_any_other_sso_subject():
    user = User(email="x@test.local", display_name="x", sso_subject="sub-real-user", role="admin")
    assert is_dev_seed_user(user) is False


def test_is_dev_seed_user_false_for_a_local_user_with_no_sso_subject():
    user = User(email="x@test.local", display_name="x", sso_subject=None, role="user")
    assert is_dev_seed_user(user) is False


async def _make_admin_user(db: AsyncSession) -> User:
    """A plain SSO admin actor for calls that need a caller — mirrors the
    identical helper in test_admin_users_service.py."""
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
    return make_actor(user, is_admin=None)


async def _make_committed_admin_user(s: AsyncSession) -> User:
    """Committed-session counterpart of ``_make_admin_user`` — for tests
    that need a caller a SEPARATE connection (e.g. the fire-and-forget
    ``write_admin_action`` writer) can also see."""
    uid = uuid.uuid4()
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


# ---------------------------------------------------------------------------
# 2. get_or_create_dev_admin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_seeds_an_admin_user_on_first_call(db):
    """The seed is one user with role 'admin' — no seed role."""
    user = await get_or_create_dev_admin(db)

    assert user.sso_subject == DEV_SSO_SUBJECT
    assert user.active is True
    assert user.role == "admin"
    assert is_dev_seed_user(user) is True


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_is_idempotent(db):
    first = await get_or_create_dev_admin(db)
    second = await get_or_create_dev_admin(db)
    assert first.id == second.id


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_reactivates_a_previously_deactivated_row(db):
    """The bypass being ON must keep dev tooling
    working exactly as before, even after a prior bypass-off boot
    deactivated the row (``seed_dev_admin_deactivation`` below)."""
    user = await get_or_create_dev_admin(db)
    user.active = False
    await db.commit()

    reactivated = await get_or_create_dev_admin(db)

    assert reactivated.id == user.id
    assert reactivated.active is True


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_seeds_the_debug_grant(db):
    """The dev admin is created with ``debug_enabled = true`` —
    the per-user grant is the only debug gate, so local dev keeps DEBUG out
    of the box through the flag, not through the bypass."""
    user = await get_or_create_dev_admin(db)

    persisted = (
        await db.execute(
            select(User.debug_enabled)
            .where(User.id == user.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert persisted is True


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_restores_the_debug_grant_on_an_existing_row(db):
    """An existing seed row without the flag (a pre-0120 seed,
    or an admin revoked it) gets it back on its next bypass sign-in, and a
    second call leaves it set (idempotent)."""
    user = await get_or_create_dev_admin(db)
    user.debug_enabled = False
    await db.commit()

    again = await get_or_create_dev_admin(db)
    assert again.id == user.id
    assert again.debug_enabled is True
    assert (await get_or_create_dev_admin(db)).debug_enabled is True


@pytest.mark.asyncio
async def test_seed_dev_admin_deactivation_still_deactivates_a_seed_holding_the_grant(
    session_factory, monkeypatch
):
    """With the bypass off the seed is
    deactivated at boot whatever its debug grant — the grant opens nothing
    for an account that cannot sign in."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
    assert dev_user.debug_enabled is True

    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_dev_admin_deactivation()

    async with session_factory() as s:
        persisted = await s.get(User, dev_user.id)
        assert persisted.active is False


# ---------------------------------------------------------------------------
# 3. count_admins_able_to_sign_in / admin_would_be_able_to_sign_in both
#    exclude the dev seed user unconditionally, and AGREE with each other.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_count_admins_able_to_sign_in_never_counts_the_dev_seed_user(db):
    """The dev seed user's auth_source defaults to 'oidc' and it is active
    with role 'admin' — exactly the shape that WOULD satisfy the oidc
    branch of ``_admin_sign_in_condition`` once ``oidc_configured=True``,
    if it weren't excluded unconditionally (point 2)."""
    baseline = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )

    dev_user = await get_or_create_dev_admin(db)
    assert dev_user.active is True
    assert dev_user.role == "admin"

    after = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )

    assert after == baseline, (
        "adding the dev-bypass seed admin user must not change the count — "
        "it must never be counted as an admin able to sign in"
    )


@pytest.mark.asyncio
async def test_count_admins_able_to_sign_in_excludes_dev_seed_user_under_both(db):
    baseline = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.BOTH, oidc_configured=True
    )
    await get_or_create_dev_admin(db)
    after = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.BOTH, oidc_configured=True
    )
    assert after == baseline


@pytest.mark.asyncio
async def test_admin_would_be_able_to_sign_in_never_counts_the_dev_seed_user(db):
    """The single-row twin must agree with the
    aggregate: neither ever counts the dev seed user, regardless of
    auth_sources/oidc_configured."""
    dev_user = await get_or_create_dev_admin(db)

    result = await _auth_shared.admin_would_be_able_to_sign_in(
        db,
        dev_user.id,
        auth_sources=TenantAuthSources.OIDC,
        oidc_configured=True,
        role="admin",
        active=True,
    )

    assert result is False, "the dev seed user must never be able to sign in, by this check either"


@pytest.mark.asyncio
async def test_count_and_single_row_check_agree_on_the_dev_seed_user(db):
    """Proves the two predicates can no longer
    drift apart on the SAME user: the aggregate excludes it (delta stays
    zero) and the single-row check independently says False for it,
    under the identical auth_sources/oidc_configured combination."""
    dev_user = await get_or_create_dev_admin(db)

    baseline = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )
    single_row = await _auth_shared.admin_would_be_able_to_sign_in(
        db,
        dev_user.id,
        auth_sources=TenantAuthSources.OIDC,
        oidc_configured=True,
        role="admin",
        active=True,
    )

    # If the aggregate ever excluded it while the single-row check still
    # said True, `_would_remove_last_active_admin` would refuse an action
    # on this user that the aggregate itself says is already safe — the
    # exact drift. Agreement means: aggregate excludes it
    # (proven elsewhere by the before/after delta) AND single-row is False.
    assert single_row is False
    assert isinstance(baseline, int)


@pytest.mark.asyncio
async def test_set_and_count_agree_on_the_dev_seed_user_oidc_configured_true(db):
    """``admin_ids_able_to_sign_in``
    arrived from master without the dev-seed exclusion its two siblings
    already had: the seed user padded the SET (0 -> 1) without moving the
    COUNT (0 -> 0), so ``list_users``'s ``is_last_admin`` flag disagreed
    with the real mutation-time guard whenever OIDC was configured and
    the bypass was on. Proves the two now move in lockstep (both stay
    UNCHANGED after seeding the dev admin) under ``auth_sources=OIDC``,
    ``oidc_configured=True`` — the exact combination needed
    to reproduce the drift (the dev user's ``auth_source`` defaults to ``oidc``,
    so this is the branch that would otherwise admit it)."""
    count_before = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )
    set_before = await _auth_shared.admin_ids_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )

    dev_user = await get_or_create_dev_admin(db)
    assert dev_user.active is True
    assert dev_user.role == "admin"

    count_after = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )
    set_after = await _auth_shared.admin_ids_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=True
    )

    assert dev_user.id not in set_after, "the seed user must never appear in the eligible set"
    assert len(set_after) - len(set_before) == count_after - count_before == 0, (
        "the set and the count must move in lockstep — a phantom set member "
        "with no matching count change is exactly the drift that broke "
        "list_users's is_last_admin flag"
    )


@pytest.mark.asyncio
async def test_set_and_count_agree_on_the_dev_seed_user_oidc_configured_false(db):
    """Same agreement, ``oidc_configured=False`` — the exclusion must
    hold unconditionally, not just in the ``oidc_configured=True`` combination
    tested above."""
    count_before = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=False
    )
    set_before = await _auth_shared.admin_ids_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=False
    )

    dev_user = await get_or_create_dev_admin(db)

    count_after = await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=False
    )
    set_after = await _auth_shared.admin_ids_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=False
    )

    assert dev_user.id not in set_after
    assert len(set_after) - len(set_before) == count_after - count_before == 0


# ---------------------------------------------------------------------------
# 4. seed_dev_admin_deactivation (boot step) — needs a genuinely committed
#    session, since it opens backend.db.seed.AsyncSessionLocal itself.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_dev_admin_deactivation_deactivates_when_bypass_off(
    session_factory, monkeypatch
):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
        original_credential_version = dev_user.credential_version
        assert dev_user.active is True

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_dev_admin_deactivation()

    async with session_factory() as s:
        refreshed = await s.get(User, dev_user.id)
        assert refreshed.active is False
        # bumped, mirroring admin_users.deactivate_user's own revocation —
        # any outstanding dev-admin session is revoked too.
        assert refreshed.credential_version == original_credential_version + 1


@pytest.mark.asyncio
async def test_seed_dev_admin_deactivation_is_idempotent(session_factory, monkeypatch):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
        original_credential_version = dev_user.credential_version

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_dev_admin_deactivation()
        await seed_dev_admin_deactivation()
        await seed_dev_admin_deactivation()

    async with session_factory() as s:
        refreshed = await s.get(User, dev_user.id)
        assert refreshed.active is False
        # exactly ONE bump across three calls — a real idempotent no-op,
        # not merely "doesn't raise".
        assert refreshed.credential_version == original_credential_version + 1


@pytest.mark.asyncio
async def test_seed_dev_admin_deactivation_is_a_noop_when_bypass_is_on(
    session_factory, monkeypatch
):
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
        original_credential_version = dev_user.credential_version

    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_dev_admin_deactivation()

    async with session_factory() as s:
        refreshed = await s.get(User, dev_user.id)
        assert refreshed.active is True
        assert refreshed.credential_version == original_credential_version


@pytest.mark.asyncio
async def test_seed_dev_admin_deactivation_is_a_noop_when_no_dev_user_exists_yet(
    session_factory, monkeypatch
):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    async with session_factory() as s:
        result = await s.execute(select(User).where(User.sso_subject == DEV_SSO_SUBJECT))
        assert result.scalar_one_or_none() is None  # the autouse cleanup fixture guarantees this

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_dev_admin_deactivation()  # must not raise

    async with session_factory() as s:
        result = await s.execute(select(User).where(User.sso_subject == DEV_SSO_SUBJECT))
        assert result.scalar_one_or_none() is None  # still nothing — it creates nothing either


# ---------------------------------------------------------------------------
# 5. seed_all() itself must call seed_dev_admin_deactivation() — every other test in the tree
# monkeypatches seed_all
#    away entirely, so nothing pinned this ONE line actually firing at boot.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_all_calls_seed_dev_admin_deactivation(session_factory, monkeypatch):
    """Runs the REAL seed_all() (every sub-seed function patched to the
    committed test session factory) against a DB holding an ACTIVE seed
    user, with the bypass off, and asserts it comes out deactivated.
    Unwiring `seed_all`'s call to `seed_dev_admin_deactivation` leaves
    this red (the row stays active) while every other test in the file
    stays green, since they all call the sub-function directly."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
        assert dev_user.active is True

    with (
        patch("backend.db.seed.AsyncSessionLocal", session_factory),
        patch("backend.db.seed.seed_tenant_config", return_value=None),
        patch("backend.db.seed.seed_system_config", return_value=None),
        patch("backend.db.seed.seed_automation_blocks", return_value=None),
        patch("backend.db.seed.seed_bootstrap_admin", return_value=None),
    ):
        await seed_all()

    async with session_factory() as s:
        refreshed = await s.get(User, dev_user.id)
        assert refreshed.active is False, (
            "seed_all() must call seed_dev_admin_deactivation() — the row is "
            "still active, meaning that wiring is broken or missing"
        )


# ---------------------------------------------------------------------------
# 7. Persona connections for the dev admin
#    (access is persona connections only, so a dev admin with none could
#    not chat at all): seeded at creation, and at every boot with the
#    bypass on.
# ---------------------------------------------------------------------------


async def _make_group_persona(s: AsyncSession, name: str) -> Persona:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    s.add(provider)
    await s.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    s.add(model)
    await s.flush()
    persona = Persona(name=f"{name} {uuid.uuid4().hex[:8]}")
    s.add(persona)
    await s.flush()
    await set_persona_models(s, persona.id, model.id)
    return persona


async def _delete_committed_persona(session_factory, persona_id: uuid.UUID) -> None:
    """Delete a committed persona (CASCADEs its connections), then its model
    and provider."""
    async with session_factory() as s:
        persona = await s.get(Persona, persona_id)
        if persona is None:
            return
        model = await s.get(LlmModel, await persona_model_id(s, persona.id))
        await s.delete(persona)
        await s.flush()
        if model is not None:
            provider = await s.get(LlmProvider, model.provider_id)
            await s.delete(model)
            await s.flush()
            if provider is not None:
                await s.delete(provider)
        await s.commit()


async def _connected_persona_ids(s: AsyncSession, user_id: uuid.UUID) -> set[uuid.UUID]:
    rows = await s.execute(select(UserPersona.persona_id).where(UserPersona.user_id == user_id))
    return set(rows.scalars().all())


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_connects_the_new_seed_user_to_every_persona(db):
    first = await _make_group_persona(db, "Finance")
    second = await _make_group_persona(db, "Legal")

    user = await get_or_create_dev_admin(db)

    assert {first.id, second.id} <= await _connected_persona_ids(db, user.id)


@pytest.mark.asyncio
async def test_seed_dev_admin_persona_connections_picks_up_new_personas_when_bypass_on(
    session_factory, monkeypatch
):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
    async with session_factory() as s:
        persona = await _make_group_persona(s, "Created later")
        await s.commit()
    try:
        async with session_factory() as s:
            assert persona.id not in await _connected_persona_ids(s, dev_user.id)

        with (
            patch("backend.db.seed.AsyncSessionLocal", session_factory),
            patch("backend.db.seed.seed_tenant_config", return_value=None),
            patch("backend.db.seed.seed_system_config", return_value=None),
            patch("backend.db.seed.seed_automation_blocks", return_value=None),
            patch("backend.db.seed.seed_bootstrap_admin", return_value=None),
        ):
            await seed_all()  # the real wiring, not just the sub-function
            await seed_dev_admin_persona_connections()  # idempotent on a second call

        async with session_factory() as s:
            assert persona.id in await _connected_persona_ids(s, dev_user.id)
    finally:
        await _delete_committed_persona(session_factory, persona.id)


@pytest.mark.asyncio
async def test_seed_dev_admin_persona_connections_is_a_noop_when_bypass_off(
    session_factory, monkeypatch
):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    async with session_factory() as s:
        dev_user = await get_or_create_dev_admin(s)
    async with session_factory() as s:
        persona = await _make_group_persona(s, "Bypass off")
        await s.commit()
    try:
        monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
        with patch("backend.db.seed.AsyncSessionLocal", session_factory):
            await seed_dev_admin_persona_connections()
        async with session_factory() as s:
            assert persona.id not in await _connected_persona_ids(s, dev_user.id)
    finally:
        await _delete_committed_persona(session_factory, persona.id)


@pytest.mark.asyncio
async def test_api_me_marks_the_dev_seed_admin(db, monkeypatch):
    """``/api/me`` reports ``role='admin'`` and ``is_dev_seed=True`` for the
    dev-bypass admin — the chat UI's dev debug toggle keys on the flag now
    that there is no 'dev-admin' role name to compare; since
    the toggle keys on ``can_debug``, which the seed holds."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me", headers={"Authorization": "Bearer dev"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "admin"
    assert resp.json()["is_dev_seed"] is True
    # The switch keys on can_debug — the seed holds the grant.
    assert resp.json()["can_debug"] is True
