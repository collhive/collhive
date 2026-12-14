"""Built-in tools (decision 2026-10-20): the seeded server, its
synthesised manifest, attach/profile validation, the chokepoint with an
in-process dispatch (gate, profile deny, audit rows, the read-only ceiling),
``download_file`` end to end through a persona's run, the admin routes and
Admin Assistant tools, and the refusals that keep the server code-defined.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import PersonaSubagent
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.builtin_tools.media_types import ALLOWED_FILE_TYPES
from backend.builtin_tools.registry import builtin_manifest
from backend.constants import BYTES_PER_MB
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AttachmentOrigin,
    AuditStepStatus,
    BuiltinTool,
    McpServerKind,
    TraceEventType,
)
from backend.db.models.configuration import BuiltinToolSetting, McpServer
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.personas import PersonaServer
from backend.db.seed import seed_builtin_server
from backend.environments.context import OutputCollector, output_collector
from backend.main import create_app
from backend.mcp_client.mutating import infer_mutating
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.rbac.enforce import check_tool_access
from backend.schemas.security_profiles import (
    SecurityProfileCreate,
    SecurityProfileToolEntryIn,
)
from backend.services import builtin_tools as svc
from backend.services import mcp_servers as mcp_svc
from backend.services import persona_servers
from backend.services import security_profiles as profiles_svc
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    ensure_model_id,
    make_persona,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_environment_sessions_persona import (
    _call,
    _script,
    _tool_returns,
)
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

pytestmark = pytest.mark.asyncio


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


class World:
    admin: Any
    user: Any
    persona: Any
    server: McpServer


async def _world(db: AsyncSession, *, attach: list[str] | None | bool = None) -> World:
    """An admin, a user connected to a persona, and the built-in server.
    *attach*: ``None`` attaches every tool, a list those tools, ``False`` nothing."""
    w = World()
    w.admin = await make_user(db, is_admin=True)
    w.user = await make_user(db)
    w.persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, w.user.id, w.persona.id)
    w.server = await svc.ensure_builtin_server(db)
    if attach is not False:
        await attach_server(db, w.persona.id, w.server.id, attach)
    await db.flush()
    return w


async def _turn(
    db: AsyncSession,
    w: World,
    model: FunctionModel,
    collector: OutputCollector | None = None,
    *,
    user_id: uuid.UUID | None = None,
) -> tuple[Any, uuid.UUID, OutputCollector]:
    collector = collector if collector is not None else OutputCollector()
    audit_event_id = uuid.uuid4()

    async def _resolve(model_id, _db):
        return model

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        output_collector(collector),
    ):
        result = await PersonaSubagent(w.persona.id, None).run(
            user_id=user_id or w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="make me a file",
            db=db,
        )
    await drain_pending_writes()
    return result, audit_event_id, collector


_CSV = {"filename": "report", "extension": "csv", "content": "a,b\n1,2\n"}


# --- the server row -------------------------------------------------------------------------------


async def test_seed_creates_one_enabled_server_attached_to_no_persona_and_is_idempotent(db):
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    first = await svc.ensure_builtin_server(db)
    second = await svc.ensure_builtin_server(db)
    assert first.id == second.id
    assert (first.kind, first.enabled, first.base_url) == (McpServerKind.BUILTIN, True, None)
    assert first.display_name == "Built-in tools"
    count = (
        await db.execute(
            select(func.count()).select_from(McpServer).where(McpServer.kind == "builtin")
        )
    ).scalar_one()
    assert count == 1
    attached = (
        await db.execute(
            text("SELECT count(*) FROM persona_servers WHERE mcp_server_id = :s"),
            {"s": first.id},
        )
    ).scalar_one()
    assert attached == 0 and persona.id is not None


async def test_the_boot_seed_never_resets_an_admins_disable(db):
    server = await svc.ensure_builtin_server(db)
    admin = await make_user(db, is_admin=True)
    await mcp_svc.disable_mcp_server(make_actor(admin), server.id)
    with patch("backend.db.seed.AsyncSessionLocal", lambda: _Same(db)):
        await seed_builtin_server()
    await db.refresh(server)
    assert server.enabled is False


class _Same:
    """An ``AsyncSessionLocal()`` stand-in that hands back the test session."""

    def __init__(self, session):
        self._s = session

    async def __aenter__(self):
        return self._s

    async def __aexit__(self, *a):
        return False


async def test_a_taken_name_does_not_stop_the_seed(db):
    db.add(
        McpServer(
            display_name="BUILT-IN TOOLS",  # case-insensitive collision
            base_url="https://example.com/mcp",
            kind="native_mcp",
        )
    )
    await db.flush()
    server = await svc.ensure_builtin_server(db)
    assert server.display_name == "Built-in tools (2)" and server.kind == "builtin"


async def test_the_schema_allows_at_most_one_builtin_row(db):
    await svc.ensure_builtin_server(db)
    db.add(McpServer(display_name=f"x {uuid.uuid4().hex[:8]}", kind="builtin"))
    with pytest.raises(IntegrityError):
        await db.flush()


async def test_manifest_is_synthesised_from_the_registry_and_matches_the_enum(db):
    server = await svc.ensure_builtin_server(db)
    manifest = await resolve_server_manifest(db, server)
    assert manifest == builtin_manifest()
    assert [t["name"] for t in manifest["tools"]] == [t.value for t in BuiltinTool]
    assert server.capability_manifest is None  # never stored


async def test_tools_are_classified_read_only(db):
    server = await svc.ensure_builtin_server(db)
    assert await infer_mutating(db, server.id, "download_file") is False
    assert await infer_mutating(db, server.id, "nope") is None


# --- attach / profile validation ------------------------------------------------------------------


async def test_attach_validates_tool_names_against_the_enum(db):
    w = await _world(db, attach=False)
    actor = make_actor(w.admin)
    with pytest.raises(ValidationError, match="Not in the manifest.*made_up"):
        await persona_servers.set_persona_server(actor, w.persona.id, w.server.id, ["made_up"])
    item = await persona_servers.set_persona_server(
        actor, w.persona.id, w.server.id, ["download_file"]
    )
    assert item.tool_names == ["download_file"]


async def test_builtin_attach_all_saves_the_explicit_current_tools_never_null(db):
    """``None`` for the built-in kind is
    expanded to the registry as it is now; a later registry entry is not
    granted to the stored list."""
    w = await _world(db, attach=False)
    actor = make_actor(w.admin)
    every = sorted(t.value for t in BuiltinTool)
    whole = await persona_servers.set_persona_server(actor, w.persona.id, w.server.id, None)
    assert whole.tool_names == every
    stored = (await db.get(PersonaServer, (w.persona.id, w.server.id))).tool_names
    assert sorted(stored) == every
    # Re-attaching "all" is the same stored value: a no-op.
    again = await persona_servers.set_persona_server(actor, w.persona.id, w.server.id, None)
    assert again.tool_names == every
    # A stored list does not follow the manifest: narrow it, and a tool outside
    # it (standing in for one added to the registry later) is not effective.
    narrow = await persona_servers.set_persona_server(
        actor, w.persona.id, w.server.id, ["download_file"]
    )
    assert narrow.effective_tool_names == ["download_file"]
    assert "list_my_skills" in narrow.manifest_tool_names


async def test_non_builtin_attach_all_still_stores_null(db):
    w = await _world(db, attach=False)
    actor = make_actor(w.admin)
    other = McpServer(
        display_name=f"Native {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        capability_manifest={"tools": [{"name": "t1", "inputSchema": {"type": "object"}}]},
    )
    db.add(other)
    await db.flush()
    item = await persona_servers.set_persona_server(actor, w.persona.id, other.id, None)
    assert item.tool_names is None


async def test_a_profile_tool_entry_must_name_a_builtin_tool(db):
    w = await _world(db, attach=False)
    actor = make_actor(w.admin)
    other = await svc.ensure_builtin_server(db)
    bad = SecurityProfileCreate(
        name="p1",
        tools=[SecurityProfileToolEntryIn(mcp_server_id=other.id, mcp_tool="nope", effect="deny")],
    )
    with pytest.raises(ValidationError, match="Not a built-in tool: nope"):
        await profiles_svc.create_security_profile(actor, bad)
    ok = SecurityProfileCreate(
        name="p2",
        tools=[
            SecurityProfileToolEntryIn(
                mcp_server_id=other.id, mcp_tool="download_file", effect="deny"
            )
        ],
    )
    created = await profiles_svc.create_security_profile(actor, ok)
    assert created.tools[0].mcp_tool == "download_file"
    # An update goes through the same validation.
    with pytest.raises(ValidationError, match="Not a built-in tool"):
        await profiles_svc.update_security_profile(
            actor,
            created.id,
            profiles_svc.SecurityProfileUpdate(
                tools=[
                    SecurityProfileToolEntryIn(
                        mcp_server_id=other.id, mcp_tool="bogus", effect="deny"
                    )
                ]
            ),
        )


# --- the chokepoint ----------------------------------------------------------------------------


async def test_download_file_runs_through_the_chokepoint_and_delivers_the_file(db):
    w = await _world(db)
    model, seen = _script(_call("download_file", **_CSV), ModelResponse(parts=[TextPart("Done.")]))
    result, audit_id, collector = await _turn(db, w, model)

    assert [f.name for f in collector.files] == ["report.csv"]
    assert collector.files[0].media_type == "text/csv"
    assert collector.files[0].data == b"a,b\n1,2\n"
    # The model was offered the tool and got a small result, not the content.
    assert "download_file" in {t.name for t in seen[0][1].function_tools}
    [tool_return] = _tool_returns(seen[1][0])
    assert tool_return["status"] == "delivered" and "content" not in tool_return

    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    [step] = steps
    assert (step.status, step.mcp_server, step.mcp_tool) == (
        AuditStepStatus.SUCCESS,
        w.server.display_name,
        "download_file",
    )
    events = (
        (
            await db.execute(
                select(AgentTraceEvent.event_type).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    for expected in (
        TraceEventType.RBAC_CHECK,
        TraceEventType.TOOL_SELECTED,
        TraceEventType.TOOL_CALLED,
        TraceEventType.TOOL_RESULT,
    ):
        assert expected in events
    # No identity is proxied for an in-process tool.
    assert TraceEventType.IDENTITY_PROXIED not in events
    assert result is not None


async def test_not_attached_means_not_offered_and_not_callable(db):
    w = await _world(db, attach=False)
    model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
    await _turn(db, w, model)
    assert "download_file" not in {t.name for t in seen[0][1].function_tools}
    decision = await check_tool_access(w.user.id, w.persona.id, (w.server.id, "download_file"), db)
    assert not decision


async def test_a_disabled_server_offers_nothing(db):
    w = await _world(db)
    await mcp_svc.disable_mcp_server(make_actor(w.admin), w.server.id)
    model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
    await _turn(db, w, model)
    assert "download_file" not in {t.name for t in seen[0][1].function_tools}


async def test_a_security_profile_deny_applies_to_builtin_tools(db):
    w = await _world(db)
    actor = make_actor(w.admin)
    profile = await profiles_svc.create_security_profile(
        actor,
        SecurityProfileCreate(
            name="no-download",
            tools=[
                SecurityProfileToolEntryIn(
                    mcp_server_id=w.server.id, mcp_tool="download_file", effect="deny"
                )
            ],
        ),
    )
    await profiles_svc.set_user_security_profile(actor, w.user.id, profile.id)
    decision = await check_tool_access(w.user.id, w.persona.id, (w.server.id, "download_file"), db)
    assert not decision and decision.denied_by == "profile"
    model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
    await _turn(db, w, model)
    assert "download_file" not in {t.name for t in seen[0][1].function_tools}


async def test_a_profile_denying_the_whole_server_applies_too(db):
    w = await _world(db)
    actor = make_actor(w.admin)
    from backend.schemas.security_profiles import SecurityProfileServerEntryIn

    profile = await profiles_svc.create_security_profile(
        actor,
        SecurityProfileCreate(
            name="no-builtin",
            servers=[SecurityProfileServerEntryIn(mcp_server_id=w.server.id, effect="deny")],
        ),
    )
    await profiles_svc.set_user_security_profile(actor, w.user.id, profile.id)
    decision = await check_tool_access(w.user.id, w.persona.id, (w.server.id, "download_file"), db)
    assert not decision


async def test_a_refusal_reaches_the_model_as_a_tool_error_and_stores_nothing(db):
    w = await _world(db)
    model, seen = _script(
        _call("download_file", filename="x", extension="exe", content="MZ"),
        _call("download_file", **_CSV),
        ModelResponse(parts=[TextPart("Done.")]),
    )
    _, audit_id, collector = await _turn(db, w, model)
    # The model read the refusal and corrected itself.
    retry_texts = str(seen[1][0])
    assert "extension 'exe' is not supported" in retry_texts
    assert [f.name for f in collector.files] == ["report.csv"]
    statuses = (
        (
            await db.execute(
                select(AuditToolCallStep.status)
                .where(AuditToolCallStep.audit_tool_call_id == audit_id)
                .order_by(AuditToolCallStep.position)
            )
        )
        .scalars()
        .all()
    )
    assert statuses == [AuditStepStatus.ERROR, AuditStepStatus.SUCCESS]


async def test_the_size_limit_setting_is_enforced_end_to_end(db):
    w = await _world(db)
    actor = make_actor(w.admin)
    big = "a" * (2 * BYTES_PER_MB)
    # Default 25 MB: 2 MB is fine.
    model, _ = _script(
        _call("download_file", filename="big", extension="txt", content=big),
        ModelResponse(parts=[TextPart("ok")]),
    )
    _, _, ok = await _turn(db, w, model)
    assert len(ok.files) == 1 and ok.files[0].size == 2 * BYTES_PER_MB
    # The admin lowers it to 1 MB: the same call is now refused, nothing stored.
    await svc.update_builtin_tool_settings(actor, "download_file", {"max_file_mb": 1})
    model, seen = _script(
        _call("download_file", filename="big", extension="txt", content=big),
        ModelResponse(parts=[TextPart("too big")]),
    )
    _, _, refused = await _turn(db, w, model)
    assert refused.files == []
    assert "file too large: 2.0 MB, limit 1 MB" in str(seen[1][0])


async def test_the_read_only_ceiling_does_not_block_the_download_tool(db):
    w = await _world(db)
    model, _ = _script(_call("download_file", **_CSV), ModelResponse(parts=[TextPart("ok")]))
    async with ceiling_context("read_only"):
        _, audit_id, collector = await _turn(db, w, model)
    assert [f.name for f in collector.files] == ["report.csv"]
    denied = (
        await db.execute(
            select(func.count())
            .select_from(AgentTraceEvent)
            .where(
                AgentTraceEvent.audit_event_id == audit_id,
                AgentTraceEvent.event_type == TraceEventType.AUTONOMY_DENIED,
            )
        )
    ).scalar_one()
    assert denied == 0


async def test_without_a_collector_the_model_is_told_the_file_cannot_be_delivered(db):
    from pydantic_ai import ModelRetry

    from backend.builtin_tools.dispatch import dispatch_builtin_tool

    w = await _world(db)
    with pytest.raises(ModelRetry, match="cannot be handed over here"):
        await dispatch_builtin_tool(db, "download_file", dict(_CSV), user_id=w.user.id)


# --- settings / admin service -----------------------------------------------------------------


async def test_settings_default_validate_and_audit(db):
    w = await _world(db)
    actor = make_actor(w.admin)
    listing = await svc.list_builtin_tools()
    tool = next(t for t in listing.tools if t.name == "download_file")
    assert tool.settings == {"max_file_mb": 25}
    assert tool.read_only is True and tool.persona_count == 1
    assert tool.settings_schema["properties"]["max_file_mb"]["minimum"] == 1
    assert tool.settings_schema["properties"]["max_file_mb"]["maximum"] == 64
    assert listing.enabled is True and listing.server_id == w.server.id

    for bad in ({"max_file_mb": 0}, {"max_file_mb": 65}, {"max_file_mb": "x"}, {"bogus": 1}):
        with pytest.raises(ValidationError):
            await svc.update_builtin_tool_settings(actor, "download_file", bad)
    assert await db.get(BuiltinToolSetting, "download_file") is None  # nothing written

    with patch("backend.services.builtin_tools.write_admin_action") as audit:
        updated = await svc.update_builtin_tool_settings(
            actor, "download_file", {"max_file_mb": 64}
        )
    assert updated.tools[0].settings == {"max_file_mb": 64}
    with pytest.raises(NotFoundError):
        await svc.update_builtin_tool_settings(actor, "nope", {})

    audit.assert_called_once()
    kwargs = audit.call_args.kwargs
    assert kwargs["action_type"] == AdminActionType.BUILTIN_TOOL_SETTINGS_UPDATED
    assert kwargs["admin_user_id"] == w.admin.id
    assert kwargs["confirmed_payload"] == {
        "tool": "download_file",
        "previous": {"max_file_mb": 25},
        "settings": {"max_file_mb": 64},
    }
    assert kwargs["tables_written"] == ["builtin_tool_settings"]


async def test_an_invalid_stored_value_falls_back_to_the_defaults(db):
    await svc.ensure_builtin_server(db)
    db.add(BuiltinToolSetting(tool="download_file", settings={"max_file_mb": 5000}))
    await db.flush()
    assert (await svc.get_settings(db, BuiltinTool.DOWNLOAD_FILE)).max_file_mb == 25


async def test_persona_count_follows_a_named_attachment(db):
    w = await _world(db, attach=["download_file"])
    listing = await svc.list_builtin_tools()
    assert listing.tools[0].persona_count == 1
    await persona_servers.detach_persona_server(make_actor(w.admin), w.persona.id, w.server.id)
    assert (await svc.list_builtin_tools()).tools[0].persona_count == 0


async def test_the_server_cannot_be_edited_deleted_refreshed_or_probed(db):
    w = await _world(db)
    actor = make_actor(w.admin)
    from backend.schemas.mcp_servers import McpServerPatch

    with pytest.raises(ValidationError, match="built-in tools server"):
        await mcp_svc.update_mcp_server(actor, w.server.id, McpServerPatch(display_name="Hacked"))
    with pytest.raises(ValidationError, match="built-in tools server"):
        await mcp_svc.update_mcp_server(
            actor, w.server.id, McpServerPatch(base_url="https://evil.example/mcp")
        )
    with pytest.raises(ConflictError, match="built-in tools server"):
        await mcp_svc.delete_mcp_server(actor, w.server.id)
    with pytest.raises(ValidationError, match="built-in tools server"):
        await mcp_svc.refresh_manifest(w.server.id)
    probe = mcp_svc.probe_refusal(mcp_svc.mcp_server_to_response(w.server))
    assert probe is not None and "built-in tools server" in str(probe)
    # Enable / disable stay available.
    assert (await mcp_svc.disable_mcp_server(actor, w.server.id)).enabled is False
    assert (await mcp_svc.enable_mcp_server(actor, w.server.id)).enabled is True


# --- REST + Admin Assistant ---------------------------------------------------------------------


def _app(user, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


_BASE = "/api/admin/tools/built-in"


async def test_rest_routes_are_admin_only(db):
    user = await make_user(db)
    async with _client(_app(user, admin=False)) as client:
        assert (await client.get(_BASE)).status_code == 403
        r = await client.put(f"{_BASE}/download_file/settings", json={"settings": {}})
        assert r.status_code == 403


async def test_rest_list_and_update_status_codes(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        listing = await client.get(_BASE)
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["enabled"] is True
        assert [t["name"] for t in body["tools"]] == [t.value for t in BuiltinTool]
        assert body["tools"][0]["settings"] == {"max_file_mb": 25}

        ok = await client.put(
            f"{_BASE}/download_file/settings", json={"settings": {"max_file_mb": 40}}
        )
        assert ok.status_code == 200 and ok.json()["tools"][0]["settings"] == {"max_file_mb": 40}
        bad = await client.put(
            f"{_BASE}/download_file/settings", json={"settings": {"max_file_mb": 0}}
        )
        assert bad.status_code == 422 and "max_file_mb" in bad.json()["detail"]
        missing = await client.put(f"{_BASE}/nope/settings", json={"settings": {}})
        assert missing.status_code == 404

        # The generic server routes refuse to edit or delete it; enable/disable work.
        server_id = body["server_id"]
        patched = await client.patch(
            f"/api/admin/tools/mcp-servers/{server_id}", json={"display_name": "x"}
        )
        assert patched.status_code == 422
        deleted = await client.delete(f"/api/admin/tools/mcp-servers/{server_id}")
        assert deleted.status_code == 409
        refreshed = await client.post(f"/api/admin/tools/mcp-servers/{server_id}/refresh")
        assert refreshed.status_code == 400
        probed = await client.post(f"/api/admin/tools/mcp-servers/{server_id}/test")
        assert probed.status_code == 400
        disabled = await client.post(f"/api/admin/tools/mcp-servers/{server_id}/disable")
        assert disabled.status_code == 200 and disabled.json()["enabled"] is False
        assert (await client.get(_BASE)).json()["enabled"] is False


def _ctx() -> AdminToolAuditCtx:
    return AdminToolAuditCtx(audit_event_id=uuid.uuid4())


async def test_admin_assistant_reads_freely_and_writes_only_after_confirm(db):
    admin = await make_user(db, is_admin=True)
    actor = make_actor(admin)
    listed = await run_admin_tool(
        get_admin_tool("list_builtin_tools"), {}, actor=actor, audit_ctx=_ctx()
    )
    assert listed.status == "success"

    update = get_admin_tool("update_builtin_tool_settings")
    assert update.mutating is True

    async def decline(_tool, _args):
        return False

    declined = await run_admin_tool(
        update,
        {"tool": "download_file", "settings": {"max_file_mb": 50}},
        actor=actor,
        audit_ctx=_ctx(),
        confirm_cb=decline,
    )
    assert declined.status == "declined"
    assert (await svc.get_settings(db, BuiltinTool.DOWNLOAD_FILE)).max_file_mb == 25

    async def approve(_tool, _args):
        return True

    done = await run_admin_tool(
        update,
        {"tool": "download_file", "settings": {"max_file_mb": 50}},
        actor=actor,
        audit_ctx=_ctx(),
        confirm_cb=approve,
    )
    assert done.status == "success"
    assert (await svc.get_settings(db, BuiltinTool.DOWNLOAD_FILE)).max_file_mb == 50


# --- the download route serves what the tool stores safely --------------------------------------

_BINARY_SAMPLES = {
    "pdf": b"%PDF-1.4 x",
    "png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 8,
    "jpg": b"\xff\xd8\xff\xe0" + b"\x00" * 8,
    "jpeg": b"\xff\xd8\xff\xe0" + b"\x00" * 8,
    "gif": b"GIF89a" + b"\x00" * 8,
    "webp": b"RIFF\x00\x00\x00\x00WEBPVP8 ",
    "zip": b"PK\x03\x04" + b"\x00" * 8,
    "gz": b"\x1f\x8b\x08" + b"\x00" * 8,
    "xlsx": b"PK\x03\x04" + b"\x00" * 8,
    "docx": b"PK\x03\x04" + b"\x00" * 8,
    "pptx": b"PK\x03\x04" + b"\x00" * 8,
}
_TEXT_SAMPLES = {
    "html": "<!doctype html><script>alert(1)</script>",
    "htm": "<html><script>alert(1)</script></html>",
    "svg": '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    "xml": "<?xml version='1.0'?><a/>",
    "js": "alert(1)",
}
_RASTER = {"png", "jpg", "jpeg", "gif", "webp"}


def _download_client(user) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize("extension", sorted(ALLOWED_FILE_TYPES))
async def test_every_allowlisted_type_is_served_safely_and_only_to_its_owner(db, extension):
    """Whatever the tool stores, the route serves it as an attachment with
    ``nosniff`` — only a raster image whose bytes really are that image is
    shown inline — and a stranger gets a 404."""
    import base64

    from backend.builtin_tools.base import BuiltinToolContext
    from backend.builtin_tools.download_file import DownloadFileSettings, download_file
    from backend.db.models.conversations import Conversation
    from backend.services._conversations_persistence import (
        persist_assistant_message,
        persist_message_attachments,
        persist_user_message,
    )

    owner = await make_user(db)
    stranger = await make_user(db)
    conv = Conversation(user_id=owner.id)
    db.add(conv)
    await db.flush()

    collector = OutputCollector()
    ctx = BuiltinToolContext(user_id=owner.id, settings=DownloadFileSettings(), collector=collector)
    if extension in _BINARY_SAMPLES:
        args = {
            "filename": "f",
            "extension": extension,
            "content": base64.b64encode(_BINARY_SAMPLES[extension]).decode(),
            "encoding": "base64",
        }
    else:
        args = {
            "filename": "f",
            "extension": extension,
            "content": _TEXT_SAMPLES.get(extension, "x"),
        }
    await download_file(ctx, args)
    [file] = collector.files

    await persist_user_message(db, conv, "make me a file")
    reply = await persist_assistant_message(db, conv, "done")
    [att] = await persist_message_attachments(
        db,
        reply,
        [(file.data, file.media_type, file.name)],
        owner.id,
        origin=AttachmentOrigin.SANDBOX_OUTPUT,
    )

    url = f"/api/conversations/{conv.id}/attachments/{att.id}"
    async with _download_client(owner) as client:
        response = await client.get(url)
    assert response.status_code == 200
    assert response.content == file.data
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    disposition = response.headers["content-disposition"]
    if extension in _RASTER:
        assert disposition.startswith("inline;")
    else:
        assert disposition.startswith("attachment;"), disposition
        # Never served under its own renderable type.
        served = response.headers["content-type"].split(";")[0]
        assert served in {
            "application/octet-stream",
            "text/plain",
            "text/csv",
            "application/pdf",
        } or (served.startswith("application/vnd.openxml"))
    async with _download_client(stranger) as client:
        assert (await client.get(url)).status_code == 404


# --- the file's content is never recorded -----------------------------------------------------

_MARKER = "LEAK-MARKER-SALARY-ROW"


def _stream_text(events: list) -> str:
    return json.dumps(events, default=str)


async def test_the_content_is_in_no_record_stream_or_later_prompt(db):
    """The content of a ``download_file`` call is the user's data: it reaches the handler and
    nothing else. Tested on the streams —
    the trace frames sent to the client, ``audit_trace_events``,
    ``audit_tool_call_steps``, the result's calls (what the turn-level
    ``audit_tool_calls`` row and the synthesis prompts read) — and on the
    tools-free regeneration request the repeat-call guard makes after three
    identical calls, which renders each call's ``Arguments``."""
    from backend.telemetry import writer

    w = await _world(db)
    content = _MARKER + "," + "x" * 5000
    same = {"filename": "salaries", "extension": "csv", "content": content}
    refused = {"filename": "salaries", "extension": "exe", "content": content}
    model, seen = _script(
        _call("download_file", **refused),  # an error path record
        _call("download_file", **same),
        _call("download_file", **same),  # replayed
        _call("download_file", **same),  # ends the loop -> tools-free regeneration
        ModelResponse(parts=[TextPart("Done.")]),
    )
    frames: list[dict] = []

    async def stream_cb(event_type, sequence, actor, payload, ts=None):
        frames.append({"type": str(event_type), "actor": actor, "payload": payload})

    token = writer._trace_stream_cb.set(stream_cb)
    try:
        result, audit_id, collector = await _turn(db, w, model)
        await asyncio.sleep(0)
    finally:
        writer._trace_stream_cb.reset(token)

    # The file itself was delivered, once (the refused call stored nothing).
    assert [f.name for f in collector.files] == ["salaries.csv"]
    assert collector.files[0].data.decode().startswith(_MARKER)

    # 1. The streamed trace frames (Detailed View / DEBUG), tool_called included.
    assert any(f["type"].endswith("TOOL_CALLED") or "tool_called" in f["type"] for f in frames)
    assert _MARKER not in _stream_text(frames)
    # 2. Persisted trace events and step rows.
    events = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert _MARKER not in _stream_text([e.payload for e in events])
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(steps) >= 3
    assert _MARKER not in _stream_text([s.arguments for s in steps])
    recorded = steps[0].arguments
    assert recorded["filename"] == "salaries" and recorded["content_chars"] == len(content)
    assert len(recorded["content_sha256"]) == 64 and "content" not in recorded
    # 3. What the turn-level audit row and the synthesis prompts read.
    assert result.calls
    assert _MARKER not in _stream_text([c.arguments for c in result.calls])
    assert _MARKER not in _stream_text(result.arguments)
    # 4. The regeneration request (tools-free) carries no content.
    regenerated = [m for m, info in seen if not info.function_tools]
    assert regenerated, "the repeat-call guard did not end the loop"
    assert _MARKER not in str(regenerated)


async def test_different_contents_are_not_one_repeat(db):
    """The repeat-call key is the RAW arguments: two files of one name with
    different content are two calls, never a replayed repeat."""
    w = await _world(db)
    a = {"filename": "r", "extension": "txt", "content": "first"}
    b = {"filename": "r", "extension": "txt", "content": "second"}
    model, _ = _script(
        _call("download_file", **a),
        _call("download_file", **b),
        ModelResponse(parts=[TextPart("Done.")]),
    )
    _, _, collector = await _turn(db, w, model)
    assert [f.data for f in collector.files] == [b"first", b"second"]
