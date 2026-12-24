"""Groups, on committed data: one ``audit_admin_actions`` row per change,
and the last-admin guard running INSIDE the write transaction.

The guard test is the forced reproduction: two requests that each remove one of the last two
admins (through a group) run at once, with the window between the guard's check and the commit
held open. With the guard in the transaction the second one blocks on the tenant-config lock,
then sees the first one's result and is refused; with the guard after the commit - or absent -
both succeed and the platform is left with no admin.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import AdminActionType, AuthSource
from backend.db.models.governance import AdminAction
from backend.db.models.groups import Group, GroupMember
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile
from backend.db.models.tenant import TenantConfig
from backend.schemas.usage import UsageBoxesIn
from backend.services import groups as svc
from backend.services.errors import ConflictError
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_groups_api import ASYNC_URL
from backend.tests.integration.test_user_personas_service import make_model, make_persona


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _committed_user(s, *, role="user", active=True) -> User:
    uid = uuid.uuid4()
    user = User(
        email=f"c-{uid}@test.local",
        display_name=f"C {uid}",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=active,
        password_hash="argon2-fake-hash",
    )
    s.add(user)
    await s.flush()
    return user


async def _settle(before) -> None:
    """Wait for the fire-and-forget audit writes started since ``before``."""
    pending = asyncio.all_tasks() - before - {asyncio.current_task()}
    if pending:
        await asyncio.gather(*pending)


async def _audit(session_factory, admin_id) -> list[AdminAction]:
    async with session_factory() as s:
        rows = await s.execute(select_actions(admin_id))
        return list(rows.scalars().all())


def select_actions(admin_id):
    return sa.select(AdminAction).where(AdminAction.admin_user_id == admin_id)


@pytest.mark.asyncio
async def test_one_audit_row_per_change_with_the_right_type(session_factory):
    async with session_factory() as s:
        admin = await _committed_user(s, role="admin")
        other_admin = await _committed_user(s, role="admin")
        u1, u2 = await _committed_user(s), await _committed_user(s)
        model = await make_model(s)
        p1 = await make_persona(s, model, name=f"A-{uuid.uuid4()}")
        p2 = await make_persona(s, model, name=f"B-{uuid.uuid4()}")
        profile = SecurityProfile(name=f"p-{uuid.uuid4()}")
        s.add(profile)
        await s.commit()
    actor = make_actor(admin)
    assert other_admin  # keeps the guard out of the way

    before = asyncio.all_tasks()
    g = await svc.create_group(actor, f"Audited {uuid.uuid4().hex[:6]}")
    other = await svc.create_group(actor, f"Second {uuid.uuid4().hex[:6]}")
    await svc.rename_group(actor, g.id, f"Renamed {uuid.uuid4().hex[:6]}")
    await svc.add_members(actor, g.id, [u1.id, u2.id])  # a batch: ONE row
    await svc.add_members(actor, g.id, [u1.id])  # no-op: no row
    await svc.remove_members(actor, g.id, [u2.id])
    await svc.add_personas(actor, g.id, [p1.id, p2.id])  # a batch: ONE row
    await svc.add_personas(actor, g.id, [p1.id])  # no-op
    await svc.remove_personas(actor, g.id, [p1.id])
    await svc.set_security_profile(actor, g.id, profile.id)
    await svc.set_security_profile(actor, g.id, profile.id)  # no-op
    await svc.reorder_groups(actor, [other.id, g.id])
    await svc.reorder_groups(actor, [other.id, g.id])  # no-op
    await svc.set_debug_enabled(actor, g.id, True)
    await svc.set_debug_enabled(actor, g.id, True)  # no-op
    await svc.set_usage_boxes(actor, g.id, UsageBoxesIn(model=False, tokens=True, cost=False))
    await svc.set_members_are_admins(actor, g.id, True)
    await svc.set_members_are_admins(actor, g.id, False)
    await svc.delete_group(actor, g.id)
    await _settle(before)

    rows = await _audit(session_factory, admin.id)
    types = sorted(r.action_type for r in rows)
    assert types == sorted(
        t.value
        for t in [
            AdminActionType.GROUP_CREATED,
            AdminActionType.GROUP_CREATED,
            AdminActionType.GROUP_RENAMED,
            AdminActionType.GROUP_MEMBER_ADDED,
            AdminActionType.GROUP_MEMBER_REMOVED,
            AdminActionType.GROUP_PERSONA_CONNECTED,
            AdminActionType.GROUP_PERSONA_DISCONNECTED,
            AdminActionType.GROUP_SECURITY_PROFILE_CHANGED,
            AdminActionType.GROUP_PRECEDENCE_CHANGED,
            AdminActionType.GROUP_DEBUG_ENABLED_CHANGED,
            AdminActionType.GROUP_USAGE_VISIBILITY_CHANGED,
            AdminActionType.GROUP_ADMIN_FLAG_CHANGED,
            AdminActionType.GROUP_ADMIN_FLAG_CHANGED,
            AdminActionType.GROUP_DELETED,
        ]
    )
    by_type = {r.action_type: r for r in rows}
    added = by_type[AdminActionType.GROUP_MEMBER_ADDED.value].confirmed_payload
    assert {m["user_id"] for m in added["members"]} == {str(u1.id), str(u2.id)}
    assert added["group_id"] == str(g.id)
    connected = by_type[AdminActionType.GROUP_PERSONA_CONNECTED.value].confirmed_payload
    assert {p["persona_id"] for p in connected["personas"]} == {str(p1.id), str(p2.id)}
    deleted = by_type[AdminActionType.GROUP_DELETED.value].confirmed_payload
    assert deleted["members_affected"]["member_count"] == 1
    assert by_type[AdminActionType.GROUP_DELETED.value].tables_written == [
        "groups",
        "group_members",
        "group_personas",
    ]


@pytest.mark.asyncio
async def test_a_refused_change_writes_no_audit_row(session_factory):
    async with session_factory() as s:
        await s.execute(sa.update(User).values(active=False))
        admin = await _committed_user(s, role="admin")
        member = await _committed_user(s)
        group = Group(
            name=f"adm-{uuid.uuid4().hex[:8]}",
            profile_precedence=7_000_001 + (uuid.uuid4().int % 10**6),
            members_are_admins=True,
        )
        s.add(group)
        await s.flush()
        s.add(GroupMember(group_id=group.id, user_id=member.id))
        await s.execute(sa.update(User).where(User.id == admin.id).values(active=False))
        await s.commit()
    before = asyncio.all_tasks()
    with pytest.raises(ConflictError):
        await svc.remove_members(make_actor(admin), group.id, [member.id])
    with pytest.raises(ConflictError):
        await svc.delete_group(make_actor(admin), group.id)
    await _settle(before)
    assert await _audit(session_factory, admin.id) == []


async def _two_group_admins(session_factory, *, one_group: bool):
    """Two committed admins who are admins only through a group, and nobody else active."""
    async with session_factory() as s:
        # The guard serialises on the (always seeded) tenant_config row's lock.
        if (
            await s.execute(sa.select(sa.func.count()).select_from(TenantConfig))
        ).scalar_one() == 0:
            s.add(
                TenantConfig(
                    tenant_name="Test", app_display_name="Test", conversation_retention_days=30
                )
            )
        await s.execute(sa.update(User).values(active=False))
        acting = await _committed_user(s, role="admin")
        a, b = await _committed_user(s), await _committed_user(s)
        groups = []
        for _ in range(1 if one_group else 2):
            g = Group(
                name=f"race-{uuid.uuid4().hex[:8]}",
                profile_precedence=6_000_000 + (uuid.uuid4().int % 10**6),
                members_are_admins=True,
            )
            s.add(g)
            groups.append(g)
        await s.flush()
        if one_group:
            s.add_all([GroupMember(group_id=groups[0].id, user_id=u.id) for u in (a, b)])
        else:
            s.add(GroupMember(group_id=groups[0].id, user_id=a.id))
            s.add(GroupMember(group_id=groups[1].id, user_id=b.id))
        await s.flush()
        await s.execute(sa.update(User).where(User.id == acting.id).values(active=False))
        await s.commit()
    return acting, a, b, groups


@pytest.fixture
def commit_window(monkeypatch):
    """Hold the gap between a write and its commit open, so a second request overlaps it."""
    real = svc._commit

    async def slow_commit(db):
        await asyncio.sleep(0.4)
        await real(db)

    monkeypatch.setattr(svc, "_commit", slow_commit)


@pytest.mark.asyncio
async def test_concurrent_removals_of_the_last_two_admins_cannot_both_succeed(
    session_factory, commit_window
):
    acting, a, b, (group,) = await _two_group_admins(session_factory, one_group=True)
    actor = make_actor(acting)
    results = await asyncio.gather(
        svc.remove_members(actor, group.id, [a.id]),
        svc.remove_members(actor, group.id, [b.id]),
        return_exceptions=True,
    )
    refused = [r for r in results if isinstance(r, ConflictError)]
    done = [r for r in results if not isinstance(r, BaseException)]
    assert len(refused) == 1 and len(done) == 1, results
    assert "no active admin" in str(refused[0])
    async with session_factory() as s:
        left = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(GroupMember)
                .where(GroupMember.group_id == group.id)
            )
        ).scalar_one()
    assert left == 1  # one admin remains able to sign in


@pytest.mark.asyncio
async def test_concurrent_deletes_of_the_last_two_admin_groups_cannot_both_succeed(
    session_factory, commit_window
):
    acting, a, b, (g1, g2) = await _two_group_admins(session_factory, one_group=False)
    actor = make_actor(acting)
    results = await asyncio.gather(
        svc.delete_group(actor, g1.id),
        svc.delete_group(actor, g2.id),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ConflictError) for r in results) == 1, results
    assert sum(not isinstance(r, BaseException) for r in results) == 1, results


@pytest.mark.asyncio
async def test_concurrent_removals_from_different_groups_serialise_on_the_tenant_lock(
    session_factory, commit_window
):
    """Each admin is an admin through a group of their own, so the group rows' locks do not
    serialise the two removals - only the tenant-config lock inside the guard does."""
    acting, a, b, (g1, g2) = await _two_group_admins(session_factory, one_group=False)
    actor = make_actor(acting)
    results = await asyncio.gather(
        svc.remove_members(actor, g1.id, [a.id]),
        svc.remove_members(actor, g2.id, [b.id]),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ConflictError) for r in results) == 1, results
    assert sum(not isinstance(r, BaseException) for r in results) == 1, results


@pytest.mark.asyncio
async def test_concurrent_creates_all_succeed_with_distinct_precedences(
    session_factory, commit_window
):
    async with session_factory() as s:
        admin = await _committed_user(s, role="admin")
        await s.commit()
    actor = make_actor(admin)
    names = [f"conc-{uuid.uuid4().hex[:8]}" for _ in range(4)]
    results = await asyncio.gather(
        *(svc.create_group(actor, n) for n in names), return_exceptions=True
    )
    assert all(not isinstance(r, BaseException) for r in results), results
    assert len({r.profile_precedence for r in results}) == 4


async def _admin_group(s, *members, admins=True) -> Group:
    g = Group(
        name=f"own-{uuid.uuid4().hex[:8]}",
        profile_precedence=7_000_000 + (uuid.uuid4().int % 10**6),
        members_are_admins=admins,
    )
    s.add(g)
    await s.flush()
    s.add_all([GroupMember(group_id=g.id, user_id=u.id) for u in members])
    await s.flush()
    return g


@pytest.mark.asyncio
async def test_an_admin_cannot_remove_their_own_admin_rights_through_a_group(session_factory):
    """Mirrors the Users page: you cannot change your own role away. Removing yourself from the
    admin group, unmarking it and deleting it are each refused when it would leave you not an
    admin; another admin exists, so the last-admin guard is not what refuses."""
    async with session_factory() as s:
        await _committed_user(s, role="admin")  # someone else stays an admin
        me = await _committed_user(s)  # an admin only through the group
        group = await _admin_group(s, me)
        await s.commit()
    actor = make_actor(me)
    for call in (
        svc.remove_members(actor, group.id, [me.id]),
        svc.set_members_are_admins(actor, group.id, False),
        svc.delete_group(actor, group.id),
    ):
        with pytest.raises(ConflictError, match="your own admin rights"):
            await call
    async with session_factory() as s:
        assert (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(GroupMember)
                .where(GroupMember.group_id == group.id)
            )
        ).scalar_one() == 1
        assert (await s.get(Group, group.id)).members_are_admins is True


@pytest.mark.asyncio
async def test_an_admin_may_leave_an_admin_group_when_they_stay_admin_another_way(session_factory):
    async with session_factory() as s:
        await _committed_user(s, role="admin")
        by_role = await _committed_user(s, role="admin")  # direct role
        by_two = await _committed_user(s)  # two admin groups
        g_role = await _admin_group(s, by_role)
        g_one = await _admin_group(s, by_two)
        await _admin_group(s, by_two)
        await s.commit()
    # Direct role keeps them an admin: they may remove themselves, unmark, delete.
    await svc.remove_members(make_actor(by_role), g_role.id, [by_role.id])
    # Another admin group keeps them an admin: leave one, unmark one, delete one.
    actor = make_actor(by_two)
    await svc.remove_members(actor, g_one.id, [by_two.id])
    other = await _admin_group_with(session_factory, by_two)
    await svc.set_members_are_admins(actor, other.id, False)
    await svc.delete_group(actor, other.id)


async def _admin_group_with(session_factory, user) -> Group:
    async with session_factory() as s:
        g = await _admin_group(s, user)
        await s.commit()
        return g


async def _self_admin_in_two_groups(session_factory):
    """An admin only through two admin groups (G1, G2), with another admin elsewhere so the
    last-admin guard is not what refuses; the tenant row exists for its lock."""
    async with session_factory() as s:
        if (
            await s.execute(sa.select(sa.func.count()).select_from(TenantConfig))
        ).scalar_one() == 0:
            s.add(
                TenantConfig(
                    tenant_name="Test", app_display_name="Test", conversation_retention_days=30
                )
            )
        await _committed_user(s, role="admin")
        me = await _committed_user(s)
        g1 = await _admin_group(s, me)
        g2 = await _admin_group(s, me)
        await s.commit()
    return me, g1, g2


async def _memberships(session_factory, user_id, *group_ids) -> int:
    async with session_factory() as s:
        return (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(GroupMember)
                .where(GroupMember.user_id == user_id, GroupMember.group_id.in_(group_ids))
            )
        ).scalar_one()


@pytest.mark.asyncio
async def test_concurrent_self_removals_from_two_admin_groups_cannot_both_succeed(
    session_factory, commit_window
):
    """The own-admin check reads under the tenant lock the last-admin guard takes: with it
    before the guard, both removals passed and the admin lost their own rights."""
    me, g1, g2 = await _self_admin_in_two_groups(session_factory)
    actor = make_actor(me)
    results = await asyncio.gather(
        svc.remove_members(actor, g1.id, [me.id]),
        svc.remove_members(actor, g2.id, [me.id]),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ConflictError) for r in results) == 1, results
    assert await _memberships(session_factory, me.id, g1.id, g2.id) == 1


@pytest.mark.asyncio
async def test_concurrent_unmarks_of_two_admin_groups_cannot_both_succeed(
    session_factory, commit_window
):
    me, g1, g2 = await _self_admin_in_two_groups(session_factory)
    actor = make_actor(me)
    results = await asyncio.gather(
        svc.set_members_are_admins(actor, g1.id, False),
        svc.set_members_are_admins(actor, g2.id, False),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ConflictError) for r in results) == 1, results
    async with session_factory() as s:
        flags = (
            (
                await s.execute(
                    sa.select(Group.members_are_admins).where(Group.id.in_([g1.id, g2.id]))
                )
            )
            .scalars()
            .all()
        )
    assert sorted(flags) == [False, True]


@pytest.mark.asyncio
async def test_concurrent_deletes_of_two_admin_groups_cannot_both_remove_own_rights(
    session_factory, commit_window
):
    me, g1, g2 = await _self_admin_in_two_groups(session_factory)
    actor = make_actor(me)
    results = await asyncio.gather(
        svc.delete_group(actor, g1.id),
        svc.delete_group(actor, g2.id),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ConflictError) for r in results) == 1, results


@pytest.mark.asyncio
async def test_delete_preview_says_when_it_would_remove_your_own_admin_rights(session_factory):
    async with session_factory() as s:
        other = await _committed_user(s, role="admin")
        me = await _committed_user(s)
        only = await _admin_group(s, me)
        extra_me = await _committed_user(s)
        two_ways = await _admin_group(s, extra_me)
        await _admin_group(s, extra_me)
        await s.commit()
    assert (await svc.delete_preview(make_actor(me), only.id)).would_remove_own_admin is True
    # Someone else previewing the same group is not affected, and a second admin group keeps
    # the member an admin.
    assert (await svc.delete_preview(make_actor(other), only.id)).would_remove_own_admin is False
    assert (
        await svc.delete_preview(make_actor(extra_me), two_ways.id)
    ).would_remove_own_admin is False


@pytest.mark.asyncio
async def test_detail_level_changes_write_one_audit_row_each_and_a_repeat_none(session_factory):
    from backend.schemas.detail_level import DetailLevelRequest
    from backend.services import admin_users

    async with session_factory() as s:
        admin = await _committed_user(s, role="admin")
        user = await _committed_user(s)
        await s.commit()
    actor = make_actor(admin)

    before = asyncio.all_tasks()
    g = await svc.create_group(actor, f"Levelled {uuid.uuid4().hex[:6]}")
    await svc.set_detail_level(actor, g.id, "plain")
    await svc.set_detail_level(actor, g.id, "plain")  # no-op: no row
    await svc.set_detail_level(actor, g.id, None)
    await svc.set_detail_level(actor, g.id, None)  # no-op: no row
    await admin_users.set_detail_level(actor, user.id, DetailLevelRequest(detail_level="technical"))
    await admin_users.set_detail_level(actor, user.id, DetailLevelRequest(detail_level="technical"))
    await admin_users.set_detail_level(actor, user.id, DetailLevelRequest(detail_level=None))
    await _settle(before)

    rows = await _audit(session_factory, admin.id)
    group_rows = [r for r in rows if r.action_type == "group_detail_level_changed"]
    user_rows = [r for r in rows if r.action_type == "user_detail_level_changed"]
    assert len(group_rows) == 2
    assert {
        (r.confirmed_payload["previous_detail_level"], r.confirmed_payload["detail_level"])
        for r in group_rows
    } == {(None, "plain"), ("plain", None)}
    assert all(r.confirmed_payload["group_id"] == str(g.id) for r in group_rows)
    assert all(r.tables_written == ["groups"] for r in group_rows)
    assert len(user_rows) == 2
    assert {
        (r.confirmed_payload["previous_detail_level"], r.confirmed_payload["detail_level"])
        for r in user_rows
    } == {(None, "technical"), ("technical", None)}
    assert all(r.confirmed_payload["user_id"] == str(user.id) for r in user_rows)
    assert all(r.tables_written == ["users"] for r in user_rows)
