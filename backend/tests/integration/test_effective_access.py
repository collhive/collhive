"""``backend.services.effective_access``: every combining rule and the
sources it reports, through the async resolver and the SQL forms it is built from."""

import itertools
import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.groups import Group, GroupMember, GroupPersona
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.security_profiles import SecurityProfile
from backend.services.effective_access import (
    SourceKind,
    connected_persona_ids,
    effective_access,
    effective_admin_condition,
    effective_profile_id,
)
from backend.services.usage_boxes import NO_USAGE, UsageBoxes
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_user_personas_service import (
    connect_rows,
    make_model,
    make_persona,
    make_user,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_precedence = itertools.count(1_000_000)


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


async def _group(db, name: str, *members: User, personas=(), profile=None, **kw) -> Group:
    g = Group(
        name=f"{name} {uuid.uuid4()}",
        profile_precedence=kw.pop("precedence", next(_precedence)),
        security_profile_id=profile.id if profile else None,
        **kw,
    )
    db.add(g)
    await db.flush()
    for u in members:
        db.add(GroupMember(group_id=g.id, user_id=u.id))
    for p in personas:
        db.add(GroupPersona(group_id=g.id, persona_id=p.id))
    await db.flush()
    return g


async def _profile(db, name: str) -> SecurityProfile:
    p = SecurityProfile(name=f"{name} {uuid.uuid4()}")
    db.add(p)
    await db.flush()
    return p


async def _personas(db, n: int) -> list[Persona]:
    model = await make_model(db)
    return [await make_persona(db, model) for _ in range(n)]


def _group_ids(sources) -> set:
    return {s.group_id for s in sources if s.kind == SourceKind.GROUP}


async def _scalar_ids(db, select) -> set:
    return set((await db.execute(select)).scalars().all())


@pytest.mark.asyncio
async def test_no_group_is_exactly_the_direct_values(db):
    user = await make_user(db)
    a, b = await _personas(db, 2)
    await connect_rows(db, user, a)
    profile = await _profile(db, "P")
    user.security_profile_id = profile.id
    user.debug_enabled = True
    user.usage_show_tokens = True
    await db.flush()
    await _group(db, "Elsewhere", personas=[b], debug_enabled=True, members_are_admins=True)

    acc = await effective_access(db, user)
    assert acc.persona_ids == {a.id}
    assert acc.persona_sources[a.id][0].kind == SourceKind.DIRECT
    assert acc.profile_id == profile.id and acc.profile_source.kind == SourceKind.DIRECT
    assert acc.debug and [s.kind for s in acc.debug_sources] == [SourceKind.DIRECT]
    assert acc.usage == UsageBoxes(tokens=True)
    assert not acc.is_admin and acc.admin_sources == ()


@pytest.mark.asyncio
async def test_plain_user_with_nothing_has_nothing(db):
    acc = await effective_access(db, await make_user(db))
    assert acc.persona_ids == frozenset()
    assert acc.profile_id is None and acc.profile_source is None
    assert not acc.debug and acc.debug_sources == ()
    assert acc.usage == NO_USAGE and not any(acc.usage_sources.values())
    assert not acc.is_admin


@pytest.mark.asyncio
async def test_personas_union_direct_group_both_and_two_groups(db):
    user = await make_user(db)
    direct, grp, both, shared = await _personas(db, 4)
    await connect_rows(db, user, direct, both)
    g1 = await _group(db, "G1", user, personas=[grp, both, shared])
    g2 = await _group(db, "G2", user, personas=[shared])
    other = await _group(db, "Other", personas=await _personas(db, 1))

    acc = await effective_access(db, user)
    assert acc.persona_ids == {direct.id, grp.id, both.id, shared.id}
    assert [s.kind for s in acc.persona_sources[direct.id]] == [SourceKind.DIRECT]
    assert _group_ids(acc.persona_sources[grp.id]) == {g1.id}
    assert [s.kind for s in acc.persona_sources[both.id]] == [SourceKind.DIRECT, SourceKind.GROUP]
    assert _group_ids(acc.persona_sources[shared.id]) == {g1.id, g2.id}
    assert other.id not in _group_ids(s for ss in acc.persona_sources.values() for s in ss)
    # The SQL form agrees, and lists a doubly-reachable persona once.
    rows = list((await db.execute(sa.select(connected_persona_ids(user.id).subquery()))).all())
    assert len(rows) == 4


@pytest.mark.asyncio
async def test_persona_via_group_stops_when_membership_ends(db):
    user = await make_user(db)
    (p,) = await _personas(db, 1)
    g = await _group(db, "G", user, personas=[p])
    assert (await effective_access(db, user)).persona_ids == {p.id}
    await db.execute(sa.delete(GroupMember).where(GroupMember.group_id == g.id))
    assert (await effective_access(db, user)).persona_ids == frozenset()


@pytest.mark.asyncio
async def test_profile_direct_wins_over_groups(db):
    user = await make_user(db)
    direct, viaa = await _profile(db, "D"), await _profile(db, "A")
    user.security_profile_id = direct.id
    await _group(db, "G", user, profile=viaa, precedence=1)
    acc = await effective_access(db, user)
    assert acc.profile_id == direct.id and acc.profile_source.kind == SourceKind.DIRECT


@pytest.mark.asyncio
async def test_profile_lowest_precedence_among_groups_with_a_profile(db):
    user = await make_user(db)
    top, low = await _profile(db, "Top"), await _profile(db, "Low")
    await _group(db, "NoProfileFirst", user, precedence=next(_precedence) - 5_000)
    g_low = await _group(db, "Low", user, profile=low, precedence=2_000_000)
    g_top = await _group(db, "Top", user, profile=top, precedence=1_500_000)
    # A group the user is not in, with the best precedence of all, never applies.
    await _group(db, "Out", profile=await _profile(db, "Out"), precedence=1)

    acc = await effective_access(db, user)
    assert acc.profile_id == top.id
    assert acc.profile_source.group_id == g_top.id and g_low.id != g_top.id
    assert (await db.execute(sa.select(effective_profile_id(user.id)))).scalar_one() == top.id


@pytest.mark.asyncio
async def test_profile_none_when_no_source_has_one(db):
    user = await make_user(db)
    await _group(db, "NoProfile", user)
    acc = await effective_access(db, user)
    assert acc.profile_id is None and acc.profile_source is None


@pytest.mark.asyncio
async def test_debug_is_or_of_direct_and_groups(db):
    on_direct, on_group, off = [await make_user(db) for _ in range(3)]
    on_direct.debug_enabled = True
    await db.flush()
    g = await _group(db, "Dbg", on_group, debug_enabled=True)
    await _group(db, "NoDbg", on_direct, off)

    a = await effective_access(db, on_direct)
    assert a.debug and [s.kind for s in a.debug_sources] == [SourceKind.DIRECT]
    b = await effective_access(db, on_group)
    assert b.debug and _group_ids(b.debug_sources) == {g.id}
    c = await effective_access(db, off)
    assert not c.debug and c.debug_sources == ()


@pytest.mark.asyncio
async def test_usage_boxes_are_the_most_permissive_per_box(db):
    user = await make_user(db)
    user.usage_show_tokens = True
    await db.flush()
    g_none = await _group(db, "N", user)
    g_cost = await _group(db, "C", user, usage_show_cost=True)
    g_model = await _group(db, "M", user, usage_show_model=True, usage_show_tokens=True)
    acc = await effective_access(db, user)
    assert acc.usage == UsageBoxes(model=True, tokens=True, cost=True)
    assert _group_ids(acc.usage_sources["cost"]) == {g_cost.id}
    assert _group_ids(acc.usage_sources["model"]) == {g_model.id}
    # Tokens come from the user themself first, then the group that also has it.
    assert [s.kind for s in acc.usage_sources["tokens"]] == [SourceKind.DIRECT, SourceKind.GROUP]
    assert _group_ids(acc.usage_sources["tokens"]) == {g_model.id}
    assert g_none.id not in {s.group_id for v in acc.usage_sources.values() for s in v}

    # A group never lowers a direct value.
    await db.execute(sa.delete(GroupMember).where(GroupMember.user_id == user.id))
    acc = await effective_access(db, user)
    assert acc.usage == UsageBoxes(tokens=True)
    assert [s.kind for s in acc.usage_sources["tokens"]] == [SourceKind.DIRECT]
    assert acc.usage_sources["cost"] == () and acc.usage_sources["model"] == ()


@pytest.mark.asyncio
async def test_admin_by_role_or_by_admin_group(db):
    role_admin = await make_user(db, is_admin=True)
    via_group, in_plain, nobody = [await make_user(db) for _ in range(3)]
    g = await _group(db, "Admins", via_group, members_are_admins=True)
    await _group(db, "Plain", in_plain)

    a = await effective_access(db, role_admin)
    assert a.is_admin and [s.kind for s in a.admin_sources] == [SourceKind.DIRECT]
    b = await effective_access(db, via_group)
    assert b.is_admin and _group_ids(b.admin_sources) == {g.id}
    assert not (await effective_access(db, in_plain)).is_admin
    assert not (await effective_access(db, nobody)).is_admin

    ids = await _scalar_ids(
        db,
        sa.select(User.id).where(
            User.id.in_([role_admin.id, via_group.id, in_plain.id, nobody.id]),
            effective_admin_condition(),
        ),
    )
    assert ids == {role_admin.id, via_group.id}


@pytest.mark.asyncio
async def test_deactivated_member_still_resolves(db):
    user = await make_user(db)
    (p,) = await _personas(db, 1)
    await _group(db, "G", user, personas=[p])
    user.is_active = False
    await db.flush()
    assert (await effective_access(db, user)).persona_ids == {p.id}


@pytest.mark.asyncio
async def test_group_only_values_ignore_the_direct_settings(db):
    """What the groups alone give, for the Users page's "Still ... through ..." notes."""
    user = await make_user(db)
    direct, viaa, viab = await _profile(db, "D"), await _profile(db, "A"), await _profile(db, "B")
    user.security_profile_id = direct.id
    user.usage_show_tokens = user.usage_show_cost = True
    await db.flush()
    g_a = await _group(db, "A", user, profile=viaa, precedence=1, usage_show_tokens=True)
    g_b = await _group(db, "B", user, profile=viab, precedence=2, usage_show_tokens=True)

    acc = await effective_access(db, user)
    # The direct values win overall ...
    assert acc.profile_id == direct.id and acc.usage == UsageBoxes(tokens=True, cost=True)
    # ... but the group-only values say what would apply without them.
    assert acc.group_profile_id == viaa.id and acc.group_profile_source.group_id == g_a.id
    assert acc.group_usage == UsageBoxes(tokens=True)
    assert _group_ids(acc.group_usage_sources["tokens"]) == {g_a.id, g_b.id}
    assert acc.group_usage_sources["cost"] == ()


@pytest.mark.asyncio
async def test_group_only_values_are_empty_without_groups(db):
    user = await make_user(db)
    user.usage_show_tokens = True
    await db.flush()
    acc = await effective_access(db, user)
    assert acc.group_profile_id is None and acc.group_profile_source is None
    assert acc.group_usage == NO_USAGE and not any(acc.group_usage_sources.values())


# ---------------------------------------------------------------------------
# Answer detail level: the user's own wins, else the group with the lowest precedence that
# has one, else none - through the resolver, the batch form and the per-request flags.
# ---------------------------------------------------------------------------


async def _every_form(db, user):
    """The level, its source and the groups-only level, from all three forms."""
    from backend.services.effective_access import effective_access_batch, effective_flags

    single = await effective_access(db, user)
    batch = (await effective_access_batch(db, [user]))[user.id]
    flags = await effective_flags(db, user)
    assert (batch.detail_level, batch.detail_level_source) == (
        single.detail_level,
        single.detail_level_source,
    )
    assert (batch.group_detail_level, batch.group_detail_level_source) == (
        single.group_detail_level,
        single.group_detail_level_source,
    )
    assert flags.detail_level == single.detail_level
    return single


@pytest.mark.asyncio
async def test_detail_level_unset_everywhere_is_none(db):
    user = await make_user(db)
    await _group(db, "NoLevel", user)
    acc = await _every_form(db, user)
    assert acc.detail_level is None and acc.detail_level_source is None
    assert acc.group_detail_level is None and acc.group_detail_level_source is None


@pytest.mark.asyncio
async def test_detail_level_direct_wins_over_groups(db):
    user = await make_user(db)
    user.detail_level = "technical"
    await db.flush()
    group = await _group(db, "G", user, precedence=1, detail_level="plain")
    acc = await _every_form(db, user)
    assert acc.detail_level == "technical" and acc.detail_level_source.kind == SourceKind.DIRECT
    # What the groups alone would give if the direct level were cleared.
    assert acc.group_detail_level == "plain"
    assert acc.group_detail_level_source.group_id == group.id


@pytest.mark.asyncio
async def test_detail_level_lowest_precedence_among_groups_with_a_level(db):
    user = await make_user(db)
    await _group(db, "NoLevelFirst", user, precedence=next(_precedence) - 5_000)
    g_low = await _group(db, "Low", user, precedence=2_000_000, detail_level="technical")
    g_top = await _group(db, "Top", user, precedence=1_500_000, detail_level="plain")
    # A group the user is not in, with the best precedence of all, never applies.
    await _group(db, "Out", precedence=1, detail_level="balanced")

    acc = await _every_form(db, user)
    assert acc.detail_level == "plain"
    assert acc.detail_level_source.kind == SourceKind.GROUP
    assert acc.detail_level_source.group_id == g_top.id and g_low.id != g_top.id
    assert acc.group_detail_level == "plain"


@pytest.mark.asyncio
async def test_detail_level_stops_with_the_membership(db):
    user = await make_user(db)
    group = await _group(db, "G", user, detail_level="balanced")
    assert (await _every_form(db, user)).detail_level == "balanced"
    await db.execute(sa.delete(GroupMember).where(GroupMember.group_id == group.id))
    assert (await _every_form(db, user)).detail_level is None


@pytest.mark.asyncio
async def test_detail_level_batch_excluding_a_group_is_what_deleting_it_leaves(db):
    from backend.services.effective_access import effective_access_batch

    user = await make_user(db)
    top = await _group(db, "Top", user, precedence=1_000_001, detail_level="plain")
    await _group(db, "Next", user, precedence=1_000_002, detail_level="technical")
    before = (await effective_access_batch(db, [user]))[user.id]
    after = (await effective_access_batch(db, [user], exclude_group_id=top.id))[user.id]
    assert (before.detail_level, after.detail_level) == ("plain", "technical")
