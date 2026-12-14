"""Integration tests for persona-attached MCP servers (``persona_servers``).

Covers:
  1. ``backend.services.persona_servers``: attach all tools (NULL), a
     subset, replace, the no-op re-set, detach; 422 on an empty list and on
     names outside the manifest; 404s; a disabled server may be attached;
     the persona's ``server_count``; cascades on persona and server delete;
     the audit rows (committed — the writer runs on its own connection).
  2. The admin REST adapter (``/api/admin/personas/{id}/servers``,
     ``/attachable-servers``): status codes and shapes.
  3. ``backend.rbac.enforce.attached_tools_for_user``: NULL follows the
     manifest (a tool added after attach included), a list is strict
     against drift, disabled persona / disabled server / unconnected
     persona excluded, two
     personas union, the profile is not applied.
  4. The MCP Servers page data: each tool's ``attached_by`` and the
     server's ``persona_count`` (shared personas only).
  5. The admin-control tools: registration, the confirm gate on the two
     mutating ones, a confirmed set.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    TraceEventType,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer, McpServer
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaServer
from backend.db.models.security_profiles import SecurityProfile, SecurityProfileServer
from backend.main import create_app
from backend.rbac.enforce import attached_tools_for_user
from backend.services.errors import NotFoundError, ValidationError
from backend.services.mcp_servers import (
    get_mcp_server,
    list_mcp_server_tools,
    list_mcp_servers,
)
from backend.services.persona_servers import (
    detach_persona_server,
    list_attachable_servers,
    list_persona_servers,
    set_persona_server,
)
from backend.services.personas import get_persona, list_personas
from backend.tests.fixtures.persona_access import (
    connect,
    ensure_model_id,
    make_persona,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}


def _server_row(*tools: str, enabled: bool = True, display_name: str | None = None) -> McpServer:
    return McpServer(
        display_name=display_name or f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=enabled,
        capability_manifest=_manifest(*tools),
    )


async def _local_server(db: AsyncSession, *tools: str) -> McpServer:
    """A ``local`` server: its tools come from the declared manifest."""
    server = McpServer(display_name=f"Local {uuid.uuid4().hex[:8]}", kind="local")
    db.add(server)
    await db.flush()
    db.add(LocalMcpServer(id=server.id, command="true", declared_manifest=_manifest(*tools)))
    await db.flush()
    return server


async def _wrapper_server(db: AsyncSession, *operations: str, disabled: str = "") -> McpServer:
    """A ``wrapper`` server: its tools are its enabled operations
    (*disabled* names one more operation that is not)."""
    server = McpServer(
        display_name=f"Wrapper {uuid.uuid4().hex[:8]}",
        kind="wrapper",
        base_url="https://example.com",
    )
    db.add(server)
    await db.flush()
    ops = [
        {"name": n, "method": "GET", "path": f"/{n}", "parameters": [], "enabled": True}
        for n in operations
    ]
    if disabled:
        ops.append(
            {"name": disabled, "method": "GET", "path": "/x", "parameters": [], "enabled": False}
        )
    db.add(
        ApiWrapper(
            mcp_server_id=server.id,
            transport="http",
            base_config={"base_url": "https://example.com"},
            token_injection={},
            operations=ops,
        )
    )
    await db.flush()
    return server


async def _server(
    db: AsyncSession, *tools: str, enabled: bool = True, display_name: str | None = None
) -> McpServer:
    server = _server_row(*tools, enabled=enabled, display_name=display_name)
    db.add(server)
    await db.flush()
    return server


def _user_row(role: str = "user") -> User:
    uid = uuid.uuid4()
    return User(
        email=f"{role}-{uid}@test.local",
        display_name=role.title(),
        sso_subject=f"sub-{uid}",
        role=role,
    )


async def _user(db: AsyncSession, role: str = "user") -> User:
    await db.flush()
    user = _user_row(role)
    db.add(user)
    await db.flush()
    return user


async def _persona(db: AsyncSession, **kwargs) -> Persona:
    return await make_persona(db, model_id=await ensure_model_id(db), **kwargs)


async def _attach(
    db: AsyncSession, persona: Persona, server: McpServer, tool_names: list[str] | None
) -> None:
    db.add(PersonaServer(persona_id=persona.id, mcp_server_id=server.id, tool_names=tool_names))
    await db.flush()


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


async def _confirm_traces(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    rows = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return list(rows.scalars().all())


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# 1. Service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_null_attaches_every_tool_following_the_manifest(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "b", "a", display_name="GitHub")

    item = await set_persona_server(admin, persona.id, server.id, None)

    assert item.tool_names is None
    assert item.manifest_tool_names == ["a", "b"]
    assert item.effective_tool_names == ["a", "b"]
    assert item.display_name == "GitHub" and item.kind == "native_mcp"
    row = await db.get(PersonaServer, (persona.id, server.id))
    assert row is not None and row.tool_names is None


@pytest.mark.asyncio
async def test_set_subset_stores_sorted_deduplicated_list(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a", "b", "c")

    item = await set_persona_server(admin, persona.id, server.id, ["c", "a", "c"])

    assert item.tool_names == ["a", "c"]
    assert item.effective_tool_names == ["a", "c"]
    row = await db.get(PersonaServer, (persona.id, server.id))
    assert row.tool_names == ["a", "c"]


@pytest.mark.asyncio
async def test_set_replaces_an_existing_attachment(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a", "b", "c")
    await set_persona_server(admin, persona.id, server.id, None)

    item = await set_persona_server(admin, persona.id, server.id, ["b"])

    assert item.tool_names == ["b"]
    rows = (
        (await db.execute(select(PersonaServer).where(PersonaServer.persona_id == persona.id)))
        .scalars()
        .all()
    )
    assert [r.tool_names for r in rows] == [["b"]]

    item = await set_persona_server(admin, persona.id, server.id, None)
    assert item.tool_names is None


@pytest.mark.asyncio
async def test_set_empty_list_is_422_and_stores_nothing(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a")

    with pytest.raises(ValidationError) as exc:
        await set_persona_server(admin, persona.id, server.id, [])
    assert exc.value.status_code == 422
    assert await db.get(PersonaServer, (persona.id, server.id)) is None


@pytest.mark.asyncio
async def test_set_unknown_tool_names_is_422_naming_them(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a", "b", display_name="Jira")

    with pytest.raises(ValidationError) as exc:
        await set_persona_server(admin, persona.id, server.id, ["a", "zz", "yy"])
    assert exc.value.status_code == 422
    assert "yy, zz" in str(exc.value) and "Jira" in str(exc.value)
    assert await db.get(PersonaServer, (persona.id, server.id)) is None


@pytest.mark.asyncio
async def test_set_unknown_persona_or_server_is_404(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a")

    with pytest.raises(NotFoundError):
        await set_persona_server(admin, uuid.uuid4(), server.id, None)
    with pytest.raises(NotFoundError):
        await set_persona_server(admin, persona.id, uuid.uuid4(), None)


@pytest.mark.asyncio
async def test_a_disabled_server_may_be_attached(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a", enabled=False)

    item = await set_persona_server(admin, persona.id, server.id, None)

    assert item.enabled is False
    assert [s.mcp_server_id for s in await list_persona_servers(persona.id)] == [server.id]


@pytest.mark.asyncio
async def test_detach_removes_the_row_and_404s_when_not_attached(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a")
    await set_persona_server(admin, persona.id, server.id, None)

    await detach_persona_server(admin, persona.id, server.id)

    assert await db.get(PersonaServer, (persona.id, server.id)) is None
    with pytest.raises(NotFoundError):
        await detach_persona_server(admin, persona.id, server.id)
    with pytest.raises(NotFoundError):
        await detach_persona_server(admin, uuid.uuid4(), server.id)


@pytest.mark.asyncio
async def test_list_shows_effective_tools_strict_against_drift(db):
    persona = await _persona(db)
    server = await _server(db, "a", "b", display_name="B server")
    other = await _server(db, "x", display_name="A server")
    await _attach(db, persona, server, ["a", "gone"])
    await _attach(db, persona, other, None)

    items = await list_persona_servers(persona.id)

    assert [i.display_name for i in items] == ["A server", "B server"]
    assert items[1].tool_names == ["a", "gone"]
    assert items[1].effective_tool_names == ["a"]
    assert items[0].effective_tool_names == ["x"]
    with pytest.raises(NotFoundError):
        await list_persona_servers(uuid.uuid4())


@pytest.mark.asyncio
async def test_attachable_lists_enabled_unattached_servers(db):
    persona = await _persona(db)
    attached = await _server(db, "a")
    free = await _server(db, "q", "p")
    disabled = await _server(db, "z", enabled=False)
    await _attach(db, persona, attached, None)

    ids = {s.mcp_server_id: s for s in await list_attachable_servers(persona.id)}

    assert free.id in ids and attached.id not in ids and disabled.id not in ids
    assert ids[free.id].tool_count == 2
    assert ids[free.id].tool_names == ["p", "q"]


@pytest.mark.asyncio
async def test_server_count_on_list_and_detail(db):
    persona = await _persona(db)
    await _attach(db, persona, await _server(db, "a"), None)
    await _attach(db, persona, await _server(db, "b", enabled=False), ["b"])

    detail = await get_persona(persona.id)
    row = next(p for p in await list_personas() if p.id == persona.id)

    assert detail.server_count == 2
    assert row.server_count == 2


@pytest.mark.asyncio
async def test_persona_and_server_delete_cascade(db):
    persona = await _persona(db)
    other = await _persona(db)
    server = await _server(db, "a")
    kept = await _server(db, "b")
    await _attach(db, persona, server, None)
    await _attach(db, other, server, ["a"])
    await _attach(db, other, kept, None)

    await db.execute(delete(Persona).where(Persona.id == persona.id))
    await db.execute(delete(McpServer).where(McpServer.id == server.id))
    await db.flush()

    rows = (await db.execute(select(PersonaServer.persona_id, PersonaServer.mcp_server_id))).all()
    pairs = {(p, s) for p, s in rows}
    assert (other.id, kept.id) in pairs
    assert not any(p == persona.id or s == server.id for p, s in pairs)


@pytest.mark.asyncio
async def test_set_and_detach_write_audit_rows(session_factory):
    async with session_factory() as s:
        admin_row = _user_row("admin")
        server = _server_row("a", "b")
        s.add_all([admin_row, server])
        await s.flush()
        model_id = await ensure_model_id(s)
        persona = Persona(name=f"Audit persona-{uuid.uuid4().hex[:8]}")
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model_id)
        await s.commit()
        admin_id, persona_id, server_id = admin_row.id, persona.id, server.id
    admin = make_actor(admin_row)

    await set_persona_server(admin, persona_id, server_id, None)
    await set_persona_server(admin, persona_id, server_id, None)  # no-op, no audit row
    await set_persona_server(admin, persona_id, server_id, ["b"])
    await detach_persona_server(admin, persona_id, server_id)
    await _drain()

    async with session_factory() as s:
        actions = (
            (
                await s.execute(
                    select(AdminAction)
                    .where(AdminAction.admin_user_id == admin_id)
                    .order_by(AdminAction.timestamp)
                )
            )
            .scalars()
            .all()
        )
    assert [a.action_type for a in actions] == [
        AdminActionType.PERSONA_SERVER_ATTACHED.value,
        AdminActionType.PERSONA_SERVER_UPDATED.value,
        AdminActionType.PERSONA_SERVER_DETACHED.value,
    ]
    assert actions[0].confirmed_payload == {
        "persona_id": str(persona_id),
        "mcp_server_id": str(server_id),
        "tool_names": None,
    }
    assert actions[1].confirmed_payload["tool_names"] == ["b"]
    assert actions[1].confirmed_payload["previous_tool_names"] is None
    assert all(a.tables_written == ["persona_servers"] for a in actions)


# ---------------------------------------------------------------------------
# 2. REST adapter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rest_attach_list_replace_detach(db):
    admin = await _user(db, "admin")
    persona = await _persona(db)
    server = await _server(db, "a", "b")
    app = _make_app(admin)
    base = f"/api/admin/personas/{persona.id}"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        attachable = await client.get(f"{base}/attachable-servers")
        put_all = await client.put(f"{base}/servers/{server.id}", json={"tool_names": None})
        put_one = await client.put(f"{base}/servers/{server.id}", json={"tool_names": ["b"]})
        listed = await client.get(f"{base}/servers")
        missing_field = await client.put(f"{base}/servers/{server.id}", json={})
        empty = await client.put(f"{base}/servers/{server.id}", json={"tool_names": []})
        unknown = await client.put(f"{base}/servers/{server.id}", json={"tool_names": ["nope"]})
        no_server = await client.put(f"{base}/servers/{uuid.uuid4()}", json={"tool_names": None})
        no_persona = await client.get(f"/api/admin/personas/{uuid.uuid4()}/servers")
        detached = await client.delete(f"{base}/servers/{server.id}")
        detached_again = await client.delete(f"{base}/servers/{server.id}")

    assert attachable.status_code == 200
    assert str(server.id) in {r["mcp_server_id"] for r in attachable.json()}
    assert put_all.status_code == 200 and put_all.json()["tool_names"] is None
    assert put_one.status_code == 200 and put_one.json()["effective_tool_names"] == ["b"]
    assert listed.status_code == 200
    assert [r["tool_names"] for r in listed.json()] == [["b"]]
    assert missing_field.status_code == 422
    assert empty.status_code == 422
    assert unknown.status_code == 422 and "nope" in unknown.json()["detail"]
    assert no_server.status_code == 404
    assert no_persona.status_code == 404
    assert detached.status_code == 204
    assert detached_again.status_code == 404


# ---------------------------------------------------------------------------
# 3. attached_tools_for_user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attached_tools_null_follows_the_manifest_including_later_tools(db):
    user = await _user(db)
    persona = await _persona(db)
    await connect(db, user.id, persona.id)
    server = await _server(db, "a", "b")
    await _attach(db, persona, server, None)

    assert await attached_tools_for_user(user.id, db) == {server.id: {"a", "b"}}

    server.capability_manifest = _manifest("a", "b", "new")
    await db.flush()
    assert await attached_tools_for_user(user.id, db) == {server.id: {"a", "b", "new"}}


@pytest.mark.asyncio
async def test_attached_tools_list_is_intersected_with_the_manifest(db):
    user = await _user(db)
    persona = await _persona(db)
    await connect(db, user.id, persona.id)
    server = await _server(db, "a", "b", "c")
    gone = await _server(db, "x")
    await _attach(db, persona, server, ["a", "gone"])
    await _attach(db, persona, gone, ["left"])

    assert await attached_tools_for_user(user.id, db) == {server.id: {"a"}}


@pytest.mark.asyncio
async def test_attached_tools_exclude_disabled_server_and_disabled_persona(db):
    user = await _user(db)
    persona = await _persona(db)
    off_persona = await _persona(db, enabled=False)
    for p in (persona, off_persona):
        await connect(db, user.id, p.id)
    on_server = await _server(db, "a")
    off_server = await _server(db, "b", enabled=False)
    await _attach(db, persona, on_server, None)
    await _attach(db, persona, off_server, None)
    other = await _server(db, "c")
    await _attach(db, off_persona, other, None)

    assert await attached_tools_for_user(user.id, db) == {on_server.id: {"a"}}


@pytest.mark.asyncio
async def test_attached_tools_exclude_an_unconnected_persona(db):
    user = await _user(db)
    persona = await _persona(db)
    server = await _server(db, "a")
    await _attach(db, persona, server, None)

    assert await attached_tools_for_user(user.id, db) == {}


@pytest.mark.asyncio
async def test_attached_tools_count_only_for_connected_users_of_an_enabled_persona(db):
    connected = await _user(db)
    other = await _user(db)
    persona = await _persona(db)
    await connect(db, connected.id, persona.id)
    server = await _server(db, "a")
    await _attach(db, persona, server, None)

    assert await attached_tools_for_user(connected.id, db) == {server.id: {"a"}}
    assert await attached_tools_for_user(other.id, db) == {}
    persona.enabled = False
    await db.flush()
    assert await attached_tools_for_user(connected.id, db) == {}


@pytest.mark.asyncio
async def test_attached_tools_union_across_personas_and_ignore_the_profile(db):
    user = await _user(db)
    p1 = await _persona(db)
    p2 = await _persona(db)
    for p in (p1, p2):
        await connect(db, user.id, p.id)
    server = await _server(db, "a", "b", "c")
    await _attach(db, p1, server, ["a"])
    await _attach(db, p2, server, ["c"])
    # A profile denying the server does not narrow this read — the gate
    # applies it per call.
    profile = SecurityProfile(name=f"deny-{uuid.uuid4().hex[:8]}")
    db.add(profile)
    await db.flush()
    db.add(SecurityProfileServer(profile_id=profile.id, mcp_server_id=server.id, effect="deny"))
    user.security_profile_id = profile.id
    await db.flush()

    assert await attached_tools_for_user(user.id, db) == {server.id: {"a", "c"}}


# ---------------------------------------------------------------------------
# 4. MCP Servers page data
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_attached_by_and_persona_count_list_the_attaching_personas(db):
    all_tools = await _persona(db, name=f"Zed {uuid.uuid4().hex[:6]}")
    subset = await _persona(db, name=f"Alpha {uuid.uuid4().hex[:6]}")
    server = await _server(db, "a", "b")
    await _attach(db, all_tools, server, None)
    await _attach(db, subset, server, ["b", "gone"])

    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}
    assert [r.name for r in tools["a"].attached_by] == [all_tools.name]
    assert [r.name for r in tools["b"].attached_by] == [subset.name, all_tools.name]
    assert (await get_mcp_server(server.id)).persona_count == 2
    row = next(s for s in await list_mcp_servers() if s.id == server.id)
    assert row.persona_count == 2


# ---------------------------------------------------------------------------
# 5. Admin-control tools
# ---------------------------------------------------------------------------


def test_persona_server_tools_are_registered():
    assert get_admin_tool("list_persona_tools").mutating is False
    for name in ("set_persona_tool", "detach_persona_tool"):
        tool = get_admin_tool(name)
        assert tool is not None and tool.mutating is True, name


@pytest.mark.asyncio
async def test_set_persona_server_tool_declined_attaches_nothing(db):
    admin = await _user(db, "admin")
    persona = await _persona(db)
    server = await _server(db, "a")
    calls: list = []

    async def _decline(tool, args):
        calls.append(tool.name)
        return False

    audit_event_id = uuid.uuid4()
    result = await run_admin_tool(
        get_admin_tool("set_persona_tool"),
        {"persona_id": str(persona.id), "mcp_server_id": str(server.id), "tool_names": None},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=audit_event_id),
        confirm_cb=_decline,
    )
    await _drain()

    assert result.status == "declined"
    assert calls == ["set_persona_tool"]
    assert await db.get(PersonaServer, (persona.id, server.id)) is None
    # The decline is audited (ADMIN_CONFIRM), and nothing ran after it.
    [trace] = await _confirm_traces(db, audit_event_id)
    assert trace.event_type == TraceEventType.ADMIN_CONFIRM
    assert trace.payload["tool"] == "set_persona_tool"
    assert trace.payload["status"] == "declined"
    assert trace.payload["approved"] is False


@pytest.mark.asyncio
async def test_detach_persona_server_tool_declined_detaches_nothing(db):
    admin = await _user(db, "admin")
    persona = await _persona(db)
    server = await _server(db, "a")
    await _attach(db, persona, server, None)

    async def _decline(tool, args):
        return False

    audit_event_id = uuid.uuid4()
    result = await run_admin_tool(
        get_admin_tool("detach_persona_tool"),
        {"persona_id": str(persona.id), "mcp_server_id": str(server.id)},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=audit_event_id),
        confirm_cb=_decline,
    )
    await _drain()

    assert result.status == "declined"
    assert await db.get(PersonaServer, (persona.id, server.id)) is not None
    [trace] = await _confirm_traces(db, audit_event_id)
    assert trace.event_type == TraceEventType.ADMIN_CONFIRM
    assert trace.payload["tool"] == "detach_persona_tool"
    assert trace.payload["status"] == "declined"
    assert trace.payload["approved"] is False


@pytest.mark.asyncio
async def test_set_persona_server_tool_confirmed_attaches_and_list_reads_it(db):
    admin = await _user(db, "admin")
    persona = await _persona(db)
    server = await _server(db, "a", "b")

    result = await run_admin_tool(
        get_admin_tool("set_persona_tool"),
        {"persona_id": str(persona.id), "mcp_server_id": str(server.id), "tool_names": ["a"]},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    listed = await run_admin_tool(
        get_admin_tool("list_persona_tools"),
        {"persona_id": str(persona.id)},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    await _drain()

    assert result.status == "success"
    assert result.payload.tool_names == ["a"]
    assert listed.status == "success"
    assert [i.effective_tool_names for i in listed.payload] == [["a"]]


# ---------------------------------------------------------------------------
# 6. Drifted re-set, concurrency, non-admin,
#    wrapper and local servers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_re_setting_a_drifted_list_is_a_no_op_and_a_changed_one_is_validated(db):
    admin = make_actor(await _user(db, "admin"))
    persona = await _persona(db)
    server = await _server(db, "a", "b")
    # Stored while "gone" was in the manifest; a refresh has since dropped it.
    await _attach(db, persona, server, ["a", "gone"])

    item = await set_persona_server(admin, persona.id, server.id, ["gone", "a"])

    assert item.tool_names == ["a", "gone"]
    assert item.effective_tool_names == ["a"]
    with pytest.raises(ValidationError) as exc:
        await set_persona_server(admin, persona.id, server.id, ["b", "gone"])
    assert "gone" in str(exc.value) and "b," not in str(exc.value)
    rows = (
        await db.execute(
            select(PersonaServer.tool_names).where(PersonaServer.persona_id == persona.id)
        )
    ).all()
    assert [r[0] for r in rows] == [["a", "gone"]]


@pytest.mark.asyncio
async def test_drifted_re_set_writes_no_audit_row(session_factory):
    async with session_factory() as s:
        admin_row = _user_row("admin")
        server = _server_row("a")
        s.add_all([admin_row, server])
        await s.flush()
        persona = Persona(
            name=f"Drift persona-{uuid.uuid4().hex[:8]}",
        )
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, await ensure_model_id(s))
        s.add(PersonaServer(persona_id=persona.id, mcp_server_id=server.id, tool_names=["gone"]))
        await s.commit()
        admin_id, persona_id, server_id = admin_row.id, persona.id, server.id

    item = await set_persona_server(make_actor(admin_row), persona_id, server_id, ["gone"])
    await _drain()

    assert item.tool_names == ["gone"] and item.effective_tool_names == []
    async with session_factory() as s:
        count = (
            await s.execute(select(AdminAction.id).where(AdminAction.admin_user_id == admin_id))
        ).all()
    assert count == []


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [None, ["a"]], ids=["same-value", "different-value"])
async def test_concurrent_first_attaches_of_one_pair_both_succeed(session_factory, second):
    async with session_factory() as s:
        admin_row = _user_row("admin")
        server = _server_row("a", "b")
        s.add_all([admin_row, server])
        await s.flush()
        persona = Persona(
            name=f"Race persona-{uuid.uuid4().hex[:8]}",
        )
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, await ensure_model_id(s))
        await s.commit()
        persona_id, server_id = persona.id, server.id
    admin = make_actor(admin_row)

    results = await asyncio.gather(
        set_persona_server(admin, persona_id, server_id, None),
        set_persona_server(admin, persona_id, server_id, second),
    )
    await _drain()

    assert [r.mcp_server_id for r in results] == [server_id, server_id]
    async with session_factory() as s:
        rows = (
            await s.execute(
                select(PersonaServer.tool_names).where(PersonaServer.persona_id == persona_id)
            )
        ).all()
    assert len(rows) == 1
    assert rows[0][0] in (None, ["a"])


@pytest.mark.asyncio
async def test_new_routes_refuse_a_non_admin(db):
    """The real ``get_admin_user`` gate, decided by the caller's own role."""
    user = await _user(db, "user")
    persona = await _persona(db)
    server = await _server(db, "a")
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override
    base = f"/api/admin/personas/{persona.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        codes = [
            (await client.get(f"{base}/servers")).status_code,
            (await client.get(f"{base}/attachable-servers")).status_code,
            (
                await client.put(f"{base}/servers/{server.id}", json={"tool_names": None})
            ).status_code,
            (await client.delete(f"{base}/servers/{server.id}")).status_code,
        ]
    assert codes == [403, 403, 403, 403]
    assert await db.get(PersonaServer, (persona.id, server.id)) is None


