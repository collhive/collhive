"""The admin groups API: ``/api/admin/groups`` and the effective access
the admin Users list/detail carry.

Transactional tests (HTTP through the app, one rolled-back transaction). Audit rows and the
concurrent last-admin guard need committed data and live in ``test_groups_audit_and_guard.py``.
"""

import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC, AuthSource
from backend.db.models.groups import Group, GroupMember, GroupPersona
from backend.db.models.identity import User
from backend.db.models.personas import UserPersona
from backend.db.models.security_profiles import SecurityProfile
from backend.main import create_app
from backend.services.effective_access import effective_access, effective_access_batch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import (
    make_model,
    make_persona,
)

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


async def _user(db, *, role="user", active=True, bootstrap=False, password=True) -> User:
    """A local-account user; with a password they can sign in under the default ``local``."""
    uid = uuid.uuid4()
    user = User(
        email=f"u-{uid}@test.local",
        display_name=f"User {uid}",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=active,
        is_bootstrap_admin=bootstrap,
        password_hash="argon2-fake-hash" if password else None,
    )
    db.add(user)
    await db.flush()
    return user


async def _only_admins(db, *keep: User) -> None:
    """Deactivate every other user, so ``keep`` are the only active admins."""
    await db.execute(sa.update(User).values(active=False))
    for u in keep:
        await db.execute(sa.update(User).where(User.id == u.id).values(active=True))
    await db.flush()


def _app(actor_user: User, *, as_admin: bool | None = True):
    app = create_app()

    async def _override():
        return make_actor(actor_user, is_admin=as_admin)

    app.dependency_overrides[get_current_user] = _override
    if as_admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest_asyncio.fixture
async def admin(db) -> User:
    return await _user(db, role="admin")


@pytest_asyncio.fixture
async def client(db, admin):
    async with _client(_app(admin)) as c:
        yield c


