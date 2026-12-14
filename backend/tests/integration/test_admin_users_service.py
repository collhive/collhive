"""Integration tests for the admin Users SERVICE layer.

A
per-test rolled-back ``db`` fixture for plain CRUD/guard-logic tests, and a
committed ``session_factory`` fixture for tests that assert on
``audit_admin_actions`` rows (``write_admin_action`` is fire-and-forget and
opens its own DB session, so the actor/user it references via FK must
already be committed and visible to that other session).

Covers, for:
  1. list_users() + its four filters (search, auth_source, role, active).
  2. create_user() persists a local user + mints a one-time setup link +
     writes a USER_CREATED audit row; duplicate email -> ConflictError;
     unknown role -> NotFoundError.
  3. reset_credential() mints a fresh link, clears the password, bumps
     credential_version (and actually revokes an outstanding session via
     backend.auth.session.load_and_renew_session — the same mechanism the
     own test_session_rejected_after_password_change pins) + writes a
     USER_CREDENTIAL_RESET audit row; refuses on an oidc account.
  4. deactivate_user()/reactivate_user() flip `active` (deactivate also
     bumps credential_version and revokes sessions) + write their audit
     rows; deactivate refuses on the bootstrap admin or the caller's own
     account.
  5. change_role() sets users.role ('admin'/'user') + writes a
     USER_ROLE_CHANGED audit row; unknown user -> NotFoundError; refuses
     demoting the bootstrap admin, the dev-bypass admin, the caller
     themselves, or the last admin able to sign in.
  6. delete_user() removes the row (cascading an owned personal skill and
     a private automation blueprint via the EXISTING ownership cascades,
     no new cascade code) + writes a USER_DELETED audit row; refuses on
     the bootstrap admin, the caller's own account, or a user with
     recorded activity elsewhere (audit history) — deactivate instead.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.dev import get_or_create_dev_admin
from backend.auth.session import build_bearer_token, load_and_renew_session
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AuthSource,
    SessionTransport,
    TenantAuthSources,
)
from backend.db.models.automations import Automation
from backend.db.models.configuration import Skill
from backend.db.models.governance import AdminAction, AuditEvent
from backend.db.models.identity import User
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.models.tenant import TenantConfig
from backend.schemas.users import UserChangeRoleRequest, UserCreateRequest
from backend.services import _auth_shared
from backend.services.admin_users import (
    change_role,
    create_user,
    deactivate_user,
    delete_user,
    get_user,
    list_users,
    reactivate_user,
    reset_credential,
)
from backend.services.errors import ConflictError, NotFoundError
from backend.tests.fixtures.persona_access import set_persona_models
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Fixtures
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


async def _make_local_admin_user(db: AsyncSession, *, is_bootstrap_admin: bool = False) -> User:
    """A ``local``-auth-source, admin-role, PASSWORD-SET user
    — unlike ``_make_admin_user``
    above (SSO, ``sso_subject``-bearing), this one actually satisfies
    ``_auth_shared.count_admins_able_to_sign_in`` under the default
    (no-tenant-config-row -> ``auth_sources='local'``) fallback every test
    in this file that doesn't call ``_set_auth_sources``/``_ensure_tenant_config``
    relies on. Used wherever a test needs a SECOND, genuinely
    sign-in-capable admin distinct from the target — the acting ``admin``
    fixture used everywhere else in this file is deliberately an SSO stub
    and, since the zero-active-admin guard became auth_sources-aware,
    no longer incidentally satisfies it the way it did before."""
    role = await _make_role(db, is_admin=True)
    return await _make_local_user(db, role=role, is_bootstrap_admin=is_bootstrap_admin)


async def _make_committed_local_admin_user(
    session_factory: async_sessionmaker, *, is_bootstrap_admin: bool = False
) -> User:
    """Committed-session counterpart of ``_make_local_admin_user`` — for
    the ``session_factory``-based tests below, mirroring
    ``_make_committed_local_user``'s own committed-vs-rolled-back split."""
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-local-admin-{uuid.uuid4()}@test.local",
            display_name="Committed Local Admin",
            role="admin",
            auth_source=AuthSource.LOCAL,
            active=True,
            is_bootstrap_admin=is_bootstrap_admin,
            password_hash="argon2-fake-hash",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_role(db: AsyncSession, *, is_admin: bool = False) -> str:
    """The ``users.role`` value — roles are a fixed enum."""
    return "admin" if is_admin else "user"


async def _make_committed_role(
    session_factory: async_sessionmaker, *, is_admin: bool = False
) -> str:
    """The ``users.role`` value — roles are a fixed enum."""
    return "admin" if is_admin else "user"


async def _make_local_user(
    db: AsyncSession,
    *,
    role: str,
    active: bool = True,
    is_bootstrap_admin: bool = False,
    password_hash: str | None = "argon2-fake-hash",
) -> User:
    user = User(
        email=f"local-{uuid.uuid4()}@test.local",
        display_name="Local User",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=active,
        is_bootstrap_admin=is_bootstrap_admin,
        password_hash=password_hash,
    )
    db.add(user)
    await db.flush()
    return user


async def _make_committed_local_user(
    session_factory: async_sessionmaker,
    *,
    role: str,
    is_bootstrap_admin: bool = False,
) -> User:
    async with session_factory() as s:
        user = User(
            email=f"local-{uuid.uuid4()}@test.local",
            display_name="Local User",
            role=role,
            auth_source=AuthSource.LOCAL,
            active=True,
            is_bootstrap_admin=is_bootstrap_admin,
            password_hash="argon2-fake-hash",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_sso_user(db: AsyncSession, *, role: str) -> User:
    user = User(
        email=f"sso-{uuid.uuid4()}@test.local",
        display_name="SSO User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role=role,
        auth_source=AuthSource.OIDC,
    )
    db.add(user)
    await db.flush()
    return user


async def _ensure_tenant_config(session_factory: async_sessionmaker) -> None:
    async with session_factory() as s:
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            s.add(
                TenantConfig(
                    tenant_name="Test",
                    app_display_name="Test",
                    public_url="https://collhive.example.com",
                )
            )
            await s.commit()


async def _set_auth_sources(db: AsyncSession, value: str) -> None:
    """Set ``tenant_config.auth_sources`` WITHIN the caller's own (rolled-
    back) transaction — used by the oidc-refusal tests below,
    which use the per-test ``db`` fixture, not ``session_factory``.
    """
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        db.add(
            TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url="https://collhive.example.com",
                auth_sources=value,
            )
        )
    else:
        cfg.auth_sources = value
    await db.flush()


