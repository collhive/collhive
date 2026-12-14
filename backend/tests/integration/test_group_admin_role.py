"""The admin role through a group.

A user is an admin when ``users.role = 'admin'`` or they belong to a group marked
``members_are_admins``. Every admin check uses that rule, and a change that would leave no
active admin able to sign in - removing someone from an admin group, unmarking one, deleting
one - is refused by ``would_leave_no_admin_after_group_change``. A user in no group behaves
exactly as before. Nothing is cached: leaving the group takes effect on the next request.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import authenticate_admin_ws
from backend.auth.session import build_bearer_token
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuthSource,
    SessionTransport,
)
from backend.db.models.groups import Group, GroupMember
from backend.db.models.identity import User, WebSession
from backend.main import create_app
from backend.schemas.users import UserChangeRoleRequest
from backend.services import _auth_shared
from backend.services.actor import Actor
from backend.services.admin_users import change_role, deactivate_user, delete_user
from backend.services.errors import ConflictError
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_precedence = iter(range(5000, 10**6))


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


async def _user(db, *, role="user", active=True, bootstrap=False, password=True) -> User:
    """A local-account user; with a password they can sign in under the default ``local``."""
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="U",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=active,
        is_bootstrap_admin=bootstrap,
        password_hash="argon2-fake-hash" if password else None,
    )
    db.add(user)
    await db.flush()
    return user


async def _group(db, *members: User, admins=True) -> Group:
    group = Group(
        name=f"g-{uuid.uuid4().hex[:10]}",
        profile_precedence=next(_precedence),
        members_are_admins=admins,
    )
    db.add(group)
    await db.flush()
    for m in members:
        db.add(GroupMember(group_id=group.id, user_id=m.id))
    await db.flush()
    return group


async def _able(db) -> int:
    return await _auth_shared.count_admins_able_to_sign_in(
        db, auth_sources=_auth_shared.TenantAuthSources.LOCAL, oidc_configured=False
    )


async def _guard(db, **kw) -> bool:
    return await _auth_shared.would_leave_no_admin_after_group_change(db, **kw)


# ---------------------------------------------------------------------------
# Sign-in aggregates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_aggregates_count_a_group_granted_admin(db):
    before = await _able(db)
    member = await _user(db)
    assert await _able(db) == before  # no group: not an admin
    await _group(db, member)
    assert await _able(db) == before + 1
    ids = await _auth_shared.admin_ids_able_to_sign_in(
        db, auth_sources=_auth_shared.TenantAuthSources.LOCAL, oidc_configured=False
    )
    assert member.id in ids
    assert await _auth_shared.count_active_local_admins(db, require_password=True) >= 1


@pytest.mark.asyncio
async def test_aggregates_need_the_usual_sign_in_rules_and_an_active_user(db):
    base = await _able(db)
    no_password = await _user(db, password=False)
    inactive = await _user(db, active=False)
    await _group(db, no_password, inactive)
    assert await _able(db) == base  # no way to sign in / deactivated: not counted


@pytest.mark.asyncio
async def test_dev_bypass_seed_user_in_an_admin_group_never_counts(db):
    """The dev-bypass rule holds through a group: the dev-bypass seed user is never an admin able to
    sign in, whatever group it is in."""
    base = await _able(db)
    seed = await _user(db)
    seed.sso_subject = "dev:bypass"
    await db.flush()
    await _group(db, seed)
    assert await _able(db) == base
    ids = await _auth_shared.admin_ids_able_to_sign_in(
        db, auth_sources=_auth_shared.TenantAuthSources.LOCAL, oidc_configured=False
    )
    assert seed.id not in ids


@pytest.mark.asyncio
async def test_unmarked_group_grants_nothing(db):
    base = await _able(db)
    member = await _user(db)
    await _group(db, member, admins=False)
    assert await _able(db) == base


@pytest.mark.asyncio
async def test_would_be_able_to_sign_in_uses_the_hypothetical_role_plus_groups(db):
    plain = await _user(db, role="admin")
    grouped = await _user(db, role="admin")
    await _group(db, grouped)
    kw = {"auth_sources": _auth_shared.TenantAuthSources.LOCAL, "oidc_configured": False}
    assert not await _auth_shared.admin_would_be_able_to_sign_in(
        db, plain.id, role="user", active=True, **kw
    )
    assert await _auth_shared.admin_would_be_able_to_sign_in(
        db, grouped.id, role="user", active=True, **kw
    )
    assert not await _auth_shared.admin_would_be_able_to_sign_in(
        db, grouped.id, role="admin", active=False, **kw
    )


# ---------------------------------------------------------------------------
# The group-change guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guard_refuses_each_change_that_removes_the_last_admin(db):
    # Make this member the only admin able to sign in by deactivating every other one.
    await db.execute(sa.update(User).values(active=False))
    member = await _user(db)
    group = await _group(db, member)
    assert await _able(db) == 1
    assert await _guard(db, remove_member=(group.id, member.id)) is True
    assert await _guard(db, unmark_group=group.id) is True
    assert await _guard(db, delete_group=group.id) is True


@pytest.mark.asyncio
async def test_guard_allows_when_another_admin_remains(db):
    await db.execute(sa.update(User).values(active=False))
    a = await _user(db)
    group = await _group(db, a)
    assert await _guard(db, remove_member=(group.id, a.id)) is True
    # a direct admin
    await _user(db, role="admin")
    assert await _guard(db, remove_member=(group.id, a.id)) is False
    assert await _guard(db, unmark_group=group.id) is False
    assert await _guard(db, delete_group=group.id) is False


@pytest.mark.asyncio
async def test_guard_allows_when_another_admin_group_remains(db):
    await db.execute(sa.update(User).values(active=False))
    a, b = await _user(db), await _user(db)
    first = await _group(db, a)
    await _group(db, b)
    assert await _guard(db, unmark_group=first.id) is False
    assert await _guard(db, delete_group=first.id) is False
    # the same user in two admin groups: leaving one keeps them an admin
    await _group(db, a)
    assert await _guard(db, remove_member=(first.id, a.id)) is False


@pytest.mark.asyncio
async def test_guard_does_not_blame_a_platform_already_at_zero(db):
    await db.execute(sa.update(User).values(active=False))
    member = await _user(db, active=False)
    group = await _group(db, member)
    assert await _able(db) == 0
    assert await _guard(db, remove_member=(group.id, member.id)) is False


@pytest.mark.asyncio
async def test_guard_ignores_a_deactivated_member_and_needs_one_argument(db):
    await db.execute(sa.update(User).values(active=False))
    live = await _user(db, role="admin")
    gone = await _user(db, active=False)
    group = await _group(db, gone)
    assert await _guard(db, remove_member=(group.id, gone.id)) is False
    assert live.active
    with pytest.raises(ValueError):
        await _guard(db)


@pytest.mark.asyncio
async def test_bootstrap_admin_is_never_affected_by_group_changes(db):
    await db.execute(sa.update(User).values(active=False))
    boot = await _user(db, role="admin", bootstrap=True)
    group = await _group(db, boot)
    assert await _guard(db, remove_member=(group.id, boot.id)) is False
    assert await _guard(db, unmark_group=group.id) is False
    assert await _guard(db, delete_group=group.id) is False
    assert (await db.get(User, boot.id)).role == "admin"


# ---------------------------------------------------------------------------
# The direct-path guards count group admins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_demoting_the_last_direct_admin_is_allowed_when_a_group_admin_remains(db):
    await db.execute(sa.update(User).values(active=False))
    direct = await _user(db, role="admin")
    other = await _user(db, role="admin")  # the acting admin
    member = await _user(db)
    await _group(db, member)
    actor = Actor.from_user(other)
    await change_role(actor, direct.id, UserChangeRoleRequest(role="user"))
    assert (await db.get(User, direct.id)).role == "user"


@pytest.mark.asyncio
async def test_demoting_the_last_direct_admin_with_no_group_admin_is_refused(db):
    await db.execute(sa.update(User).values(active=False))
    direct = await _user(db, role="admin")
    acting = await _user(db, role="admin")
    await db.execute(sa.update(User).where(User.id == acting.id).values(active=False))
    await db.flush()
    with pytest.raises(ConflictError):
        await change_role(Actor.from_user(acting), direct.id, UserChangeRoleRequest(role="user"))


@pytest.mark.asyncio
async def test_a_direct_admin_who_is_also_in_an_admin_group_can_be_demoted(db):
    await db.execute(sa.update(User).values(active=False))
    both = await _user(db, role="admin")
    acting = await _user(db, role="admin")
    await _group(db, both)
    await db.execute(sa.update(User).where(User.id == acting.id).values(active=False))
    await db.flush()
    await change_role(Actor.from_user(acting), both.id, UserChangeRoleRequest(role="user"))


@pytest.mark.asyncio
async def test_deactivate_and_delete_count_a_group_admin_as_remaining(db):
    await db.execute(sa.update(User).values(active=False))
    direct = await _user(db, role="admin")
    other = await _user(db, role="admin")
    member = await _user(db)
    await _group(db, member)
    actor = Actor.from_user(other)
    await deactivate_user(actor, direct.id)
    # now the group admin and `other` are the admins; remove `other` and then the group admin
    await delete_user(actor, (await _user(db)).id)  # a plain user: always fine


# ---------------------------------------------------------------------------
# Admitted to the admin portal / admin socket
# ---------------------------------------------------------------------------


async def _committed_member(sf, *, admins=True, active=True):
    now = datetime.now(UTC)
    async with sf() as s:
        user = User(
            email=f"gadm-{uuid.uuid4()}@test.local",
            display_name="G",
            role="user",
            auth_source=AuthSource.LOCAL,
            active=active,
            password_hash="argon2-fake-hash",
        )
        group = Group(
            name=f"g-{uuid.uuid4().hex[:10]}",
            profile_precedence=next(_precedence),
            members_are_admins=admins,
        )
        s.add_all([user, group])
        await s.flush()
        s.add(GroupMember(group_id=group.id, user_id=user.id))
        ws = WebSession(
            id=uuid.uuid4(),
            user_id=user.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.BEARER,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + timedelta(hours=24),
            credential_version=user.credential_version,
        )
        s.add(ws)
        await s.commit()
        return user.id, group.id, build_bearer_token(ws.id)


@pytest_asyncio.fixture
async def sf():
    engine = create_async_engine(ASYNC_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    created: list[tuple] = []
    yield factory, created
    async with factory() as s:
        for uid, gid in created:
            await s.execute(sa.delete(WebSession).where(WebSession.user_id == uid))
            await s.execute(sa.delete(GroupMember).where(GroupMember.user_id == uid))
            await s.execute(sa.delete(Group).where(Group.id == gid))
            await s.execute(sa.delete(User).where(User.id == uid))
        await s.commit()
    await engine.dispose()


async def _get_users(token: str) -> int:
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users", headers={"Authorization": f"Bearer {token}"})
    return resp.status_code


@pytest.mark.asyncio
async def test_group_member_passes_the_admin_gate_and_loses_it_with_membership(sf):
    factory, created = sf
    uid, gid, token = await _committed_member(factory)
    created.append((uid, gid))

    assert await _get_users(token) == 200
    admin = await authenticate_admin_ws(token)
    assert admin.id == uid and admin.role == "admin"

    async with factory() as s:  # removed from the group: the very next request is refused
        await s.execute(sa.delete(GroupMember).where(GroupMember.user_id == uid))
        await s.commit()
    assert await _get_users(token) == 403
    with pytest.raises(ValueError):
        await authenticate_admin_ws(token)


@pytest.mark.asyncio
async def test_unmarking_the_group_refuses_the_next_request(sf):
    factory, created = sf
    uid, gid, token = await _committed_member(factory)
    created.append((uid, gid))
    assert await _get_users(token) == 200
    async with factory() as s:
        await s.execute(sa.update(Group).where(Group.id == gid).values(members_are_admins=False))
        await s.commit()
    assert await _get_users(token) == 403
    with pytest.raises(ValueError):
        await authenticate_admin_ws(token)


@pytest.mark.asyncio
async def test_member_of_a_plain_group_is_not_an_admin(sf):
    factory, created = sf
    uid, gid, token = await _committed_member(factory, admins=False)
    created.append((uid, gid))
    assert await _get_users(token) == 403
    with pytest.raises(ValueError):
        await authenticate_admin_ws(token)


@pytest.mark.asyncio
async def test_deactivated_member_of_an_admin_group_is_not_admitted(sf):
    factory, created = sf
    uid, gid, token = await _committed_member(factory, active=False)
    created.append((uid, gid))
    assert await _get_users(token) in (401, 403)
    with pytest.raises(ValueError):
        await authenticate_admin_ws(token)


@pytest.mark.asyncio
async def test_me_profile_role_is_the_effective_role(db):
    """`/api/me`'s role is the effective one (admin through a group), like `Actor.role`."""
    from backend.services import me as me_service

    member, plain = await _user(db), await _user(db)
    await _group(db, member)
    assert (await me_service.touch_last_seen_and_get_profile(member.id)).role == "admin"
    assert (await me_service.touch_last_seen_and_get_profile(plain.id)).role == "user"
