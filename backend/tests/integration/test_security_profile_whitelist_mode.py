"""Explicit whitelist mode for a profile's server list (the skill list it also covered was dropped
by migration 0109).

Allow rows CASCADE away with their target. When "is a whitelist" was
inferred from "an allow row exists", deleting the last allowed server
through the real admin services widened the profile to "everything" (fail
open). Now ``restrict_servers`` carries the mode: an emptied whitelist
denies every server and is reported as an ``allow_list_empty`` warning on
the profile and the users list. Tool allow
lists stay per server and inferred — their rows only cascade when the server
itself is deleted, which removes every tool they could allow (and a server a
skill still declares tools on cannot be deleted).

Reuses the world of ``test_security_profile_gate.py``; rolled back per test.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.models.configuration import McpServer
from backend.main import create_app
from backend.rbac.enforce import check_access
from backend.services.errors import ConflictError
from backend.services.mcp_servers import delete_mcp_server
from backend.services.security_profiles import get_security_profile, list_user_profile_warnings
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_security_profile_gate import _world, db  # noqa: F401
from backend.tests.integration.test_user_personas_service import make_user


async def _stub_server(db_) -> McpServer:
    server = McpServer(
        display_name=f"Stub {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={"tools": [{"name": "s1"}]},
    )
    db_.add(server)
    await db_.flush()
    return server


@pytest.mark.asyncio
async def test_deleting_the_only_allowed_server_keeps_the_profile_closed(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    stub = await _stub_server(db)
    profile = await assign_profile(db, w.user.id, servers={stub.id: "allow"})
    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a1")])

    await delete_mcp_server(make_actor(admin), stub.id)

    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a1")])
    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("b1")])
    detail = await get_security_profile(profile.id)
    assert detail.servers == []
    assert [(x.kind, x.list_kind) for x in detail.warnings] == [("allow_list_empty", "servers")]
    user_warnings = await list_user_profile_warnings(w.user.id)
    assert [(x.kind, x.list_kind) for x in user_warnings] == [("allow_list_empty", "servers")]


@pytest.mark.asyncio
async def test_a_tool_allow_list_only_cascades_with_its_server(db):  # noqa: F811
    """Tool allow lists stay inferred per server: a server a skill still
    declares tools on cannot be deleted, so its allow list cannot empty
    under a live skill; a server nothing uses takes its rows — and every
    tool they could allow — with it."""
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    stub = await _stub_server(db)
    profile = await assign_profile(
        db, w.user.id, tools={w.ref("a1"): "allow", (stub.id, "s1"): "allow"}
    )
    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a2")])

    with pytest.raises(ConflictError):
        await delete_mcp_server(make_actor(admin), w.a.id)
    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a2")])
    assert await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a1")])

    await delete_mcp_server(make_actor(admin), stub.id)
    detail = await get_security_profile(profile.id)
    assert [(t.mcp_server_id, t.mcp_tool) for t in detail.tools] == [w.ref("a1")]
    assert not await check_access(w.user.id, w.skill.id, db, tools=[w.ref("a2")])


def _app(admin):
    app = create_app()

    async def _override():
        return make_actor(admin)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


@pytest.mark.asyncio
async def test_api_flag_rules(db):  # noqa: F811
    """The first allow entry turns the flag on; it cannot be turned off
    while allow entries remain; emptying the list keeps it on (and warns);
    it can be turned off once the allow entries are gone."""
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    async with AsyncClient(transport=ASGITransport(app=_app(admin)), base_url="http://t") as c:
        created = await c.post(
            "/api/admin/security-profiles",
            json={"name": "Only A", "servers": [{"mcp_server_id": str(w.a.id), "effect": "allow"}]},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["restrict_servers"] is True
        pid = body["id"]

        refused = await c.patch(
            f"/api/admin/security-profiles/{pid}", json={"restrict_servers": False}
        )
        assert refused.status_code == 422
        assert "allow entries" in refused.json()["detail"]

        emptied = await c.patch(f"/api/admin/security-profiles/{pid}", json={"servers": []})
        assert emptied.status_code == 200
        assert emptied.json()["restrict_servers"] is True
        assert [x["kind"] for x in emptied.json()["warnings"]] == ["allow_list_empty"]

        off = await c.patch(f"/api/admin/security-profiles/{pid}", json={"restrict_servers": False})
        assert off.status_code == 200
        assert off.json()["restrict_servers"] is False
        assert off.json()["warnings"] == []

        explicit = await c.post(
            "/api/admin/security-profiles",
            json={"name": "Nothing yet", "restrict_servers": True},
        )
        assert explicit.json()["restrict_servers"] is True
        listed = {p["name"]: p for p in (await c.get("/api/admin/security-profiles")).json()}
        assert listed["Nothing yet"]["warning_count"] == 1
