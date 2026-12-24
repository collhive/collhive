"""Groups through the Admin Control tools: the read tools (``list_groups``, ``get_group``,
``get_group_delete_preview``, ``list_group_member_candidates``, ``get_user_effective_access``)
and the mutating ones, each behind the confirm gate.

Calls ``run_admin_tool`` directly (no LLM loop) on a rolled-back transaction; the audit rows
the service would write are recorded rather than written (no real admin row needed).
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.actions import NavigateTo
from backend.admin_agent.tools.registry import get_admin_tool, list_admin_tools
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.groups import Group
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile
from backend.tests.fixtures.assistant_tools import AdminActions, Asked, run_tool
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_groups_api import _only_admins, _user
from backend.tests.integration.test_user_personas_service import make_model, make_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

READ_TOOLS = (
    "list_groups",
    "get_group",
    "get_group_delete_preview",
    "list_group_member_candidates",
    "get_user_effective_access",
)
WRITE_TOOLS = (
    "create_group",
    "rename_group",
    "delete_group",
    "add_group_members",
    "remove_group_members",
    "add_group_personas",
    "remove_group_personas",
    "set_group_security_profile",
    "reorder_groups",
    "set_group_debug",
    "set_group_detail_level",
    "set_group_usage_visibility",
    "set_group_members_are_admins",
)


@pytest_asyncio.fixture
async def db():
    from sqlalchemy.ext.asyncio import AsyncSession as _S

    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = _S(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


@pytest.fixture
def audit(monkeypatch) -> AdminActions:
    rec = AdminActions()
    monkeypatch.setattr("backend.services.groups.write_admin_action", rec)
    return rec


@pytest_asyncio.fixture
async def admin(db) -> User:
    return await _user(db, role="admin")


def _actor(admin):
    return make_actor(admin)


async def _group(admin, name: str | None = None) -> str:
    done = await run_tool(
        "create_group", {"name": name or f"G-{uuid.uuid4().hex[:8]}"}, _actor(admin), confirmed=True
    )
    assert done.status == "success", done.error
    return str(done.payload.id)


def test_registry_has_every_groups_tool_with_the_right_mutating_flag():
    registered = {t.name for t in list_admin_tools()}
    for name in READ_TOOLS:
        assert get_admin_tool(name).mutating is False, name
    for name in WRITE_TOOLS:
        assert get_admin_tool(name).mutating is True, name
    assert set(READ_TOOLS + WRITE_TOOLS) <= registered
    for name in READ_TOOLS + WRITE_TOOLS:
        assert get_admin_tool(name).description, name


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_and_get_group_report_settings_members_and_personas(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    model = await make_model(db)
    persona = await make_persona(db, model, name=f"Fin-{uuid.uuid4().hex[:6]}")
    profile = SecurityProfile(name=f"Prof-{uuid.uuid4().hex[:6]}")
    db.add(profile)
    await db.flush()
    gid = await _group(admin, "Finance team")
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await run_tool(
        "add_group_personas",
        {"group_id": gid, "persona_ids": [str(persona.id)]},
        actor,
        confirmed=True,
    )
    await run_tool(
        "set_group_security_profile",
        {"group_id": gid, "security_profile_id": str(profile.id)},
        actor,
        confirmed=True,
    )
    await run_tool(
        "set_group_debug", {"group_id": gid, "debug_enabled": True}, actor, confirmed=True
    )
    await run_tool(
        "set_group_usage_visibility",
        {"group_id": gid, "model": False, "tokens": True, "cost": False},
        actor,
        confirmed=True,
    )

    listed = await run_tool("list_groups", {}, actor)
    assert listed.status == "success"
    row = next(g for g in listed.data if g["id"] == gid)
    assert row["name"] == "Finance team"
    assert row["member_count"] == 1 and row["persona_count"] == 1
    assert row["security_profile_name"] == profile.name
    assert row["profile_precedence"] >= 1
    assert row["debug_enabled"] is True
    assert row["usage"] == {"model": False, "tokens": True, "cost": False}
    assert row["members_are_admins"] is False

    got = await run_tool("get_group", {"group_id": gid}, actor)
    assert got.status == "success"
    assert [m["user_id"] for m in got.data["members"]] == [str(member.id)]
    assert got.data["members"][0]["email"] == member.email
    assert [p["name"] for p in got.data["personas"]] == [persona.name]

    missing = await run_tool("get_group", {"group_id": str(uuid.uuid4())}, actor)
    assert missing.status == "error" and "not found" in missing.error.lower()


@pytest.mark.asyncio
async def test_delete_preview_and_member_candidates(db, admin, audit):
    actor = _actor(admin)
    inside, outside = await _user(db), await _user(db)
    model = await make_model(db)
    persona = await make_persona(db, model, name=f"Only-{uuid.uuid4().hex[:6]}")
    gid = await _group(admin)
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(inside.id)]}, actor, confirmed=True
    )
    await run_tool(
        "add_group_personas",
        {"group_id": gid, "persona_ids": [str(persona.id)]},
        actor,
        confirmed=True,
    )

    preview = await run_tool("get_group_delete_preview", {"group_id": gid}, actor)
    assert preview.status == "success"
    assert preview.data["member_count"] == 1
    assert preview.data["personas_lost"] == [
        {"persona_id": str(persona.id), "name": persona.name, "members_losing": 1}
    ]
    assert preview.data["would_leave_no_admin"] is False

    candidates = await run_tool("list_group_member_candidates", {"group_id": gid}, actor)
    ids = {c["user_id"] for c in candidates.data}
    assert str(outside.id) in ids and str(inside.id) not in ids
    narrowed = await run_tool(
        "list_group_member_candidates", {"group_id": gid, "search": outside.email}, actor
    )
    assert [c["user_id"] for c in narrowed.data] == [str(outside.id)]


@pytest.mark.asyncio
async def test_user_effective_access_reports_group_sources(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    model = await make_model(db)
    persona = await make_persona(db, model, name=f"Via-{uuid.uuid4().hex[:6]}")
    gid = await _group(admin, "Source group")
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await run_tool(
        "add_group_personas",
        {"group_id": gid, "persona_ids": [str(persona.id)]},
        actor,
        confirmed=True,
    )
    await run_tool(
        "set_group_debug", {"group_id": gid, "debug_enabled": True}, actor, confirmed=True
    )

    got = await run_tool("get_user_effective_access", {"user_id": str(member.id)}, actor)
    assert got.status == "success"
    access = got.data["effective_access"]
    assert [p["persona_id"] for p in access["personas"]] == [str(persona.id)]
    assert access["personas"][0]["sources"] == [
        {"kind": "group", "group_id": gid, "group_name": "Source group"}
    ]
    assert access["debug"] is True
    assert access["debug_sources"][0]["group_name"] == "Source group"
    assert access["is_admin"] is False

    unknown = await run_tool("get_user_effective_access", {"user_id": str(uuid.uuid4())}, actor)
    assert unknown.status == "error"


@pytest.mark.asyncio
async def test_list_users_still_carries_no_effective_access(db, admin):
    listed = await run_tool("list_users", {"limit": 5}, _actor(admin))
    assert listed.status == "success"
    assert all("effective_access" not in u for u in listed.data["items"])


# ---------------------------------------------------------------------------
# Mutating tools: the confirm gate and one audit row per change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_write_tool_runs_only_when_confirmed(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    model = await make_model(db)
    persona = await make_persona(db, model)
    profile = SecurityProfile(name=f"P-{uuid.uuid4().hex[:6]}")
    db.add(profile)
    await db.flush()
    gid = await _group(admin)
    other = await _group(admin)
    audit.calls.clear()

    calls = {
        "create_group": {"name": "Never made"},
        "rename_group": {"group_id": gid, "name": "Never renamed"},
        "delete_group": {"group_id": gid},
        "add_group_members": {"group_id": gid, "user_ids": [str(member.id)]},
        "remove_group_members": {"group_id": gid, "user_ids": [str(member.id)]},
        "add_group_personas": {"group_id": gid, "persona_ids": [str(persona.id)]},
        "remove_group_personas": {"group_id": gid, "persona_ids": [str(persona.id)]},
        "set_group_security_profile": {"group_id": gid, "security_profile_id": str(profile.id)},
        "reorder_groups": {"group_ids": [other, gid]},
        "set_group_debug": {"group_id": gid, "debug_enabled": True},
        "set_group_detail_level": {"group_id": gid, "detail_level": "plain"},
        "set_group_usage_visibility": {
            "group_id": gid,
            "model": True,
            "tokens": True,
            "cost": True,
        },
        "set_group_members_are_admins": {"group_id": gid, "members_are_admins": True},
    }
    assert set(calls) == set(WRITE_TOOLS)
    for name, args in calls.items():
        blocked = await run_tool(name, args, actor, confirmed=False)
        assert blocked.status == "confirm_required", name
        # A decline, and a timeout (which the transport reports as a decline), never run it.
        declined = Asked(answer=False)
        refused = await run_tool(name, args, actor, confirm_cb=declined)
        assert refused.status == "declined", name
        assert declined.tools == [name]
    assert audit.calls == []
    names = await run_tool("list_groups", {}, actor)
    assert {g["id"] for g in names.data} == {gid, other}
    after = await run_tool("get_group", {"group_id": gid}, actor)
    assert after.data["members"] == [] and after.data["debug_enabled"] is False


@pytest.mark.asyncio
async def test_confirmed_calls_change_state_with_one_audit_row_each(db, admin, audit):
    actor = _actor(admin)
    member1, member2 = await _user(db), await _user(db)
    model = await make_model(db)
    persona = await make_persona(db, model)
    profile = SecurityProfile(name=f"P-{uuid.uuid4().hex[:6]}")
    db.add(profile)
    await db.flush()

    gid = await _group(admin, "Alpha")
    other = await _group(admin, "Beta")
    renamed = await run_tool(
        "rename_group", {"group_id": gid, "name": "Alpha 2"}, actor, confirmed=True
    )
    assert renamed.status == "success" and renamed.payload.name == "Alpha 2"
    both = [str(member1.id), str(member2.id)]
    added = await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": both}, actor, confirmed=True
    )
    assert added.status == "success" and len(added.payload.changed) == 2
    removed = await run_tool(
        "remove_group_members", {"group_id": gid, "user_ids": [both[1]]}, actor, confirmed=True
    )
    assert [str(i) for i in removed.payload.changed] == [both[1]]
    await run_tool(
        "add_group_personas",
        {"group_id": gid, "persona_ids": [str(persona.id)]},
        actor,
        confirmed=True,
    )
    await run_tool(
        "remove_group_personas",
        {"group_id": gid, "persona_ids": [str(persona.id)]},
        actor,
        confirmed=True,
    )
    await run_tool(
        "set_group_security_profile",
        {"group_id": gid, "security_profile_id": str(profile.id)},
        actor,
        confirmed=True,
    )
    reordered = await run_tool("reorder_groups", {"group_ids": [other, gid]}, actor, confirmed=True)
    assert [g["id"] for g in reordered.data] == [other, gid]
    await run_tool(
        "set_group_debug", {"group_id": gid, "debug_enabled": True}, actor, confirmed=True
    )
    await run_tool(
        "set_group_usage_visibility",
        {"group_id": gid, "model": True, "tokens": False, "cost": True},
        actor,
        confirmed=True,
    )
    leveled = await run_tool(
        "set_group_detail_level",
        {"group_id": gid, "detail_level": "technical"},
        actor,
        confirmed=True,
    )
    assert leveled.status == "success" and leveled.payload.detail_level == "technical"
    flagged = await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirmed=True,
    )
    assert flagged.payload.members_are_admins is True
    deleted = await run_tool("delete_group", {"group_id": other}, actor, confirmed=True)
    assert deleted.status == "success" and deleted.payload.name == "Beta"

    T = AdminActionType
    expected = {
        T.GROUP_CREATED: 2,
        T.GROUP_RENAMED: 1,
        T.GROUP_MEMBER_ADDED: 1,  # one bulk call, one row
        T.GROUP_MEMBER_REMOVED: 1,
        T.GROUP_PERSONA_CONNECTED: 1,
        T.GROUP_PERSONA_DISCONNECTED: 1,
        T.GROUP_SECURITY_PROFILE_CHANGED: 1,
        T.GROUP_PRECEDENCE_CHANGED: 1,
        T.GROUP_DEBUG_ENABLED_CHANGED: 1,
        T.GROUP_USAGE_VISIBILITY_CHANGED: 1,
        T.GROUP_DETAIL_LEVEL_CHANGED: 1,
        T.GROUP_ADMIN_FLAG_CHANGED: 1,
        T.GROUP_DELETED: 1,
    }
    for action, count in expected.items():
        assert len(audit.of(action)) == count, action
    assert len(audit.calls) == sum(expected.values())
    assert audit.of(T.GROUP_MEMBER_ADDED)[0]["group_id"] == gid


@pytest.mark.asyncio
async def test_a_name_conflict_and_blank_name_are_clear_tool_errors(db, admin, audit):
    actor = _actor(admin)
    await _group(admin, "Taken")
    dup = await run_tool("create_group", {"name": "taken"}, actor, confirmed=True)
    assert dup.status == "error" and "already exists" in dup.error
    blank = await run_tool("create_group", {"name": "  "}, actor, confirmed=True)
    assert blank.status == "error" and "blank" in blank.error
    gid = await _group(admin, "Other")
    clash = await run_tool(
        "rename_group", {"group_id": gid, "name": "TAKEN"}, actor, confirmed=True
    )
    assert clash.status == "error" and "already exists" in clash.error
    reorder = await run_tool("reorder_groups", {"group_ids": [gid]}, actor, confirmed=True)
    assert reorder.status == "error" and "every group" in reorder.error


@pytest.mark.asyncio
async def test_last_admin_guard_refusals_surface_as_tool_errors(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    gid = await _group(admin)
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirmed=True,
    )
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await _only_admins(db, member)  # the group is the only way in
    audit.calls.clear()

    for name, args in {
        "remove_group_members": {"group_id": gid, "user_ids": [str(member.id)]},
        "set_group_members_are_admins": {"group_id": gid, "members_are_admins": False},
        "delete_group": {"group_id": gid},
    }.items():
        result = await run_tool(name, args, actor, confirmed=True)
        assert result.status == "error", name
        assert "no active admin" in result.error, name
    assert audit.calls == []
    still = await run_tool("get_group", {"group_id": gid}, actor)
    assert still.data["members_are_admins"] is True and len(still.data["members"]) == 1


@pytest.mark.asyncio
async def test_an_unknown_persona_or_profile_is_not_found(db, admin, audit):
    actor = _actor(admin)
    gid = await _group(admin)
    persona = await run_tool(
        "add_group_personas",
        {"group_id": gid, "persona_ids": [str(uuid.uuid4())]},
        actor,
        confirmed=True,
    )
    assert persona.status == "error" and "not found" in persona.error.lower()
    profile = await run_tool(
        "set_group_security_profile",
        {"group_id": gid, "security_profile_id": str(uuid.uuid4())},
        actor,
        confirmed=True,
    )
    assert profile.status == "error" and "not found" in profile.error.lower()


# ---------------------------------------------------------------------------
# Confirm cards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_are_admins_card_warns_with_the_member_count_only_when_turning_on(
    db, admin, audit
):
    actor = _actor(admin)
    users = [await _user(db) for _ in range(3)]
    users[2].active = False
    await db.flush()
    gid = await _group(admin, "Ops")
    await run_tool(
        "add_group_members",
        {"group_id": gid, "user_ids": [str(u.id) for u in users]},
        actor,
        confirmed=True,
    )

    on = Asked()
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirm_cb=on,
    )
    card = on.cards[0]
    warning = " ".join(card.notes)
    assert "WARNING" in warning and "3 members" in warning and "2 active" in warning
    assert ["Members", "3 (2 active)"] in card.rows

    off = Asked()
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": False},
        actor,
        confirm_cb=off,
    )
    card = off.cards[0]
    assert "WARNING" not in " ".join(card.notes)
    assert ["Members are admins", "on → off"] in card.rows

    # Already on: the card says nothing changes rather than warning again.
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirmed=True,
    )
    again = Asked(answer=False)
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirm_cb=again,
    )
    assert "Already on" in " ".join(again.cards[0].notes)
    assert "WARNING" not in " ".join(again.cards[0].notes)


@pytest.mark.asyncio
async def test_delete_card_shows_the_delete_preview(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    model = await make_model(db)
    persona = await make_persona(db, model, name="Sole persona")
    gid = await _group(admin, "Doomed")
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await run_tool(
        "add_group_personas",
        {"group_id": gid, "persona_ids": [str(persona.id)]},
        actor,
        confirmed=True,
    )
    await run_tool(
        "set_group_debug", {"group_id": gid, "debug_enabled": True}, actor, confirmed=True
    )

    asked = Asked(answer=False)
    declined = await run_tool("delete_group", {"group_id": gid}, actor, confirm_cb=asked)
    assert declined.status == "declined"
    card = asked.cards[0]
    assert ["Group", "Doomed"] in card.rows
    assert ["Members", "1"] in card.rows
    assert ["Persona Sole persona", "1 member lose it"] in card.rows
    assert ["DEBUG", "1 member lose it"] in card.rows
    assert (await db.get(Group, uuid.UUID(gid))) is not None

    missing = await run_tool(
        "delete_group", {"group_id": str(uuid.uuid4())}, actor, confirm_cb=Asked()
    )
    assert missing.status == "error"


@pytest.mark.asyncio
async def test_delete_card_says_when_the_delete_would_be_refused(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    gid = await _group(admin)
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirmed=True,
    )
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await _only_admins(db, member)
    asked = Asked(answer=False)
    await run_tool("delete_group", {"group_id": gid}, actor, confirm_cb=asked)
    assert "REFUSED" in " ".join(asked.cards[0].notes)
    assert await db.get(Group, uuid.UUID(gid)) is not None


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_changed_group_opens_its_editor_and_delete_opens_the_list(db, admin, audit):
    actor = _actor(admin)
    created = await run_tool("create_group", {"name": "Nav"}, actor, confirmed=True)
    gid = str(created.payload.id)
    assert created.actions == [NavigateTo(route=f"/admin/groups?group={gid}")]

    member = await _user(db)
    added = await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    assert added.actions == [NavigateTo(route=f"/admin/groups?group={gid}")]

    deleted = await run_tool("delete_group", {"group_id": gid}, actor, confirmed=True)
    assert deleted.actions == [NavigateTo(route="/admin/groups")]


@pytest.mark.asyncio
async def test_navigate_opens_the_groups_page_and_one_group(db, admin):
    actor = _actor(admin)
    page = await run_tool("navigate", {"page": "groups"}, actor)
    assert page.actions == [NavigateTo(route="/admin/groups")]
    gid = str(uuid.uuid4())
    one = await run_tool("navigate", {"page": "groups", "group_id": gid}, actor)
    assert one.actions == [NavigateTo(route=f"/admin/groups?group={gid}")]
    wrong = await run_tool("navigate", {"page": "users", "group_id": gid}, actor)
    assert wrong.status == "error" and "group_id" in wrong.error


# ---------------------------------------------------------------------------
# Own-admin-loss guard and the acting admin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_own_admin_loss_is_refused_through_each_tool_and_the_card_says_so(db, admin, audit):
    """An actor who is an admin only through a members-are-admins group, with another admin
    present, cannot take their own admin rights away - by any of the three changes."""
    boss = await _user(db)  # role 'user': admin only through the group
    gid = await _group(admin)
    setup = _actor(admin)
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        setup,
        confirmed=True,
    )
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(boss.id)]}, setup, confirmed=True
    )
    me = make_actor(boss, is_admin=True)
    audit.calls.clear()

    for name, args in {
        "remove_group_members": {"group_id": gid, "user_ids": [str(boss.id)]},
        "set_group_members_are_admins": {"group_id": gid, "members_are_admins": False},
        "delete_group": {"group_id": gid},
    }.items():
        refused = await run_tool(name, args, me, confirmed=True)
        assert refused.status == "error", name
        assert "your own admin rights" in refused.error, name
    assert audit.calls == []
    still = await run_tool("get_group", {"group_id": gid}, me)
    assert still.data["members_are_admins"] is True
    assert str(boss.id) in {m["user_id"] for m in still.data["members"]}

    # The cards say so before the admin is asked.
    for name, args in {
        "set_group_members_are_admins": {"group_id": gid, "members_are_admins": False},
        "delete_group": {"group_id": gid},
    }.items():
        asked = Asked(answer=False)
        await run_tool(name, args, me, confirm_cb=asked)
        assert "your own admin rights" in " ".join(asked.cards[0].notes), name


@pytest.mark.asyncio
async def test_unmark_card_predicts_the_last_admin_refusal(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    gid = await _group(admin)
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": True},
        actor,
        confirmed=True,
    )
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await _only_admins(db, member)
    asked = Asked(answer=False)
    await run_tool(
        "set_group_members_are_admins",
        {"group_id": gid, "members_are_admins": False},
        actor,
        confirm_cb=asked,
    )
    assert "no active admin" in " ".join(asked.cards[0].notes)


@pytest.mark.asyncio
async def test_the_service_receives_the_confirming_admin_as_the_actor(db, admin, audit):
    done = await run_tool("create_group", {"name": "Who did it"}, _actor(admin), confirmed=True)
    assert done.status == "success"
    assert [c["admin_user_id"] for c in audit.calls] == [admin.id]


@pytest.mark.asyncio
async def test_set_group_detail_level_rejects_a_bad_level_and_clears_with_null(db, admin, audit):
    actor = _actor(admin)
    gid = await _group(admin)
    audit.calls.clear()
    bad = await run_tool(
        "set_group_detail_level", {"group_id": gid, "detail_level": "expert"}, actor, confirmed=True
    )
    assert bad.status == "error"
    await run_tool(
        "set_group_detail_level",
        {"group_id": gid, "detail_level": "balanced"},
        actor,
        confirmed=True,
    )
    cleared = await run_tool(
        "set_group_detail_level", {"group_id": gid, "detail_level": None}, actor, confirmed=True
    )
    assert cleared.status == "success" and cleared.payload.detail_level is None
    assert len(audit.of(AdminActionType.GROUP_DETAIL_LEVEL_CHANGED)) == 2


@pytest.mark.asyncio
async def test_delete_card_shows_the_members_whose_detail_level_changes(db, admin, audit):
    actor = _actor(admin)
    member = await _user(db)
    gid = await _group(admin, "Leveled")
    await run_tool(
        "add_group_members", {"group_id": gid, "user_ids": [str(member.id)]}, actor, confirmed=True
    )
    await run_tool(
        "set_group_detail_level", {"group_id": gid, "detail_level": "plain"}, actor, confirmed=True
    )
    asked = Asked(answer=False)
    await run_tool("delete_group", {"group_id": gid}, actor, confirm_cb=asked)
    assert ["Answer detail level", "changes for 1 member"] in asked.cards[0].rows