async def _create(client, name: str) -> dict:
    resp = await client.post("/api/admin/groups", json={"name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()


TOKENS = {"model": False, "tokens": True, "cost": False}
TOKENS_AND_COST = {"model": False, "tokens": True, "cost": True}
NO_BOXES = {"model": False, "tokens": False, "cost": False}


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_get_rename_list_delete_round_trip(client):
    made = await _create(client, "  Finance  ")
    assert made["name"] == "Finance"  # trimmed
    assert made["member_count"] == 0 and made["persona_count"] == 0
    assert made["debug_enabled"] is False
    assert made["usage"] == NO_BOXES
    assert made["members_are_admins"] is False
    assert made["security_profile_id"] is None
    assert made["members"] == [] and made["personas"] == []
    gid = made["id"]

    got = (await client.get(f"/api/admin/groups/{gid}")).json()
    assert got == made

    renamed = await client.patch(f"/api/admin/groups/{gid}", json={"name": "Finance team"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Finance team"

    listed = (await client.get("/api/admin/groups")).json()
    assert [g["id"] for g in listed if g["id"] == gid] == [gid]
    assert "members" not in listed[0]  # list rows carry counts, not the members

    deleted = await client.delete(f"/api/admin/groups/{gid}")
    assert deleted.status_code == 200
    assert deleted.json()["member_count"] == 0
    assert (await client.get(f"/api/admin/groups/{gid}")).status_code == 404


@pytest.mark.asyncio
async def test_list_has_counts_settings_and_precedence_order(db, client):
    first = await _create(client, "Alpha")
    second = await _create(client, "Beta")
    assert second["profile_precedence"] > first["profile_precedence"]
    profile = SecurityProfile(name=f"p-{uuid.uuid4()}")
    db.add(profile)
    await db.flush()
    persona = await make_persona(db, await make_model(db))
    member = await _user(db)
    await client.post(
        f"/api/admin/groups/{first['id']}/members", json={"user_ids": [str(member.id)]}
    )
    await client.post(
        f"/api/admin/groups/{first['id']}/personas", json={"persona_ids": [str(persona.id)]}
    )
    await client.put(
        f"/api/admin/groups/{first['id']}/security-profile",
        json={"security_profile_id": str(profile.id)},
    )
    await client.patch(f"/api/admin/groups/{first['id']}/debug", json={"debug_enabled": True})
    await client.patch(
        f"/api/admin/groups/{first['id']}/usage-visibility",
        json=TOKENS_AND_COST,
    )
    rows = [g for g in (await client.get("/api/admin/groups")).json() if g["id"] == first["id"]]
    (row,) = rows
    assert row["member_count"] == 1 and row["persona_count"] == 1
    assert row["security_profile_name"] == profile.name
    assert row["debug_enabled"] is True and row["usage"] == TOKENS_AND_COST
    ids = [g["id"] for g in (await client.get("/api/admin/groups")).json()]
    assert ids.index(first["id"]) < ids.index(second["id"])


@pytest.mark.asyncio
async def test_name_clash_is_409_naming_the_existing_group_case_insensitively(client):
    first = await _create(client, "Finance")
    clash = await client.post("/api/admin/groups", json={"name": "fINANCE "})
    assert clash.status_code == 409
    assert "Finance" in clash.json()["detail"]
    other = await _create(client, "Legal")
    renamed = await client.patch(f"/api/admin/groups/{other['id']}", json={"name": "FINANCE"})
    assert renamed.status_code == 409
    assert "Finance" in renamed.json()["detail"]
    # A group may change only its own letter case.
    own = await client.patch(f"/api/admin/groups/{first['id']}", json={"name": "FINANCE"})
    assert own.status_code == 200 and own.json()["name"] == "FINANCE"


@pytest.mark.asyncio
async def test_blank_name_is_422(client):
    assert (await client.post("/api/admin/groups", json={"name": "   "})).status_code == 422
    made = await _create(client, "Ops")
    assert (
        await client.patch(f"/api/admin/groups/{made['id']}", json={"name": ""})
    ).status_code == 422


@pytest.mark.asyncio
async def test_unknown_group_is_404_on_every_route(client):
    gid = uuid.uuid4()
    other = uuid.uuid4()
    base = f"/api/admin/groups/{gid}"
    calls = [
        ("get", base, None),
        ("patch", base, {"name": "x"}),
        ("delete", base, None),
        ("get", f"{base}/delete-preview", None),
        ("get", f"{base}/member-candidates", None),
        ("post", f"{base}/members", {"user_ids": [str(other)]}),
        ("post", f"{base}/members/remove", {"user_ids": [str(other)]}),
        ("delete", f"{base}/members/{other}", None),
        ("post", f"{base}/personas", {"persona_ids": [str(other)]}),
        ("post", f"{base}/personas/remove", {"persona_ids": [str(other)]}),
        ("delete", f"{base}/personas/{other}", None),
        ("put", f"{base}/security-profile", {"security_profile_id": None}),
        ("patch", f"{base}/debug", {"debug_enabled": True}),
        ("patch", f"{base}/usage-visibility", TOKENS),
        ("patch", f"{base}/admin-flag", {"members_are_admins": True}),
    ]
    for method, url, body in calls:
        resp = await client.request(method, url, json=body)
        assert resp.status_code == 404, (method, url, resp.text)


@pytest.mark.asyncio
async def test_non_admin_is_403(db):
    plain = await _user(db)
    group = Group(name="g-403", profile_precedence=9_000_001)
    db.add(group)
    await db.flush()
    async with _client(_app(plain, as_admin=False)) as c:
        assert (await c.get("/api/admin/groups")).status_code == 403
        assert (await c.post("/api/admin/groups", json={"name": "x"})).status_code == 403
        assert (await c.delete(f"/api/admin/groups/{group.id}")).status_code == 403
        assert (
            await c.put("/api/admin/groups/precedence", json={"group_ids": []})
        ).status_code == 403
        assert (await c.get(f"/api/admin/groups/{group.id}/delete-preview")).status_code == 403


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_and_remove_members_many_and_idempotent(db, client):
    group = await _create(client, "Team")
    a, b, c = await _user(db), await _user(db), await _user(db, active=False)
    url = f"/api/admin/groups/{group['id']}/members"
    added = await client.post(url, json={"user_ids": [str(a.id), str(b.id), str(c.id), str(a.id)]})
    assert added.status_code == 200
    assert sorted(added.json()["changed"]) == sorted(str(u.id) for u in (a, b, c))
    members = {m["user_id"]: m for m in added.json()["group"]["members"]}
    assert set(members) == {str(a.id), str(b.id), str(c.id)}
    # A deactivated user may be added, and is shown inactive.
    assert members[str(c.id)]["active"] is False and members[str(a.id)]["active"] is True
    assert added.json()["group"]["member_count"] == 3

    again = await client.post(url, json={"user_ids": [str(a.id)]})
    assert again.status_code == 200 and again.json()["changed"] == []

    gone = await client.delete(f"{url}/{a.id}")
    assert gone.status_code == 200 and gone.json()["changed"] == [str(a.id)]
    assert (await client.delete(f"{url}/{a.id}")).status_code == 404  # not a member any more

    bulk = await client.post(f"{url}/remove", json={"user_ids": [str(b.id), str(a.id)]})
    assert bulk.status_code == 200
    assert bulk.json()["changed"] == [str(b.id)]  # a was no member: skipped
    assert bulk.json()["group"]["member_count"] == 1


@pytest.mark.asyncio
async def test_adding_an_unknown_user_is_404_and_changes_nothing(db, client):
    group = await _create(client, "Team")
    real = await _user(db)
    resp = await client.post(
        f"/api/admin/groups/{group['id']}/members",
        json={"user_ids": [str(real.id), str(uuid.uuid4())]},
    )
    assert resp.status_code == 404
    assert (await client.get(f"/api/admin/groups/{group['id']}")).json()["member_count"] == 0


@pytest.mark.parametrize("bypass", ["true", "false"])
@pytest.mark.asyncio
async def test_dev_bypass_seed_user_is_refused_422_and_never_a_candidate(
    db, client, monkeypatch, bypass
):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, bypass)
    seed = await _user(db, role="admin")
    seed.sso_subject = "dev:bypass"
    await db.flush()
    real = await _user(db)
    group = await _create(client, "Team")
    base = f"/api/admin/groups/{group['id']}"

    refused = await client.post(f"{base}/members", json={"user_ids": [str(real.id), str(seed.id)]})
    assert refused.status_code == 422
    assert "seed user" in refused.json()["detail"]
    assert (await client.get(base)).json()["member_count"] == 0  # nothing was added

    candidates = (await client.get(f"{base}/member-candidates?limit=200")).json()
    ids = {c["user_id"] for c in candidates}
    assert str(real.id) in ids and str(seed.id) not in ids


@pytest.mark.asyncio
async def test_member_candidates_exclude_members_and_search(db, client):
    group = await _create(client, "Team")
    member = await _user(db)
    other = await _user(db, active=False)
    base = f"/api/admin/groups/{group['id']}"
    await client.post(f"{base}/members", json={"user_ids": [str(member.id)]})
    found = (await client.get(f"{base}/member-candidates", params={"search": other.email})).json()
    assert [c["user_id"] for c in found] == [str(other.id)]
    assert found[0]["active"] is False  # deactivated users are offered: they may be added
    everyone = (await client.get(f"{base}/member-candidates", params={"limit": 200})).json()
    assert str(member.id) not in {c["user_id"] for c in everyone}


# ---------------------------------------------------------------------------
# Personas and settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personas_add_remove_and_404s(db, client):
    group = await _create(client, "Team")
    model = await make_model(db)
    p1 = await make_persona(db, model, name=f"Finance {uuid.uuid4()}")
    p2 = await make_persona(db, model, name=f"Ops {uuid.uuid4()}")
    base = f"/api/admin/groups/{group['id']}/personas"
    added = await client.post(base, json={"persona_ids": [str(p1.id), str(p2.id)]})
    assert added.status_code == 200
    assert sorted(added.json()["changed"]) == sorted([str(p1.id), str(p2.id)])
    assert {p["persona_id"] for p in added.json()["group"]["personas"]} == {str(p1.id), str(p2.id)}
    again = await client.post(base, json={"persona_ids": [str(p1.id)]})
    assert again.json()["changed"] == []
    assert (await client.post(base, json={"persona_ids": [str(uuid.uuid4())]})).status_code == 404

    gone = await client.delete(f"{base}/{p1.id}")
    assert gone.status_code == 200 and gone.json()["group"]["persona_count"] == 1
    assert (await client.delete(f"{base}/{p1.id}")).status_code == 404
    bulk = await client.post(f"{base}/remove", json={"persona_ids": [str(p1.id), str(p2.id)]})
    assert bulk.json()["changed"] == [str(p2.id)]


@pytest.mark.asyncio
async def test_security_profile_set_clear_unknown(db, client):
    group = await _create(client, "Team")
    profile = SecurityProfile(name=f"p-{uuid.uuid4()}")
    db.add(profile)
    await db.flush()
    url = f"/api/admin/groups/{group['id']}/security-profile"
    set_ = await client.put(url, json={"security_profile_id": str(profile.id)})
    assert set_.status_code == 200
    assert set_.json()["security_profile_id"] == str(profile.id)
    assert set_.json()["security_profile_name"] == profile.name
    assert (
        await client.put(url, json={"security_profile_id": str(uuid.uuid4())})
    ).status_code == 404
    cleared = await client.put(url, json={"security_profile_id": None})
    assert cleared.json()["security_profile_id"] is None


@pytest.mark.asyncio
async def test_debug_usage_and_admin_flag_settings(db, client):
    group = await _create(client, "Team")
    base = f"/api/admin/groups/{group['id']}"
    assert (await client.patch(f"{base}/debug", json={"debug_enabled": True})).json()[
        "debug_enabled"
    ] is True
    for boxes in (
        TOKENS,
        TOKENS_AND_COST,
        {"model": True, "tokens": False, "cost": True},  # Cost without Tokens is valid
        {"model": True, "tokens": False, "cost": False},
        NO_BOXES,
    ):
        got = await client.patch(f"{base}/usage-visibility", json=boxes)
        assert got.json()["usage"] == boxes
        assert (await client.get(base)).json()["usage"] == boxes
    for bad in (
        {"usage_visibility": "tokens"},
        {"model": True},
        {"model": 1, "tokens": "x", "cost": 2},
    ):
        assert (await client.patch(f"{base}/usage-visibility", json=bad)).status_code == 422
    assert (await client.patch(f"{base}/admin-flag", json={"members_are_admins": True})).json()[
        "members_are_admins"
    ] is True


# ---------------------------------------------------------------------------
# Precedence
# ---------------------------------------------------------------------------


async def _order(client) -> list[str]:
    return [g["id"] for g in (await client.get("/api/admin/groups")).json()]


@pytest.mark.asyncio
async def test_reorder_swaps_and_reverses_in_one_transaction(client):
    # Other tests' groups do not exist in this transaction, but the platform may seed some;
    # the order is over every group.
    existing = await _order(client)
    ids = [(await _create(client, f"G{i}"))["id"] for i in range(3)]
    full = [*existing, *ids]
    assert await _order(client) == full

    swapped = [*full[:-2], full[-1], full[-2]]  # swap the last two (a swap needs the deferral)
    resp = await client.put("/api/admin/groups/precedence", json={"group_ids": swapped})
    assert resp.status_code == 200, resp.text
    assert [g["id"] for g in resp.json()] == swapped
    assert [g["profile_precedence"] for g in resp.json()] == list(range(1, len(swapped) + 1))
    assert await _order(client) == swapped

    reversed_ = list(reversed(swapped))
    assert (
        await client.put("/api/admin/groups/precedence", json={"group_ids": reversed_})
    ).status_code == 200
    assert await _order(client) == reversed_
    # A group created afterwards goes last.
    new = await _create(client, "Last")
    assert (await _order(client))[-1] == new["id"]


@pytest.mark.asyncio
async def test_reorder_must_list_every_group_once(client):
    ids = [(await _create(client, f"R{i}"))["id"] for i in range(2)]
    full = await _order(client)
    missing = await client.put("/api/admin/groups/precedence", json={"group_ids": full[:-1]})
    assert missing.status_code == 422
    dup = await client.put("/api/admin/groups/precedence", json={"group_ids": [*full, full[0]]})
    assert dup.status_code == 422
    unknown = await client.put(
        "/api/admin/groups/precedence", json={"group_ids": [*full[:-1], str(uuid.uuid4())]}
    )
    assert unknown.status_code == 422
    assert await _order(client) == full  # nothing changed
    assert ids  # (created above)


# ---------------------------------------------------------------------------
# The last-admin guard
# ---------------------------------------------------------------------------


async def _admin_group(db, client, *members: User) -> str:
    group = await _create(client, f"Admins {uuid.uuid4().hex[:8]}")
    base = f"/api/admin/groups/{group['id']}"
    await client.patch(f"{base}/admin-flag", json={"members_are_admins": True})
    if members:
        resp = await client.post(f"{base}/members", json={"user_ids": [str(m.id) for m in members]})
        assert resp.status_code == 200
    return group["id"]


@pytest.mark.asyncio
async def test_guard_refuses_each_of_the_three_changes_when_it_would_leave_no_admin(db, client):
    member = await _user(db)
    gid = await _admin_group(db, client, member)
    # The acting admin (a direct admin) is deactivated, so the member is the only way in.
    await _only_admins(db, member)
    base = f"/api/admin/groups/{gid}"

    removed = await client.delete(f"{base}/members/{member.id}")
    assert removed.status_code == 409 and "no active admin" in removed.json()["detail"]
    bulk = await client.post(f"{base}/members/remove", json={"user_ids": [str(member.id)]})
    assert bulk.status_code == 409
    unmarked = await client.patch(f"{base}/admin-flag", json={"members_are_admins": False})
    assert unmarked.status_code == 409
    deleted = await client.delete(base)
    assert deleted.status_code == 409
    preview = (await client.get(f"{base}/delete-preview")).json()
    assert preview["would_leave_no_admin"] is True

    # Nothing changed.
    still = (await client.get(base)).json()
    assert still["members_are_admins"] is True and still["member_count"] == 1


@pytest.mark.asyncio
async def test_guard_judges_a_bulk_removal_as_a_whole(db, client):
    a, b = await _user(db), await _user(db)
    gid = await _admin_group(db, client, a, b)
    await _only_admins(db, a, b)
    base = f"/api/admin/groups/{gid}"
    # Each alone would leave the other; both together leave nobody.
    assert (
        await client.post(f"{base}/members/remove", json={"user_ids": [str(a.id), str(b.id)]})
    ).status_code == 409
    one = await client.post(f"{base}/members/remove", json={"user_ids": [str(a.id)]})
    assert one.status_code == 200


@pytest.mark.asyncio
async def test_guard_allows_the_three_changes_when_another_admin_exists(db, client):
    member = await _user(db)
    gid = await _admin_group(db, client, member)
    direct = await _user(db, role="admin")
    await _only_admins(db, member, direct)
    base = f"/api/admin/groups/{gid}"
    assert (await client.get(f"{base}/delete-preview")).json()["would_leave_no_admin"] is False
    assert (await client.delete(f"{base}/members/{member.id}")).status_code == 200
    await client.post(f"{base}/members", json={"user_ids": [str(member.id)]})
    assert (
        await client.patch(f"{base}/admin-flag", json={"members_are_admins": False})
    ).status_code == 200
    assert (await client.delete(base)).status_code == 200


@pytest.mark.asyncio
async def test_guard_allows_when_another_admin_group_remains(db, client):
    a, b = await _user(db), await _user(db)
    first = await _admin_group(db, client, a)
    await _admin_group(db, client, b)
    await _only_admins(db, a, b)
    assert (await client.delete(f"/api/admin/groups/{first}")).status_code == 200


@pytest.mark.asyncio
async def test_guard_does_not_blame_a_platform_already_at_zero(db, client):
    gone = await _user(db, active=False)
    gid = await _admin_group(db, client, gone)
    await _only_admins(db)  # nobody active
    assert (await client.delete(f"/api/admin/groups/{gid}/members/{gone.id}")).status_code == 200


@pytest.mark.asyncio
async def test_bootstrap_admin_is_never_demoted_by_a_group_change(db, client):
    boot = await _user(db, role="admin", bootstrap=True)
    gid = await _admin_group(db, client, boot)
    await _only_admins(db, boot)
    base = f"/api/admin/groups/{gid}"
    # Their direct role keeps them an admin, so every group change is allowed ...
    assert (await client.delete(f"{base}/members/{boot.id}")).status_code == 200
    assert (
        await client.patch(f"{base}/admin-flag", json={"members_are_admins": False})
    ).status_code == 200
    assert (await client.delete(base)).status_code == 200
    # ... and none of them touched the role.
    assert (await db.get(User, boot.id)).role == "admin"


# ---------------------------------------------------------------------------
# Delete preview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_preview_counts_what_members_would_lose(db, client):
    model = await make_model(db)
    only_here = await make_persona(db, model, name=f"OnlyHere {uuid.uuid4()}")
    elsewhere = await make_persona(db, model, name=f"Elsewhere {uuid.uuid4()}")
    profile = SecurityProfile(name=f"p-{uuid.uuid4()}")
    db.add(profile)
    await db.flush()
    u1, u2, u3 = await _user(db), await _user(db), await _user(db, active=False)
    other_admin = await _user(db, role="admin")
    await _only_admins(db, u1, u2, other_admin)  # u3 stays inactive

    g = await _create(client, "Doomed")
    other = await _create(client, "Other")
    base = f"/api/admin/groups/{g['id']}"
    await client.post(f"{base}/members", json={"user_ids": [str(u.id) for u in (u1, u2, u3)]})
    await client.post(
        f"{base}/personas", json={"persona_ids": [str(only_here.id), str(elsewhere.id)]}
    )
    await client.put(f"{base}/security-profile", json={"security_profile_id": str(profile.id)})
    await client.patch(f"{base}/debug", json={"debug_enabled": True})
    await client.patch(f"{base}/usage-visibility", json=TOKENS_AND_COST)
    await client.patch(f"{base}/admin-flag", json={"members_are_admins": True})

    # u2 also reaches `elsewhere` directly; u1 also is in `other`, which gives DEBUG and tokens.
    db.add(UserPersona(user_id=u2.id, persona_id=elsewhere.id))
    await db.flush()
    other_base = f"/api/admin/groups/{other['id']}"
    await client.post(f"{other_base}/members", json={"user_ids": [str(u1.id)]})
    await client.patch(f"{other_base}/debug", json={"debug_enabled": True})
    await client.patch(f"{other_base}/usage-visibility", json=TOKENS)

    preview = (await client.get(f"{base}/delete-preview")).json()
    assert preview["name"] == "Doomed"
    assert preview["member_count"] == 3 and preview["inactive_member_count"] == 1
    lost = {p["name"]: p["members_losing"] for p in preview["personas_lost"]}
    # only_here: all three lose it; elsewhere: u2 keeps it directly, u1 and u3 lose it.
    assert lost == {only_here.name: 3, elsewhere.name: 2}
    assert preview["profile_changed_members"] == 3 and preview["profile_removed_members"] == 3
    assert preview["debug_lost_members"] == 2  # u1 keeps DEBUG through `other`
    assert preview["usage_visibility_reduced_members"] == 3  # u1 loses Cost, others both boxes
    assert preview["admin_lost_members"] == 3
    assert preview["would_leave_no_admin"] is False  # other_admin remains

    deleted = await client.delete(base)
    assert deleted.status_code == 200
    assert deleted.json() == preview


@pytest.mark.asyncio
async def test_delete_preview_profile_falls_back_to_another_group(db, client):
    p1, p2 = SecurityProfile(name=f"p-{uuid.uuid4()}"), SecurityProfile(name=f"p-{uuid.uuid4()}")
    db.add_all([p1, p2])
    await db.flush()
    u = await _user(db)
    top = await _create(client, "Top")
    low = await _create(client, "Low")
    for g, p in ((top, p1), (low, p2)):
        await client.put(
            f"/api/admin/groups/{g['id']}/security-profile",
            json={"security_profile_id": str(p.id)},
        )
        await client.post(f"/api/admin/groups/{g['id']}/members", json={"user_ids": [str(u.id)]})
    preview = (await client.get(f"/api/admin/groups/{top['id']}/delete-preview")).json()
    # The profile changes (p1 -> p2) but the member is not left without one.
    assert preview["profile_changed_members"] == 1 and preview["profile_removed_members"] == 0


# ---------------------------------------------------------------------------
# Effective access on the Users list / detail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_users_list_carries_effective_access_with_sources(db, client):
    model = await make_model(db)
    direct_p = await make_persona(db, model, name=f"Direct {uuid.uuid4()}")
    group_p = await make_persona(db, model, name=f"ViaGroup {uuid.uuid4()}")
    profile = SecurityProfile(name=f"p-{uuid.uuid4()}")
    db.add(profile)
    await db.flush()
    plain = await _user(db)  # in no group
    member = await _user(db)
    db.add_all(
        [
            UserPersona(user_id=plain.id, persona_id=direct_p.id),
            UserPersona(user_id=member.id, persona_id=direct_p.id),
        ]
    )
    await db.flush()
    g = await _create(client, "Finance")
    base = f"/api/admin/groups/{g['id']}"
    await client.post(f"{base}/members", json={"user_ids": [str(member.id)]})
    await client.post(f"{base}/personas", json={"persona_ids": [str(group_p.id), str(direct_p.id)]})
    await client.put(f"{base}/security-profile", json={"security_profile_id": str(profile.id)})
    await client.patch(f"{base}/debug", json={"debug_enabled": True})
    await client.patch(f"{base}/usage-visibility", json=TOKENS)
    await client.patch(f"{base}/admin-flag", json={"members_are_admins": True})

    items = {
        i["id"]: i
        for i in (await client.get("/api/admin/users", params={"limit": 200})).json()["items"]
    }
    via = {"kind": "group", "group_id": g["id"], "group_name": "Finance"}
    direct = {"kind": "direct", "group_id": None, "group_name": None}

    ea = items[str(member.id)]["effective_access"]
    by_name = {p["name"]: p for p in ea["personas"]}
    assert by_name[direct_p.name]["sources"] == [direct, via]
    assert by_name[group_p.name]["sources"] == [via]
    assert ea["security_profile"] == {
        "profile_id": str(profile.id),
        "name": profile.name,
        "source": via,
    }
    assert ea["debug"] is True and ea["debug_sources"] == [via]
    assert ea["usage"] == TOKENS
    assert ea["usage_sources"] == {"model": [], "tokens": [via], "cost": []}
    assert ea["is_admin"] is True and ea["admin_sources"] == [via]

    # A user in no group: only their direct assignments, nothing else.
    pe = items[str(plain.id)]["effective_access"]
    assert [(p["name"], p["sources"]) for p in pe["personas"]] == [(direct_p.name, [direct])]
    assert pe["security_profile"] is None
    assert pe["debug"] is False and pe["debug_sources"] == []
    assert pe["usage"] == NO_BOXES
    assert pe["usage_sources"] == {"model": [], "tokens": [], "cost": []}
    assert pe["is_admin"] is False and pe["admin_sources"] == []

    # The detail endpoint carries it too.
    detail = (await client.get(f"/api/admin/users/{member.id}")).json()
    assert detail["effective_access"] == ea


@pytest.mark.asyncio
async def test_group_given_profile_warns_in_the_list_and_the_detail(db, client):
    """The warning pill and its tooltip follow the profile in force, so a profile that applies
    through a group warns like a direct one."""
    created = await client.post(
        "/api/admin/security-profiles",
        json={"name": f"Strict {uuid.uuid4()}", "restrict_servers": True},
    )
    assert created.status_code in (200, 201), created.text
    profile_id = created.json()["id"]
    member = await _user(db)
    g = await _create(client, "Warned")
    base = f"/api/admin/groups/{g['id']}"
    await client.post(f"{base}/members", json={"user_ids": [str(member.id)]})
    await client.put(f"{base}/security-profile", json={"security_profile_id": profile_id})

    [row] = (await client.get("/api/admin/users", params={"search": member.email})).json()["items"]
    assert row["security_profile_id"] is None
    assert row["profile_warnings"] == 1
    warnings = (await client.get(f"/api/admin/users/{member.id}/profile-warnings")).json()
    assert [w["kind"] for w in warnings] == ["allow_list_empty"]


@pytest.mark.asyncio
async def test_effective_access_carries_what_groups_alone_give(db, client):
    """For the "Still ... through ..." notes: the group profile and highest group Show-usage
    level, whatever the direct settings are."""
    direct_profile = SecurityProfile(name=f"d-{uuid.uuid4()}")
    group_profile = SecurityProfile(name=f"g-{uuid.uuid4()}")
    db.add_all([direct_profile, group_profile])
    await db.flush()
    member = await _user(db)
    member.security_profile_id = direct_profile.id
    member.usage_show_tokens = member.usage_show_cost = True
    await db.flush()
    g = await _create(client, "Finance")
    base = f"/api/admin/groups/{g['id']}"
    await client.post(f"{base}/members", json={"user_ids": [str(member.id)]})
    await client.put(
        f"{base}/security-profile", json={"security_profile_id": str(group_profile.id)}
    )
    await client.patch(f"{base}/usage-visibility", json=TOKENS)

    via = {"kind": "group", "group_id": g["id"], "group_name": "Finance"}
    ea = (await client.get(f"/api/admin/users/{member.id}")).json()["effective_access"]
    assert ea["security_profile"]["profile_id"] == str(direct_profile.id)
    assert ea["group_security_profile"] == {
        "profile_id": str(group_profile.id),
        "name": group_profile.name,
        "source": via,
    }
    assert ea["usage"] == TOKENS_AND_COST
    assert ea["group_usage"] == TOKENS
    assert ea["group_usage_sources"] == {"model": [], "tokens": [via], "cost": []}

    plain = await _user(db)
    pe = (await client.get(f"/api/admin/users/{plain.id}")).json()["effective_access"]
    assert pe["group_security_profile"] is None
    assert pe["group_usage"] == NO_BOXES
    assert pe["group_usage_sources"] == {"model": [], "tokens": [], "cost": []}


@pytest.mark.asyncio
async def test_direct_profile_and_admin_role_show_a_direct_source(db, client):
    profile = SecurityProfile(name=f"p-{uuid.uuid4()}")
    db.add(profile)
    await db.flush()
    boss = await _user(db, role="admin")
    boss.security_profile_id = profile.id
    boss.debug_enabled = True
    await db.flush()
    ea = (await client.get(f"/api/admin/users/{boss.id}")).json()["effective_access"]
    direct = {"kind": "direct", "group_id": None, "group_name": None}
    assert ea["security_profile"]["source"] == direct
    assert ea["debug_sources"] == [direct] and ea["admin_sources"] == [direct]


@pytest.mark.asyncio
async def test_batch_resolver_matches_the_per_user_resolver(db):
    model = await make_model(db)
    personas = [await make_persona(db, model, name=f"B{i}-{uuid.uuid4()}") for i in range(3)]
    profiles = [SecurityProfile(name=f"p-{uuid.uuid4()}") for _ in range(2)]
    db.add_all(profiles)
    await db.flush()
    users = [await _user(db) for _ in range(5)]
    users[0].debug_enabled = True
    users[1].usage_show_tokens = users[1].usage_show_cost = True
    users[2].security_profile_id = profiles[0].id
    users[3].role = "admin"
    groups = []
    for i, (debug, usage, admins, profile) in enumerate(
        [
            (True, {"usage_show_tokens": True}, False, profiles[1]),
            (False, {"usage_show_tokens": True, "usage_show_cost": True}, True, profiles[0]),
            (False, {"usage_show_model": True}, False, None),
        ]
    ):
        g = Group(
            name=f"bg-{i}-{uuid.uuid4()}",
            profile_precedence=8_000_000 + i + (uuid.uuid4().int % 1000) * 10,
            debug_enabled=debug,
            **usage,
            members_are_admins=admins,
            security_profile_id=profile.id if profile else None,
        )
        db.add(g)
        groups.append(g)
    await db.flush()
    for g, member_idx in zip(groups, ([0, 1, 4], [1, 2, 3], [4, 2]), strict=True):
        for ui in member_idx:
            db.add(GroupMember(group_id=g.id, user_id=users[ui].id))
    # A tied pair at the top Show-usage level, the later-named one added first.
    for k, tied_name in enumerate(("Zeta", "Alpha")):
        tied = Group(
            name=f"{tied_name}-{uuid.uuid4()}",
            profile_precedence=9_500_000 + k + (uuid.uuid4().int % 1000) * 10,
            usage_show_tokens=True,
            usage_show_cost=True,
        )
        db.add(tied)
        await db.flush()
        db.add(GroupMember(group_id=tied.id, user_id=users[0].id))
        groups.append(tied)
    db.add_all(
        [
            GroupPersona(group_id=groups[0].id, persona_id=personas[0].id),
            GroupPersona(group_id=groups[1].id, persona_id=personas[0].id),
            GroupPersona(group_id=groups[2].id, persona_id=personas[1].id),
            UserPersona(user_id=users[1].id, persona_id=personas[0].id),
            UserPersona(user_id=users[4].id, persona_id=personas[2].id),
        ]
    )
    await db.flush()

    batch = await effective_access_batch(db, users)
    for u in users:
        assert batch[u.id] == await effective_access(db, u), u.email
    # Excluding a group equals deleting it.
    without = await effective_access_batch(db, users, exclude_group_id=groups[1].id)
    await db.execute(sa.delete(Group).where(Group.id == groups[1].id))
    await db.flush()
    for u in users:
        await db.refresh(u)
        assert without[u.id] == await effective_access(db, u), u.email


@pytest.mark.asyncio
async def test_users_list_effective_access_is_not_per_row(db, client):
    """The statement count of the list does not grow with the number of users."""
    model = await make_model(db)
    persona = await make_persona(db, model)
    g = await _create(client, "Many")
    base = f"/api/admin/groups/{g['id']}"
    await client.post(f"{base}/personas", json={"persona_ids": [str(persona.id)]})

    statements: list[str] = []

    def _count(conn, cursor, statement, *_):
        statements.append(statement)

    conn = (await db.connection()).sync_connection
    sa.event.listen(conn, "before_cursor_execute", _count)
    try:

        async def measure() -> int:
            statements.clear()
            resp = await client.get("/api/admin/users", params={"limit": 200})
            assert resp.status_code == 200
            return len(statements)

        first = await _user(db)
        await client.post(f"{base}/members", json={"user_ids": [str(first.id)]})
        few = await measure()
        extra = [await _user(db) for _ in range(8)]
        await client.post(f"{base}/members", json={"user_ids": [str(u.id) for u in extra]})
        for u in extra[:4]:
            db.add(UserPersona(user_id=u.id, persona_id=persona.id))
        await db.flush()
        many = await measure()
    finally:
        sa.event.remove(conn, "before_cursor_execute", _count)
    assert many == few, f"{few} statements for the small list, {many} for the larger one"


# ---------------------------------------------------------------------------
# Answer detail level: set / clear / validate on a group and on a user, the effective value with
# its source on the Users list and detail, and the delete preview.
# ---------------------------------------------------------------------------


def _level(level):
    return {"detail_level": level}


@pytest.mark.asyncio
async def test_group_detail_level_set_clear_and_validate(db, client):
    group = await _create(client, "Readers")
    assert group["detail_level"] is None  # a new group sets nothing
    base = f"/api/admin/groups/{group['id']}"
    for level in ("plain", "balanced", "technical", None):
        got = await client.patch(f"{base}/detail-level", json=_level(level))
        assert got.status_code == 200, got.text
        assert got.json()["detail_level"] == level
        assert (await client.get(base)).json()["detail_level"] == level
        listed = {g["id"]: g for g in (await client.get("/api/admin/groups")).json()}
        assert listed[group["id"]]["detail_level"] == level
    for bad in (
        _level("loud"),
        _level("Plain"),
        _level(""),
        {},
        {"detail_level": 3},
        {"level": "plain"},
    ):
        assert (await client.patch(f"{base}/detail-level", json=bad)).status_code == 422, bad


@pytest.mark.asyncio
async def test_user_detail_level_set_clear_and_validate(db, client):
    user = await _user(db)
    base = f"/api/admin/users/{user.id}"
    assert (await client.get(base)).json()["detail_level"] is None
    for level in ("plain", "balanced", "technical", None):
        got = await client.patch(f"{base}/detail-level", json=_level(level))
        assert got.status_code == 200, got.text
        assert got.json()["detail_level"] == level
        assert (await client.get(base)).json()["detail_level"] == level
    for bad in (_level("loud"), _level(""), {}, {"detail_level": ["plain"]}):
        assert (await client.patch(f"{base}/detail-level", json=bad)).status_code == 422, bad
    missing = await client.patch(
        f"/api/admin/users/{uuid.uuid4()}/detail-level", json=_level("plain")
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_a_non_admin_cannot_set_a_detail_level(db):
    plain = await _user(db)
    group = Group(name=f"g-{uuid.uuid4()}", profile_precedence=8_000_001)
    db.add(group)
    await db.flush()
    async with _client(_app(plain, as_admin=False)) as c:
        for url in (
            f"/api/admin/groups/{group.id}/detail-level",
            f"/api/admin/users/{plain.id}/detail-level",
        ):
            assert (await c.patch(url, json=_level("plain"))).status_code == 403
    assert (await db.get(User, plain.id)).detail_level is None


@pytest.mark.asyncio
async def test_effective_detail_level_and_its_source_on_the_users_list_and_detail(db, client):
    direct_user, group_user, bare = await _user(db), await _user(db), await _user(db)
    top = await _create(client, "Top")
    low = await _create(client, "Low")
    for g, level in ((top, "plain"), (low, "technical")):
        base = f"/api/admin/groups/{g['id']}"
        await client.patch(f"{base}/detail-level", json=_level(level))
        await client.post(
            f"{base}/members", json={"user_ids": [str(direct_user.id), str(group_user.id)]}
        )
    # `top` precedes `low`: it wins for a member with no level of their own.
    await client.patch(f"/api/admin/users/{direct_user.id}/detail-level", json=_level("balanced"))

    items = {
        i["id"]: i
        for i in (await client.get("/api/admin/users", params={"limit": 200})).json()["items"]
    }
    via_top = {"kind": "group", "group_id": top["id"], "group_name": "Top"}
    direct = {"kind": "direct", "group_id": None, "group_name": None}

    ea = items[str(group_user.id)]["effective_access"]
    assert ea["detail_level"] == {"level": "plain", "source": via_top}
    assert items[str(group_user.id)]["detail_level"] is None  # the user's OWN value
    ea = items[str(direct_user.id)]["effective_access"]
    assert ea["detail_level"] == {"level": "balanced", "source": direct}
    # What the groups alone would give if the direct level were cleared.
    assert ea["group_detail_level"] == {"level": "plain", "source": via_top}
    assert items[str(bare.id)]["effective_access"]["detail_level"] is None
    assert items[str(bare.id)]["effective_access"]["group_detail_level"] is None

    detail = (await client.get(f"/api/admin/users/{direct_user.id}")).json()
    assert detail["effective_access"] == items[str(direct_user.id)]["effective_access"]
    assert detail["detail_level"] == "balanced"


@pytest.mark.asyncio
async def test_delete_preview_counts_members_whose_detail_level_would_change(db, client):
    u_only, u_falls_back, u_own, u_unset = [await _user(db) for _ in range(4)]
    doomed = await _create(client, "Doomed")
    fallback = await _create(client, "Fallback")
    base = f"/api/admin/groups/{doomed['id']}"
    for g, level in ((doomed, "plain"), (fallback, "technical")):
        await client.patch(f"/api/admin/groups/{g['id']}/detail-level", json=_level(level))
    await client.post(
        f"{base}/members",
        json={"user_ids": [str(u.id) for u in (u_only, u_falls_back, u_own)]},
    )
    await client.post(
        f"/api/admin/groups/{fallback['id']}/members", json={"user_ids": [str(u_falls_back.id)]}
    )
    await client.patch(f"/api/admin/users/{u_own.id}/detail-level", json=_level("balanced"))

    # u_only loses its level altogether, u_falls_back changes plain -> technical, u_own keeps its
    # own, and a group with no level changes nobody's.
    preview = (await client.get(f"{base}/delete-preview")).json()
    assert preview["detail_level_changed_members"] == 2
    levelless = await _create(client, "NoLevel")
    await client.post(
        f"/api/admin/groups/{levelless['id']}/members", json={"user_ids": [str(u_unset.id)]}
    )
    gone = (await client.get(f"/api/admin/groups/{levelless['id']}/delete-preview")).json()
    assert gone["detail_level_changed_members"] == 0