@pytest.mark.asyncio
async def test_local_server_null_follows_its_declared_manifest_and_a_list_intersects(db):
    admin = make_actor(await _user(db, "admin"))
    user = await _user(db)
    p_all = await _persona(db)
    p_list = await _persona(db)
    for p in (p_all, p_list):
        await connect(db, user.id, p.id)
    server = await _local_server(db, "l1", "l2")

    item = await set_persona_server(admin, p_all.id, server.id, None)
    assert item.manifest_tool_names == ["l1", "l2"] and item.kind == "local"
    with pytest.raises(ValidationError):
        await set_persona_server(admin, p_list.id, server.id, ["l1", "nope"])
    await set_persona_server(admin, p_list.id, server.id, ["l2"])
    assert await attached_tools_for_user(user.id, db) == {server.id: {"l1", "l2"}}

    await set_persona_server(admin, p_all.id, server.id, ["l1"])
    local = await db.get(LocalMcpServer, server.id)
    local.declared_manifest = _manifest("l1")  # l2 leaves the manifest
    await db.flush()
    assert await attached_tools_for_user(user.id, db) == {server.id: {"l1"}}


@pytest.mark.asyncio
async def test_wrapper_server_null_follows_its_enabled_operations_and_a_list_intersects(db):
    admin = make_actor(await _user(db, "admin"))
    user = await _user(db)
    p_all = await _persona(db)
    p_list = await _persona(db)
    for p in (p_all, p_list):
        await connect(db, user.id, p.id)
    server = await _wrapper_server(db, "get_order", "list_orders", disabled="delete_order")

    item = await set_persona_server(admin, p_all.id, server.id, None)
    assert item.manifest_tool_names == ["get_order", "list_orders"]
    with pytest.raises(ValidationError):
        await set_persona_server(admin, p_list.id, server.id, ["delete_order"])
    await set_persona_server(admin, p_list.id, server.id, ["get_order"])

    assert await attached_tools_for_user(user.id, db) == {server.id: {"get_order", "list_orders"}}
    await db.execute(
        delete(PersonaServer).where(
            PersonaServer.persona_id == p_all.id, PersonaServer.mcp_server_id == server.id
        )
    )
    await db.flush()
    assert await attached_tools_for_user(user.id, db) == {server.id: {"get_order"}}