async def _set_tenant_config(
    db: AsyncSession,
    *,
    auth_sources: str,
    oidc_issuer: str | None = None,
    oidc_client_id: str | None = None,
) -> TenantConfig:
    """Like ``_set_auth_sources`` but also sets the OIDC fields
    — used by the tests below that
    need an SSO admin to be GENUINELY eligible (``oidc_login_configured``
    true), not just present, as the positive control against the
    auth_sources-aware zero-active-admin guard's negative cases."""
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(
            tenant_name="Test", app_display_name="Test", public_url="https://collhive.example.com"
        )
        db.add(cfg)
    cfg.auth_sources = auth_sources
    cfg.oidc_issuer = oidc_issuer
    cfg.oidc_client_id = oidc_client_id
    await db.flush()
    return cfg


async def _neutralize_other_admins(db: AsyncSession) -> None:
    """Deactivate every currently active ``role = 'admin'`` user, WITHIN the
    caller's own (rolled-back) transaction only — isolates the
    zero-active-admin lockout tests below from committed admins left
    behind by other tests/suites over the test database's lifetime. The
    invariant genuinely IS global, so there's no way to test the boundary
    condition without either scoping out or neutralizing whatever the
    shared test database already has.
    """
    await db.execute(sa_update(User).where(User.role == "admin").values(active=False))


# ---------------------------------------------------------------------------
# list_users()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_returns_the_role(db):
    role = await _make_role(db)
    user = await _make_local_user(db, role=role)

    result = await list_users()
    row = next(r for r in result.items if r.id == user.id)
    assert row.role == role
    assert row.auth_source == AuthSource.LOCAL
    assert row.active is True


@pytest.mark.asyncio
async def test_get_user_returns_the_row(db):
    role = await _make_role(db)
    user = await _make_local_user(db, role=role)

    result = await get_user(user.id)
    assert result.id == user.id
    assert result.role == role


@pytest.mark.asyncio
async def test_get_user_unknown_id_raises_not_found(db):
    with pytest.raises(NotFoundError):
        await get_user(uuid.uuid4())


@pytest.mark.asyncio
async def test_list_users_filters_by_search(db):
    role = await _make_role(db)
    user = await _make_local_user(db, role=role)

    by_email = await list_users(search=user.email)
    assert {r.id for r in by_email.items} == {user.id}
    assert by_email.total == 1

    by_name = await list_users(search="Local User")
    assert user.id in {r.id for r in by_name.items}

    none_match = await list_users(search=f"nobody-{uuid.uuid4()}")
    assert none_match.items == []
    assert none_match.total == 0


@pytest.mark.asyncio
async def test_list_users_filters_by_auth_source(db):
    role = await _make_role(db)
    local_user = await _make_local_user(db, role=role)
    sso_user = await _make_sso_user(db, role=role)

    local_only = await list_users(auth_source=AuthSource.LOCAL)
    ids = {r.id for r in local_only.items}
    assert local_user.id in ids
    assert sso_user.id not in ids


@pytest.mark.asyncio
async def test_list_users_filters_by_role(db):
    """``role`` filters on the fixed enum."""
    admin = await _make_local_user(db, role="admin")
    user = await _make_local_user(db, role="user")

    admins = await list_users(role="admin", limit=500)
    assert admin.id in {r.id for r in admins.items}
    assert user.id not in {r.id for r in admins.items}
    assert {r.role for r in admins.items} == {"admin"}

    users = await list_users(role="user", limit=500)
    assert user.id in {r.id for r in users.items}
    assert admin.id not in {r.id for r in users.items}
    assert {r.role for r in users.items} == {"user"}


@pytest.mark.asyncio
async def test_list_users_filters_by_active(db):
    role = await _make_role(db)
    active_user = await _make_local_user(db, role=role, active=True)
    inactive_user = await _make_local_user(db, role=role, active=False)

    active_only = await list_users(active=True)
    active_ids = {r.id for r in active_only.items}
    assert active_user.id in active_ids
    assert inactive_user.id not in active_ids

    inactive_only = await list_users(active=False)
    inactive_ids = {r.id for r in inactive_only.items}
    assert inactive_user.id in inactive_ids
    assert active_user.id not in inactive_ids


# ---------------------------------------------------------------------------
# list_users() — dev-auth-bypass seed hidden while DEV_AUTH_BYPASS is off.
# Filtered by the seed user's own email, so these assertions
# are exact regardless of whatever else the shared test DB happens to hold.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_hides_dev_seed_user_when_bypass_off(db, monkeypatch):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    dev_user = await get_or_create_dev_admin(db)

    result = await list_users(search=dev_user.email)

    assert result.items == []
    assert result.total == 0


