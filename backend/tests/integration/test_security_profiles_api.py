"""Security profiles over HTTP:
``/api/admin/security-profiles`` CRUD with drift warnings, and the
per-user ``PUT /api/admin/users/{id}/security-profile`` +
``GET /api/admin/users/{id}/profile-warnings`` plus the users list's
``security_profile_*`` / ``profile_warnings`` fields.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.dev import get_or_create_dev_admin
from backend.auth.jwt import get_current_user
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.fixtures.persona_access import offer_skill
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import (
    connect_rows,
    make_model,
    make_persona,
    make_user,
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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _app(user: User, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _server(db: AsyncSession, name: str, tools: list[str]) -> McpServer:
    server = McpServer(
        display_name=name,
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={"tools": [{"name": t} for t in tools]},
    )
    db.add(server)
    await db.flush()
    return server


async def _skill(db: AsyncSession, persona, server: McpServer, tool: str, name: str) -> Skill:
    skill = Skill(name=f"s-{uuid.uuid4()}", display_name=name)
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    return skill


@pytest.mark.asyncio
async def test_create_read_update_delete_round_trip_with_warnings(db):
    admin = await make_user(db, is_admin=True)
    github = await _server(db, "GitHub", ["read_repo", "delete_repo"])
    slack = await _server(db, "Slack", ["post"])

    async with _client(_app(admin)) as client:
        resp = await client.post(
            "/api/admin/security-profiles",
            json={
                "name": "  Contractors ",
                "description": "Outside staff",
                "chat_policy_override": True,
                "chat_policy_enabled": True,
                "chat_policy_blacklist": "salaries",
                "servers": [{"mcp_server_id": str(slack.id), "effect": "deny"}],
                "tools": [
                    {"mcp_server_id": str(github.id), "mcp_tool": "delete_repo", "effect": "deny"},
                    {"mcp_server_id": str(github.id), "mcp_tool": "gone_tool", "effect": "deny"},
                    {"mcp_server_id": str(github.id), "mcp_tool": "future", "effect": "allow"},
                ],
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        pid = body["id"]
        assert body["name"] == "Contractors"
        assert body["chat_policy_override"] is True
        assert body["chat_policy_blacklist"] == "salaries"
        assert body["servers"] == [
            {"mcp_server_id": str(slack.id), "effect": "deny", "server_name": "Slack"}
        ]
        tools = {t["mcp_tool"]: t for t in body["tools"]}
        assert tools["delete_repo"]["in_manifest"] is True
        assert tools["gone_tool"]["in_manifest"] is False
        # A profile has no skill list (migration 0109).
        assert "skills" not in body and "restrict_skills" not in body
        assert body["warnings"] == [
            {
                "kind": "unresolvable_deny",
                "mcp_server_id": str(github.id),
                "server_name": "GitHub",
                "mcp_tool": "gone_tool",
                "list_kind": None,
            },
            {
                "kind": "allow_not_in_manifest",
                "mcp_server_id": str(github.id),
                "server_name": "GitHub",
                "mcp_tool": "future",
                "list_kind": None,
            },
        ]
        assert body["user_count"] == 0

        listed = (await client.get("/api/admin/security-profiles")).json()
        [row] = [r for r in listed if r["id"] == pid]
        assert (row["server_entry_count"], row["tool_entry_count"]) == (1, 3)
        assert "skill_entry_count" not in row
        assert row["warning_count"] == 2

        # A partial update: rename, and replace only the tool list.
        patched = await client.patch(
            f"/api/admin/security-profiles/{pid}",
            json={
                "name": "Vendors",
                "tools": [
                    {"mcp_server_id": str(github.id), "mcp_tool": "delete_repo", "effect": "deny"}
                ],
            },
        )
        assert patched.status_code == 200, patched.text
        pb = patched.json()
        assert pb["name"] == "Vendors"
        assert [t["mcp_tool"] for t in pb["tools"]] == ["delete_repo"]
        assert len(pb["servers"]) == 1  # untouched
        assert pb["chat_policy_blacklist"] == "salaries"
        assert pb["warnings"] == []

        assert (await client.delete(f"/api/admin/security-profiles/{pid}")).status_code == 204
        assert (await client.get(f"/api/admin/security-profiles/{pid}")).status_code == 404
        assert (await client.delete(f"/api/admin/security-profiles/{pid}")).status_code == 404


@pytest.mark.asyncio
async def test_validation_and_name_conflicts(db):
    admin = await make_user(db, is_admin=True)
    server = await _server(db, "S", ["t"])
    async with _client(_app(admin)) as client:
        ok = await client.post("/api/admin/security-profiles", json={"name": "Interns"})
        assert ok.status_code == 201
        dup = await client.post("/api/admin/security-profiles", json={"name": " interns "})
        assert dup.status_code == 409
        assert "already exists" in dup.json()["detail"]
        blank = await client.post("/api/admin/security-profiles", json={"name": "   "})
        assert blank.status_code == 422
        twice = await client.post(
            "/api/admin/security-profiles",
            json={
                "name": "Twice",
                "servers": [
                    {"mcp_server_id": str(server.id), "effect": "allow"},
                    {"mcp_server_id": str(server.id), "effect": "deny"},
                ],
            },
        )
        assert twice.status_code == 422
        unknown = await client.post(
            "/api/admin/security-profiles",
            json={
                "name": "Ghost",
                "servers": [{"mcp_server_id": str(uuid.uuid4()), "effect": "deny"}],
            },
        )
        assert unknown.status_code == 422
        bad_effect = await client.post(
            "/api/admin/security-profiles",
            json={
                "name": "Bad",
                "servers": [{"mcp_server_id": str(server.id), "effect": "grant"}],
            },
        )
        assert bad_effect.status_code == 422
        other = await client.post("/api/admin/security-profiles", json={"name": "Other"})
        rename = await client.patch(
            f"/api/admin/security-profiles/{other.json()['id']}", json={"name": "INTERNS"}
        )
        assert rename.status_code == 409
        missing = await client.patch(
            f"/api/admin/security-profiles/{uuid.uuid4()}", json={"name": "X"}
        )
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_non_admin_is_refused(db):
    user = await make_user(db)
    async with _client(_app(user, admin=False)) as client:
        assert (await client.get("/api/admin/security-profiles")).status_code == 403


@pytest.mark.asyncio
async def test_assign_list_warnings_and_unassign(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db), name="Finance")
    await connect_rows(db, user, persona)
    server = await _server(db, "Ledger", ["read"])
    await _skill(db, persona, server, "read", "Payroll")

    async with _client(_app(admin)) as client:
        created = await client.post(
            "/api/admin/security-profiles",
            json={
                "name": "Contractors",
                "restrict_servers": True,
                "tools": [
                    {"mcp_server_id": str(server.id), "mcp_tool": "removed", "effect": "deny"}
                ],
            },
        )
        pid = created.json()["id"]
        resp = await client.put(
            f"/api/admin/users/{user.id}/security-profile", json={"security_profile_id": pid}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["security_profile_id"] == pid
        assert resp.json()["security_profile_name"] == "Contractors"

        users = (await client.get("/api/admin/users", params={"search": user.email})).json()
        [row] = users["items"]
        assert row["security_profile_name"] == "Contractors"
        assert row["profile_warnings"] == 2

        warnings = (await client.get(f"/api/admin/users/{user.id}/profile-warnings")).json()
        assert [w["kind"] for w in warnings] == ["allow_list_empty", "unresolvable_deny"]
        assert warnings[0]["list_kind"] == "servers"
        assert "Contractors" in warnings[0]["message"]
        assert warnings[1]["mcp_tool"] == "removed"
        assert warnings[1]["server_name"] == "Ledger"

        detail = (await client.get(f"/api/admin/security-profiles/{pid}")).json()
        assert detail["user_count"] == 1

        cleared = await client.put(
            f"/api/admin/users/{user.id}/security-profile", json={"security_profile_id": None}
        )
        assert cleared.status_code == 200
        assert cleared.json()["security_profile_id"] is None
        users = (await client.get("/api/admin/users", params={"search": user.email})).json()
        assert users["items"][0]["profile_warnings"] == 0
        assert (await client.get(f"/api/admin/users/{user.id}/profile-warnings")).json() == []

        assert (
            await client.put(
                f"/api/admin/users/{user.id}/security-profile",
                json={"security_profile_id": str(uuid.uuid4())},
            )
        ).status_code == 404
        assert (
            await client.put(
                f"/api/admin/users/{uuid.uuid4()}/security-profile",
                json={"security_profile_id": pid},
            )
        ).status_code == 404


@pytest.mark.asyncio
async def test_deleting_a_profile_unassigns_its_users(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    async with _client(_app(admin)) as client:
        pid = (await client.post("/api/admin/security-profiles", json={"name": "Temp"})).json()[
            "id"
        ]
        await client.put(
            f"/api/admin/users/{user.id}/security-profile", json={"security_profile_id": pid}
        )
        assert (await client.delete(f"/api/admin/security-profiles/{pid}")).status_code == 204
        got = (await client.get(f"/api/admin/users/{user.id}")).json()
        assert got["security_profile_id"] is None


@pytest.mark.asyncio
async def test_hidden_seed_user_is_refused_409(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    seed = await get_or_create_dev_admin(db)
    admin = await make_user(db, is_admin=True)
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    async with _client(_app(admin)) as client:
        resp = await client.put(
            f"/api/admin/users/{seed.id}/security-profile", json={"security_profile_id": None}
        )
        assert resp.status_code == 409
        assert (await client.get(f"/api/admin/users/{seed.id}/profile-warnings")).status_code == 409


@pytest.mark.asyncio
async def test_writes_are_audited_and_a_no_op_assignment_is_not(session_factory):
    from backend.schemas.security_profiles import SecurityProfileCreate, SecurityProfileUpdate
    from backend.services.security_profiles import (
        create_security_profile,
        delete_security_profile,
        set_user_security_profile,
        update_security_profile,
    )

    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        user = await make_user(s)
        await s.commit()
    actor = make_actor(admin)
    before = asyncio.all_tasks()
    created = await create_security_profile(
        actor, SecurityProfileCreate(name=f"Audited {uuid.uuid4()}")
    )
    await update_security_profile(actor, created.id, SecurityProfileUpdate(description="d"))
    await set_user_security_profile(actor, user.id, created.id)
    await set_user_security_profile(actor, user.id, created.id)  # no-op
    await delete_security_profile(actor, created.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
            .scalars()
            .all()
        )
    types = sorted(r.action_type for r in rows)
    assert types == sorted(
        [
            AdminActionType.SECURITY_PROFILE_CREATED.value,
            AdminActionType.SECURITY_PROFILE_UPDATED.value,
            AdminActionType.USER_SECURITY_PROFILE_CHANGED.value,
            AdminActionType.SECURITY_PROFILE_DELETED.value,
        ]
    )
    deleted = next(r for r in rows if r.action_type == "security_profile_deleted")
    assert deleted.confirmed_payload["users_unassigned"] == 1