@pytest.mark.asyncio
async def test_list_users_shows_dev_seed_user_when_bypass_on(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    dev_user = await get_or_create_dev_admin(db)

    result = await list_users(search=dev_user.email)

    assert {r.id for r in result.items} == {dev_user.id}
    assert result.total == 1


# ---------------------------------------------------------------------------
# list_users() pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_respects_limit_and_offset(db):
    role = await _make_role(db)
    users = [await _make_local_user(db, role=role) for _ in range(5)]
    all_ids = {u.id for u in users}

    page1 = await list_users(role=role, limit=2, offset=0)
    page2 = await list_users(role=role, limit=2, offset=2)
    page3 = await list_users(role=role, limit=2, offset=4)

    assert page1.total == page2.total == page3.total == 5
    assert len(page1.items) == 2
    assert len(page2.items) == 2
    assert len(page3.items) == 1
    seen_ids = (
        {r.id for r in page1.items} | {r.id for r in page2.items} | {r.id for r in page3.items}
    )
    assert seen_ids == all_ids


@pytest.mark.asyncio
async def test_list_users_clamps_limit_to_the_max(db):
    """Seeds MORE than LIST_USERS_MAX_LIMIT rows — a single-row fixture
    would pass at any limit (including no clamp at all), which is exactly
    the vacuous shape. With MAX+5 rows
    actually present, only a real clamp caps `items` at MAX while `total`
    still reports the full count."""
    from backend.constants import LIST_USERS_MAX_LIMIT

    role = await _make_role(db)
    db.add_all(
        [
            User(
                email=f"bulk-{i}-{uuid.uuid4()}@test.local",
                display_name=f"Bulk {i}",
                role=role,
                auth_source=AuthSource.LOCAL,
                active=True,
            )
            for i in range(LIST_USERS_MAX_LIMIT + 5)
        ]
    )
    await db.flush()

    result = await list_users(role=role, limit=LIST_USERS_MAX_LIMIT + 10_000)

    assert result.total == LIST_USERS_MAX_LIMIT + 5
    assert len(result.items) == LIST_USERS_MAX_LIMIT


@pytest.mark.asyncio
async def test_list_users_clamps_limit_to_at_least_one(db):
    role = await _make_role(db)
    await _make_local_user(db, role=role)

    result = await list_users(role=role, limit=0)
    assert len(result.items) == 1


# ---------------------------------------------------------------------------
# list_users() — is_last_admin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_is_last_admin_true_for_the_only_admin_able_to_sign_in(db):
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    only_admin = await _make_local_user(db, role=admin_role)  # password set by default -> counts
    other = await _make_local_user(db, role=non_admin_role)

    result = await list_users()

    row = next(r for r in result.items if r.id == only_admin.id)
    assert row.is_last_admin is True
    other_row = next(r for r in result.items if r.id == other.id)
    assert other_row.is_last_admin is False


@pytest.mark.asyncio
async def test_list_users_is_last_admin_false_when_two_admins_able_to_sign_in(db):
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    admin_a = await _make_local_user(db, role=admin_role)
    admin_b = await _make_local_user(db, role=admin_role)

    result = await list_users()

    row_a = next(r for r in result.items if r.id == admin_a.id)
    row_b = next(r for r in result.items if r.id == admin_b.id)
    assert row_a.is_last_admin is False
    assert row_b.is_last_admin is False


@pytest.mark.asyncio
async def test_list_users_is_last_admin_false_when_zero_admins_able_to_sign_in(db):
    """Mirrors `_would_remove_last_active_admin`'s own "already at zero
    is not this guard's problem" posture (see that function's docstring)
    -- the list-side flag agrees: nobody is flagged as "the last admin"
    when there currently isn't one at all."""
    await _neutralize_other_admins(db)
    non_admin_role = await _make_role(db, is_admin=False)
    lone_user = await _make_local_user(db, role=non_admin_role)

    result = await list_users()

    row = next(r for r in result.items if r.id == lone_user.id)
    assert row.is_last_admin is False
    assert all(not r.is_last_admin for r in result.items)


@pytest.mark.asyncio
async def test_list_users_is_last_admin_agrees_with_deactivate_guard(db):
    """The UI-facing `is_last_admin` flag must never drift from the real,
    authoritative guard (`_would_remove_last_active_admin`, run at
    mutation time) -- proven here by actually calling `deactivate_user`
    against ground truth, not by re-deriving the same predicate a second
    time in the test itself. Drifting the list-side predicate
    (`_auth_shared.admin_ids_able_to_sign_in`) away from the shared
    `_admin_sign_in_condition` the guard also uses turns this test red."""
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    only_admin = await _make_local_user(db, role=admin_role)
    caller = await _make_local_user(db, role=non_admin_role)

    listed = await list_users()
    row = next(r for r in listed.items if r.id == only_admin.id)
    assert row.is_last_admin is True

    with pytest.raises(ConflictError, match="active admin"):
        await deactivate_user(caller, only_admin.id)

    # A second admin able to sign in appears -> the flag flips, and the
    # mutation the guard refused above now succeeds.
    await _make_local_user(db, role=admin_role)
    listed_again = await list_users()
    row_again = next(r for r in listed_again.items if r.id == only_admin.id)
    assert row_again.is_last_admin is False

    result = await deactivate_user(caller, only_admin.id)
    assert result.active is False


@pytest.mark.asyncio
async def test_list_users_is_last_admin_excludes_a_local_admin_with_no_password_or_link(db):
    """Cross-checks `is_last_admin` against `deactivate_user`'s own "no
    password, no live link" edge case (see
    test_deactivate_user_refuses_when_only_other_admin_is_local_without_password_or_link
    above) -- a local admin-role user with neither counts as NEITHER "the
    last admin" NOR as someone who keeps anyone else safe. Drifting
    `admin_ids_able_to_sign_in` away from the shared `_admin_sign_in_condition`
    (e.g. hand-rolling "auth_source == local" without the password/live-link
    check) turns this red."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    unusable_admin = await _make_local_user(db, role=admin_role, password_hash=None)
    target = await _make_local_user(db, role=admin_role)  # has a password (default)
    caller_role = await _make_role(db, is_admin=False)
    caller = await _make_local_user(db, role=caller_role)

    result = await list_users()
    unusable_row = next(r for r in result.items if r.id == unusable_admin.id)
    target_row = next(r for r in result.items if r.id == target.id)
    assert unusable_row.is_last_admin is False  # can't sign in at all -> never "the" last admin
    assert target_row.is_last_admin is True  # the ONLY one who actually can

    # Ground truth: deactivating `target` is refused (would leave zero);
    # deactivating the never-could-sign-in `unusable_admin` is allowed.
    with pytest.raises(ConflictError, match="active admin"):
        await deactivate_user(caller, target.id)
    result2 = await deactivate_user(caller, unusable_admin.id)
    assert result2.active is False


@pytest.mark.asyncio
async def test_list_users_is_last_admin_and_change_role_guard_agree(db):
    """Same cross-check as the deactivate agreement test above, but for
    `change_role`: the flagged last admin cannot be demoted to 'user'; a
    change that keeps them 'admin' is still allowed (a no-op)."""
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    only_admin = await _make_local_user(db, role=admin_role)
    caller = await _make_local_user(db, role=non_admin_role)

    listed = await list_users()
    row = next(r for r in listed.items if r.id == only_admin.id)
    assert row.is_last_admin is True

    with pytest.raises(ConflictError, match="active admin"):
        await change_role(caller, only_admin.id, UserChangeRoleRequest(role=non_admin_role))

    result = await change_role(caller, only_admin.id, UserChangeRoleRequest(role="admin"))
    assert result.role == "admin"


# ---------------------------------------------------------------------------
# create_user()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_user_persists_row_mints_link_and_writes_audit_action(session_factory):
    await _ensure_tenant_config(session_factory)
    admin = await _make_committed_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    email = f"created-{uuid.uuid4()}@test.local"

    before = asyncio.all_tasks()
    result = await create_user(
        admin, UserCreateRequest(email=email, display_name="  New Guy  ", role=role)
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.user.email == email
    assert result.user.display_name == "New Guy"
    assert result.user.auth_source == AuthSource.LOCAL
    assert result.user.active is True
    assert "/setup/" in result.setup_link

    async with session_factory() as s:
        persisted = await s.get(User, result.user.id)
        assert persisted is not None
        assert persisted.email == email
        assert persisted.password_hash is None
        assert persisted.credential_version == 1

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.USER_CREATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a USER_CREATED audit row"
        assert audit_row.confirmed_payload["user_id"] == str(result.user.id)
        assert audit_row.confirmed_payload["email"] == email
        # The one-time setup link must never be written into an audit row.
        assert "setup_link" not in audit_row.confirmed_payload
        assert "/setup/" not in str(audit_row.confirmed_payload)
        assert audit_row.tables_written == ["users", "user_setup_tokens"]


@pytest.mark.asyncio
async def test_create_user_duplicate_email_raises_conflict(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    existing = await _make_local_user(db, role=role)

    with pytest.raises(ConflictError):
        await create_user(
            admin,
            UserCreateRequest(email=existing.email, display_name="Dup", role=role),
        )


@pytest.mark.asyncio
async def test_create_user_sets_the_requested_role_and_defaults_to_user(db):
    """``role`` is 'admin' or 'user'; omitted, it is 'user'."""
    admin = await _make_admin_user(db)

    made_admin = await create_user(
        admin,
        UserCreateRequest(email=f"a-{uuid.uuid4()}@test.local", display_name="A", role="admin"),
    )
    made_user = await create_user(
        admin, UserCreateRequest(email=f"u-{uuid.uuid4()}@test.local", display_name="U")
    )

    assert made_admin.user.role == "admin"
    assert made_user.user.role == "user"
    assert (await db.get(User, made_admin.user.id)).role == "admin"
    assert (await db.get(User, made_user.user.id)).role == "user"


def test_user_role_requests_reject_a_value_outside_the_enum():
    with pytest.raises(PydanticValidationError):
        UserCreateRequest(email="x@test.local", display_name="X", role="owner")
    with pytest.raises(PydanticValidationError):
        UserChangeRoleRequest(role="dev-admin")


# ---------------------------------------------------------------------------
# reset_credential()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_credential_persists_and_writes_audit_action(session_factory):
    await _ensure_tenant_config(session_factory)
    admin = await _make_committed_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)

    before = asyncio.all_tasks()
    result = await reset_credential(admin, target.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert "/setup/" in result.setup_link

    async with session_factory() as s:
        persisted = await s.get(User, target.id)
        assert persisted.password_hash is None
        assert persisted.credential_version == 2

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.USER_CREDENTIAL_RESET.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None
        assert audit_row.confirmed_payload["user_id"] == str(target.id)
        assert "/setup/" not in str(audit_row.confirmed_payload)


@pytest.mark.asyncio
async def test_reset_credential_unknown_user_raises_not_found(db):
    with pytest.raises(NotFoundError):
        await reset_credential(await _make_admin_user(db), uuid.uuid4())


@pytest.mark.asyncio
async def test_reset_credential_oidc_account_raises_conflict(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    sso_user = await _make_sso_user(db, role=role)

    with pytest.raises(ConflictError):
        await reset_credential(admin, sso_user.id)


@pytest.mark.asyncio
async def test_reset_credential_and_deactivate_revoke_existing_sessions(session_factory):
    """The mechanism-level proof: a bearer session minted before the admin
    action 401s on its NEXT use afterward — mirrors
    test_auth_local.py::test_session_rejected_after_password_change, but
    triggered by the admin Users surface instead of self-service.
    """
    await _ensure_tenant_config(session_factory)
    # A genuinely sign-in-capable local admin, not the SSO stub
    # ``_make_committed_admin_user`` makes:
    # The zero-active-admin guard is now
    # auth_sources-aware, so an SSO admin with no OIDC config no longer
    # incidentally satisfies it.
    admin = await _make_committed_local_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)

    session_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with session_factory() as s:
        await _auth_shared.create_web_session(
            s,
            id=session_id,
            user_id=target.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.BEARER,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + timedelta(days=30),
            credential_version=target.credential_version,
        )
        await s.commit()
    token = build_bearer_token(session_id)

    async with session_factory() as s:
        _, user = await load_and_renew_session(token, s)
        assert user.id == target.id

    await reset_credential(admin, target.id)

    async with session_factory() as s:
        with pytest.raises(HTTPException) as exc_info:
            await load_and_renew_session(token, s)
        assert exc_info.value.status_code == 401

    # Deactivation revokes sessions too — mint a fresh one and deactivate.
    session_id_2 = uuid.uuid4()
    async with session_factory() as s:
        fresh = await s.get(User, target.id)
        await _auth_shared.create_web_session(
            s,
            id=session_id_2,
            user_id=target.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.BEARER,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + timedelta(days=30),
            credential_version=fresh.credential_version,
        )
        await s.commit()
    token_2 = build_bearer_token(session_id_2)

    async with session_factory() as s:
        _, user = await load_and_renew_session(token_2, s)
        assert user.id == target.id

    await deactivate_user(admin, target.id)

    async with session_factory() as s:
        with pytest.raises(HTTPException) as exc_info:
            await load_and_renew_session(token_2, s)
        assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# deactivate_user() / reactivate_user()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivate_user_persists_and_writes_audit_action(session_factory):
    # See test_reset_credential_and_deactivate_revoke_existing_sessions'
    # own comment on why this must be a real local admin, not the SSO stub.
    admin = await _make_committed_local_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)

    before = asyncio.all_tasks()
    result = await deactivate_user(admin, target.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.active is False

    async with session_factory() as s:
        persisted = await s.get(User, target.id)
        assert persisted.active is False
        assert persisted.credential_version == 2

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.USER_DEACTIVATED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_deactivate_user_refuses_bootstrap_admin(db):
    """A SECOND real, sign-in-capable local admin exists
    — without one, bootstrap is
    the platform's only counting admin and the zero-active-admin lockout
    guard would ALSO refuse this call, masking whether the bootstrap-
    protection check (the one this test is named for) is actually what
    fired. ``match=`` pins it to the right guard."""
    admin = await _make_admin_user(db)
    role = await _make_role(db, is_admin=True)
    bootstrap = await _make_local_user(db, role=role, is_bootstrap_admin=True)
    await _make_local_user(db, role=role)  # a second counting admin

    with pytest.raises(ConflictError, match="bootstrap admin"):
        await deactivate_user(admin, bootstrap.id)


@pytest.mark.asyncio
async def test_deactivate_user_refuses_self(db):
    admin = await _make_admin_user(db)

    with pytest.raises(ConflictError, match="own account"):
        await deactivate_user(admin, admin.id)


@pytest.mark.asyncio
async def test_deactivate_user_unknown_user_raises_not_found(db):
    with pytest.raises(NotFoundError):
        await deactivate_user(await _make_admin_user(db), uuid.uuid4())


@pytest.mark.asyncio
async def test_reactivate_user_persists_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    async with session_factory() as s:
        target = User(
            email=f"inactive-{uuid.uuid4()}@test.local",
            display_name="Inactive",
            role=role,
            auth_source=AuthSource.LOCAL,
            active=False,
        )
        s.add(target)
        await s.commit()
        await s.refresh(target)

    before = asyncio.all_tasks()
    result = await reactivate_user(admin, target.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.active is True

    async with session_factory() as s:
        persisted = await s.get(User, target.id)
        assert persisted.active is True

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.USER_REACTIVATED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_reactivate_user_unknown_user_raises_not_found(db):
    with pytest.raises(NotFoundError):
        await reactivate_user(await _make_admin_user(db), uuid.uuid4())


@pytest.mark.asyncio
async def test_reactivate_user_refuses_dev_seed_user_when_bypass_off(db, monkeypatch):
    """Reactivating the seed user by hand while the
    bypass is off is refused (it is also deactivated at boot in this
    state — see test_dev_seed.py's seed_dev_admin_deactivation tests)."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    dev_user.active = False
    await db.commit()

    with pytest.raises(ConflictError):
        await reactivate_user(admin, dev_user.id)


@pytest.mark.asyncio
async def test_reactivate_user_allows_dev_seed_user_when_bypass_on(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    dev_user.active = False
    await db.commit()

    result = await reactivate_user(admin, dev_user.id)

    assert result.active is True


# ---------------------------------------------------------------------------
# change_role()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_change_role_persists_and_writes_audit_action(session_factory):
    # See test_reset_credential_and_deactivate_revoke_existing_sessions'
    # own comment on why this must be a real local admin, not the SSO stub.
    admin = await _make_committed_local_admin_user(session_factory)
    target = await _make_committed_local_user(session_factory, role="user")

    before = asyncio.all_tasks()
    result = await change_role(admin, target.id, UserChangeRoleRequest(role="admin"))
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.role == "admin"

    async with session_factory() as s:
        persisted = await s.get(User, target.id)
        assert persisted.role == "admin"

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.USER_ROLE_CHANGED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None
        assert audit_row.confirmed_payload["role"] == "admin"


@pytest.mark.asyncio
async def test_change_role_unknown_user_raises_not_found(db):
    role = await _make_role(db)
    with pytest.raises(NotFoundError):
        await change_role(
            await _make_admin_user(db), uuid.uuid4(), UserChangeRoleRequest(role=role)
        )


@pytest.mark.asyncio
async def test_change_role_refuses_dev_seed_user_as_target_when_bypass_on(db, monkeypatch):
    """The dev-bypass seed user is always an admin (the
    "Sign in as dev admin" button promises one): demoting it is refused."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    assert dev_user.role == "admin"

    with pytest.raises(ConflictError, match="always an admin"):
        await change_role(admin, dev_user.id, UserChangeRoleRequest(role="user"))


@pytest.mark.asyncio
async def test_change_role_refuses_dev_seed_user_as_target_when_bypass_off(db, monkeypatch):
    """Same refusal with the bypass off — unconditional."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)

    with pytest.raises(ConflictError, match="always an admin"):
        await change_role(admin, dev_user.id, UserChangeRoleRequest(role="user"))


@pytest.mark.asyncio
async def test_change_role_refuses_bootstrap_admin_demotion(db):
    """A SECOND real, sign-in-capable local admin exists
    — see
    test_deactivate_user_refuses_bootstrap_admin's own comment on why;
    without one, bootstrap is the platform's only counting admin and the
    zero-active-admin lockout guard would ALSO refuse this demotion,
    masking whether the bootstrap-demotion check is what actually fired."""
    admin = await _make_admin_user(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    bootstrap = await _make_local_user(db, role=admin_role, is_bootstrap_admin=True)
    await _make_local_user(db, role=admin_role)  # a second counting admin

    with pytest.raises(ConflictError, match="bootstrap admin"):
        await change_role(admin, bootstrap.id, UserChangeRoleRequest(role=non_admin_role))

    # Keeping the bootstrap admin 'admin' is fine (a no-op).
    result = await change_role(admin, bootstrap.id, UserChangeRoleRequest(role="admin"))
    assert result.role == "admin"


# ---------------------------------------------------------------------------
# delete_user()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_user_removes_row_cascades_ownership_and_writes_audit_action(
    session_factory,
):
    # See test_reset_credential_and_deactivate_revoke_existing_sessions'
    # own comment on why this must be a real local admin, not the SSO stub.
    admin = await _make_committed_local_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)

    # A personal skill (owned by the target) and a private
    # automation blueprint (user_id) owned by the target. Both go by ON
    # DELETE CASCADE (backend.services.admin_users's module docstring); the
    # persona the skill was taught on stays.
    async with session_factory() as s:
        from backend.db.models.personas import Persona
        from backend.db.models.providers import LlmModel, LlmProvider

        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
        s.add(model)
        await s.flush()
        home = Persona(name=f"Home {uuid.uuid4().hex[:8]}")
        s.add(home)
        await s.flush()
        await set_persona_models(s, home.id, model.id)
        personal_skill = Skill(
            name=f"p-{uuid.uuid4().hex[:8]}-skill",
            display_name="Personal Skill",
            owner_user_id=target.id,
            owner_persona_id=home.id,
        )
        s.add(personal_skill)
        await s.flush()
        blueprint = Automation(user_id=target.id, display_name="Private Blueprint")
        s.add(blueprint)
        await s.commit()
        home_id = home.id
        personal_skill_id, blueprint_id = personal_skill.id, blueprint.id

    before = asyncio.all_tasks()
    await delete_user(admin, target.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        assert await s.get(User, target.id) is None
        assert await s.get(Skill, personal_skill_id) is None
        assert await s.get(Persona, home_id) is not None  # the persona stays
        assert await s.get(Automation, blueprint_id) is None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.USER_DELETED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None
        assert audit_row.confirmed_payload["user_id"] == str(target.id)


@pytest.mark.asyncio
async def test_delete_user_calls_blob_store_delete_for_the_target_users_attachments(
    session_factory, monkeypatch
):
    """``delete_user`` sweeps the target's
    conversations via the existing ``ON DELETE CASCADE`` (module docstring)
    — this proves the attachment blob refs are collected BEFORE that
    cascade and the actual ``BlobStore.delete`` calls
    (``backend.services._conversations_persistence.delete_attachment_blobs``)
    run AFTER it commits, the same "patch where
    imported" spy pattern as ``test_attachment_blob_delete_wiring.py``'s
    delete_conversation/delete_all_conversations/reaper coverage (which
    also carries that suite's dedicated ordering-proof test) — this is
    that suite's ``delete_user`` counterpart, kept here instead because
    every other ``delete_user`` fixture/guard-rail helper already lives in
    this file.
    """
    import backend.services._conversations_persistence as persistence_module
    from backend.db.models.conversations import Conversation, Message, MessageAttachment
    from backend.services._conversations_persistence import (
        persist_message_attachments,
        persist_user_message,
    )

    admin = await _make_committed_local_admin_user(session_factory)
    role = await _make_committed_role(session_factory)
    target = await _make_committed_local_user(session_factory, role=role)

    async with session_factory() as s:
        conv = Conversation(user_id=target.id)
        s.add(conv)
        await s.flush()
        msg = await persist_user_message(s, conv, "hello with image")
        await persist_message_attachments(s, msg, [(b"\x89PNG\r\n\x1a\n", "image/png")], target.id)
        await s.commit()
        conv_id = conv.id

    async with session_factory() as s:
        object_keys = (
            (
                await s.execute(
                    select(MessageAttachment.object_key)
                    .join(Message, Message.id == MessageAttachment.message_id)
                    .where(Message.conversation_id == conv_id)
                )
            )
            .scalars()
            .all()
        )
    assert len(object_keys) == 1

    deleted_keys: list[str] = []

    class _SpyBlobStore:
        def delete(self, key, *, row=None):
            deleted_keys.append(key)

        def put(self, key, data, *, row=None):
            raise AssertionError("put() should never be called from delete_user")

        def get(self, key, *, row=None):
            raise AssertionError("get() should never be called from delete_user")

        def exists(self, key, *, row=None):
            raise AssertionError("exists() should never be called from delete_user")

    monkeypatch.setattr(
        persistence_module, "get_blob_store_for_backend", lambda backend: _SpyBlobStore()
    )

    before = asyncio.all_tasks()
    await delete_user(admin, target.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert deleted_keys == [k or "" for k in object_keys]

    async with session_factory() as s:
        assert await s.get(User, target.id) is None
        assert await s.get(Conversation, conv_id) is None


@pytest.mark.asyncio
async def test_delete_user_allows_the_dev_seed_user_and_the_bypass_recreates_it(db, monkeypatch):
    """With no seed ROLE left to orphan, deleting the dev-bypass
    seed user is an ordinary delete (the refusal existed
    only because the role was identified through it). The next bypass
    sign-in simply seeds a fresh admin."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    dev_id = dev_user.id

    await delete_user(admin, dev_id)
    assert await db.get(User, dev_id) is None

    again = await get_or_create_dev_admin(db)
    assert again.id != dev_id
    assert again.role == "admin"


@pytest.mark.asyncio
async def test_delete_user_refuses_bootstrap_admin(db):
    """See test_deactivate_user_refuses_bootstrap_admin's own comment on
    why a second counting admin is required here."""
    admin = await _make_admin_user(db)
    role = await _make_role(db, is_admin=True)
    bootstrap = await _make_local_user(db, role=role, is_bootstrap_admin=True)
    await _make_local_user(db, role=role)  # a second counting admin

    with pytest.raises(ConflictError, match="bootstrap admin"):
        await delete_user(admin, bootstrap.id)


@pytest.mark.asyncio
async def test_delete_user_refuses_self(db):
    admin = await _make_admin_user(db)

    with pytest.raises(ConflictError, match="own account"):
        await delete_user(admin, admin.id)


@pytest.mark.asyncio
async def test_delete_user_refuses_when_audit_history_exists(db):
    # A real, sign-in-capable local admin, distinct from ``target`` — see
    # test_reset_credential_and_deactivate_revoke_existing_sessions' own
    # comment; without one, this would raise for the WRONG reason (the
    # zero-active-admin guard, checked first) instead of the audit-history
    # guard this test exists to cover.
    admin = await _make_local_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    db.add(AuditEvent(user_id=target.id, user_role=role, status="success"))
    await db.flush()

    with pytest.raises(ConflictError, match="recorded activity"):
        await delete_user(admin, target.id)


@pytest.mark.asyncio
async def test_delete_user_unknown_user_raises_not_found(db):
    with pytest.raises(NotFoundError):
        await delete_user(await _make_admin_user(db), uuid.uuid4())


# ---------------------------------------------------------------------------
# Zero-active-admin lockout guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_change_role_refuses_self_demotion(db):
    """Self-demotion is refused CATEGORICALLY, independent of the
    zero-active-admin lockout guard — a second active admin is created
    here specifically so that OTHER guard can never fire and confound
    this assertion (collhive_test_a's ambient global admin count is not
    something a test should rely on either way)."""
    admin = await _make_admin_user(db)
    await _make_local_user(db, role="admin")  # a second active admin
    non_admin_role = await _make_role(db, is_admin=False)

    with pytest.raises(ConflictError, match="own role"):
        await change_role(admin, admin.id, UserChangeRoleRequest(role=non_admin_role))


@pytest.mark.asyncio
async def test_change_role_refuses_when_it_would_leave_zero_active_admins(db):
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=admin_role)  # the only active admin now
    caller = await _make_local_user(db, role=non_admin_role)

    # The same wording as the delete/deactivate guard.
    with pytest.raises(ConflictError) as exc:
        await change_role(caller, target.id, UserChangeRoleRequest(role=non_admin_role))
    assert str(exc.value) == (
        "Cannot change this user's role: it would leave no active admin users."
    )
    assert (await db.get(User, target.id)).role == "admin"


@pytest.mark.asyncio
async def test_deactivate_user_refuses_when_it_would_leave_zero_active_admins(db):
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=admin_role)
    caller = await _make_local_user(db, role=non_admin_role)

    with pytest.raises(ConflictError, match="active admin"):
        await deactivate_user(caller, target.id)


@pytest.mark.asyncio
async def test_delete_user_refuses_when_it_would_leave_zero_active_admins(db):
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=admin_role)
    caller = await _make_local_user(db, role=non_admin_role)

    with pytest.raises(ConflictError, match="active admin"):
        await delete_user(caller, target.id)


@pytest.mark.asyncio
async def test_change_role_two_admins_one_demoted_is_fine(db):
    """The positive case: with two active
    admins, demoting ONE of them (not the caller) is allowed — the
    platform still has an active admin afterward."""
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    admin_a = await _make_local_user(db, role=admin_role)
    admin_b = await _make_local_user(db, role=admin_role)

    result = await change_role(admin_a, admin_b.id, UserChangeRoleRequest(role=non_admin_role))

    assert result.role == non_admin_role


@pytest.mark.asyncio
async def test_deactivate_user_two_admins_one_deactivated_is_fine(db):
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    admin_a = await _make_local_user(db, role=admin_role)
    admin_b = await _make_local_user(db, role=admin_role)

    result = await deactivate_user(admin_a, admin_b.id)

    assert result.active is False


# ---------------------------------------------------------------------------
# Local sign-in disabled (auth_sources='oidc')
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_user_refuses_when_local_sign_in_disabled(db):
    await _set_auth_sources(db, TenantAuthSources.OIDC)
    admin = await _make_admin_user(db)
    role = await _make_role(db)

    with pytest.raises(ConflictError, match="Local sign-in is disabled"):
        await create_user(
            admin,
            UserCreateRequest(email=f"x-{uuid.uuid4()}@test.local", display_name="X", role=role),
        )


@pytest.mark.asyncio
async def test_reset_credential_refuses_when_local_sign_in_disabled(db):
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    await _set_auth_sources(db, TenantAuthSources.OIDC)
    admin = await _make_admin_user(db)

    with pytest.raises(ConflictError, match="Local sign-in is disabled"):
        await reset_credential(admin, target.id)


@pytest.mark.asyncio
async def test_create_user_allowed_when_auth_sources_is_both(db):
    await _set_auth_sources(db, TenantAuthSources.BOTH)
    admin = await _make_admin_user(db)
    role = await _make_role(db)

    result = await create_user(
        admin,
        UserCreateRequest(email=f"y-{uuid.uuid4()}@test.local", display_name="Y", role=role),
    )
    assert result.user.role == role


# ---------------------------------------------------------------------------
# oauth_consent_pending cascades; never blocks delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_user_with_pending_oauth_consent_cascades_and_succeeds(db):
    from backend.db.models.configuration import McpServer

    # See test_reset_credential_and_deactivate_revoke_existing_sessions'
    # own comment on why this must be a real local admin, not the SSO stub.
    admin = await _make_local_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    db.add(
        OauthConsentPending(
            state=uuid.uuid4(),
            user_id=target.id,
            mcp_server_id=server.id,
            original_request_context={},
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
    )
    await db.flush()

    await delete_user(admin, target.id)

    assert await db.get(User, target.id) is None
    remaining = await db.execute(
        select(OauthConsentPending).where(OauthConsentPending.user_id == target.id)
    )
    assert remaining.first() is None


# ---------------------------------------------------------------------------
# The zero-active-
# admin guard is now auth_sources-aware: an admin-role user who CANNOT
# actually sign in under the CURRENT auth_sources setting must not count
# as "a way in" any more. These reproduce two NON-
# concurrent sequences — two ordinary, back-to-back admin actions, no
# interleaving/locking involved — that reached a total lockout under the
# guard's ORIGINAL (auth_source-agnostic) reading: switch auth_sources to
# 'local', then deactivate/change-role the platform's only genuinely
# usable local admin, while a second admin-role user exists but is an SSO
# account that can never sign in locally (and, in these tests, OIDC isn't
# even configured, so it wouldn't count under 'oidc'/'both' either).
# Mutation proof (documented, not a permanent test):
# reverting count_admins_able_to_sign_in's per-user condition to "any
# active admin-role user, regardless of auth_source" makes every test in
# this section fail (the guard no longer refuses — deactivate_user/
# change_role both silently succeed), then restoring it makes them pass
# again.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivate_user_refuses_when_only_other_admin_is_sso_under_auth_sources_local(db):
    """Sequence B (deactivate): auth_sources='local'; the only ADMIN who
    can actually sign in is a local admin with a password; a second
    admin-role user exists but is SSO — that SSO admin must NOT count, so
    deactivating the local admin must be refused rather than silently
    reaching a total lockout (OIDC isn't configured either, so the SSO
    admin wouldn't count under 'oidc'/'both' here regardless)."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)  # isolate from ambient committed admin rows
    sso_admin = await _make_admin_user(db)  # active, admin-role — must NOT count
    admin_role = await _make_role(db, is_admin=True)
    local_admin = await _make_local_user(db, role=admin_role)  # the only real way in

    with pytest.raises(ConflictError, match="active admin"):
        await deactivate_user(sso_admin, local_admin.id)


@pytest.mark.asyncio
async def test_change_role_refuses_when_only_other_admin_is_sso_under_auth_sources_local(db):
    """Sequence B, the change_role variant: same shape, demoting the only
    real local admin to a non-admin role must also be refused."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    sso_admin = await _make_admin_user(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    local_admin = await _make_local_user(db, role=admin_role)

    with pytest.raises(ConflictError, match="active admin"):
        await change_role(sso_admin, local_admin.id, UserChangeRoleRequest(role=non_admin_role))


@pytest.mark.asyncio
async def test_deactivate_user_allowed_when_other_admin_is_sso_and_oidc_actually_configured(db):
    """Positive control for the sequence above — SAME shape (auth_sources
    now 'both', a local admin, and a separate SSO admin), but OIDC is
    ACTUALLY configured this time: the SSO admin genuinely can sign in, so
    deactivating the local admin is fine. Proves the fix is precise —
    it isn't "SSO never counts", it's "SSO counts only when it would
    actually work"."""
    await _set_tenant_config(
        db,
        auth_sources=TenantAuthSources.BOTH,
        oidc_issuer="https://idp.example.com",
        oidc_client_id="real-client-id",
    )
    await _neutralize_other_admins(db)
    sso_admin = await _make_admin_user(db)
    admin_role = await _make_role(db, is_admin=True)
    local_admin = await _make_local_user(db, role=admin_role)

    result = await deactivate_user(sso_admin, local_admin.id)

    assert result.active is False


@pytest.mark.asyncio
async def test_deactivate_user_refuses_when_only_other_admin_is_local_without_password_or_link(
    db,
):
    """A local admin-role user who is active but has NEITHER a password
    NOR a live setup link cannot actually sign in — a would-be "way in"
    that isn't one. Distinct from the SSO cases above: this proves the
    'local' branch's own eligibility check (not just "auth_source==local")
    is what's enforced."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    unusable_admin = await _make_local_user(db, role=admin_role, password_hash=None)
    target = await _make_local_user(db, role=admin_role)

    with pytest.raises(ConflictError, match="active admin"):
        await deactivate_user(unusable_admin, target.id)


@pytest.mark.asyncio
async def test_deactivate_user_allowed_when_other_admin_has_a_live_setup_link_not_a_password(db):
    """An active local admin with NO password but an unexpired, UNUSED
    setup link IS a real way in
    — they can complete the link and sign in — so they
    DO count, and deactivating a DIFFERENT admin is fine."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    admin_with_link = await _make_local_user(db, role=admin_role, password_hash=None)
    await _auth_shared.create_setup_token(
        db,
        user_id=admin_with_link.id,
        token_hash="fake-hash-for-test",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    await db.flush()
    target = await _make_local_user(db, role=admin_role)

    result = await deactivate_user(admin_with_link, target.id)

    assert result.active is False


# ---------------------------------------------------------------------------
# The guard must fire only on the
# >=1 -> 0 TRANSITION, not whenever the platform is ALREADY at zero admins
# able to sign in. Before this fix, an already-zero platform blocked
# deactivate/delete/change_role on ANY user whatsoever — including an
# unrelated non-admin employee who has nothing to do with admin access,
# precisely when an admin might most urgently need to act on one. Mutation
# proof (documented, not a permanent test): reverting
# _would_remove_last_active_admin to skip the "does the target currently
# count" check makes every -> 200 test below fail (spuriously refused),
# then restoring it makes them pass again.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivate_user_allowed_on_non_admin_when_zero_admins_already_count(db):
    """auth_sources='local', zero admins currently able to sign in (no
    counting admin exists at all) — deactivating an UNRELATED non-admin
    employee must succeed: this action isn't what causes the zero state,
    so it isn't this guard's place to refuse it."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=non_admin_role)
    caller = await _make_local_user(db, role=non_admin_role)

    result = await deactivate_user(caller, target.id)

    assert result.active is False


@pytest.mark.asyncio
async def test_delete_user_allowed_on_non_admin_when_zero_admins_already_count(db):
    """The delete_user analogue of the test above."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=non_admin_role)
    caller = await _make_local_user(db, role=non_admin_role)

    await delete_user(caller, target.id)

    assert await db.get(User, target.id) is None


@pytest.mark.asyncio
async def test_change_role_allowed_on_non_admin_when_zero_admins_already_count(db):
    """The change_role analogue of the test above — reassigning a
    non-admin's role, between two non-admin roles, must succeed."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    old_role = await _make_role(db, is_admin=False)
    new_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=old_role)
    caller = await _make_local_user(db, role=old_role)

    result = await change_role(caller, target.id, UserChangeRoleRequest(role=new_role))

    assert result.role == new_role


@pytest.mark.asyncio
async def test_delete_user_refuses_on_the_last_counting_admin_when_zero_admins_would_result(db):
    """The mirror control for delete_user: when the TARGET genuinely is
    the platform's one counting admin, the guard still fires — the
    fix only stops it firing on UNRELATED users, it does not stop it
    protecting the real >=1 -> 0 transition."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=admin_role, password_hash="argon2-fake-hash")
    caller = await _make_local_user(db, role=non_admin_role)

    with pytest.raises(ConflictError, match="active admin"):
        await delete_user(caller, target.id)


@pytest.mark.asyncio
async def test_change_role_refuses_on_the_last_counting_admin_when_zero_admins_would_result(db):
    """The mirror control for change_role."""
    await _set_auth_sources(db, TenantAuthSources.LOCAL)
    await _neutralize_other_admins(db)
    admin_role = await _make_role(db, is_admin=True)
    non_admin_role = await _make_role(db, is_admin=False)
    target = await _make_local_user(db, role=admin_role, password_hash="argon2-fake-hash")
    caller = await _make_local_user(db, role=non_admin_role)

    with pytest.raises(ConflictError, match="active admin"):
        await change_role(caller, target.id, UserChangeRoleRequest(role=non_admin_role))
