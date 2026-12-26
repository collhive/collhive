"""The settings layer of a tool's live view, over the real database and services: a service's
``stream`` block (import, preview, the version freezing it, the build check, export of the
EFFECTIVE settings), the admin's per-tool switch (on or off over the definition, kept across
versions, code services may set only it, a stdio MCP service has none), the limits and the daemon
statement, and an environment's per-tool flag with its limits and the ``definition_schema: 2``
workspace export. The runner is the in-memory fake; nothing streams yet."""

from __future__ import annotations

import io
import os
import uuid
import zipfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import orchestrator
from backend.constants import SERVICE_STREAMING_FLAG_MIN_CONTEXT_API
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.services import ServiceRevision, ServiceToolSetting
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.schemas.service_stream import ServiceStreamDefinition
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import definitions, service_tool_settings
from backend.services import execution_environments as environments
from backend.services import tool_services as svc
from backend.services.errors import ValidationError
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    ServiceRunner,
    finish_revision,
    make_service_world,
    setting_body,
    tool_spec,
    use_service_runner,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_definitions_api import (
    _DEFS,
    _SERVICES,
    _app,
    _client,
    _service_yaml,
    _service_zip,
    _unzip,
    _upload,
)
from backend.tests.integration.test_service_extraction import ExtractionRunner
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
WEB = {"name": "chrome", "command": ["chrome"], "ready": {"port": 9222}}
STREAM = {"tools": ["search"]}
LOOKUP = tool_spec("lookup")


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


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def rows(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [SimpleNamespace(**c) for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.service_tool_settings.write_admin_action", recorder),
        patch("backend.services.definitions.write_admin_action", recorder),
        patch("backend.services.execution_environments.write_admin_action", recorder),
    ):
        yield recorder


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def _document(**changes: Any) -> dict:
    document = _service_yaml(
        pip_packages=[],
        npm_packages=[],
        network_allowlist=[],
        auth_type="none",
        credential_scope="per_user",
        credential_scheme="bearer",
    )
    document.pop("secrets", None)
    document.update(changes)
    if "stream" in changes:
        document["requires"] = {**document["requires"], "context_api": 4}
    return document


def _yaml_of(exported) -> dict:
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as caught:
        await coro
    assert caught.value.status_code == 422
    return caught.value.detail


def _by_name(response, name: str):
    return next(t for t in response.tools if t.name == name)


# --- import, preview, the version ---------------------------------------------------------------


@pytest_asyncio.fixture
async def admin(db):
    return await make_user(db, is_admin=True)


@pytest.mark.asyncio
async def test_an_imported_stream_block_is_previewed_stored_and_frozen_on_the_version(
    db, admin, audit
):
    document = _document(stream={"tools": ["search"], "max_fps": 5, "max_frame_bytes": 65536})
    async with _client(_app(admin)) as client:
        shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
        assert shown.status_code == 200, shown.text
        assert shown.json()["needs"]["live_view_tools"] == ["search"]
        imported = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(document)))
        assert imported.status_code == 201, imported.text
        server_id = imported.json()["server_id"]
        got = (await client.get(f"{_SERVICES}/{server_id}")).json()
        plain = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(_document())),
            data={"display_name": "Plain"},
        )
        plain_got = (await client.get(f"{_SERVICES}/{plain.json()['server_id']}")).json()
    assert got["stream"] == {"tools": ["search"], "kinds": ["video", "text"]}
    assert (got["stream_max_fps"], got["stream_max_frame_bytes"]) == (5, 65536)
    assert got["stream_daemon_safe"] is False
    # An ordinary definition leaves the defaults.
    assert plain_got["stream"] is None
    assert (plain_got["stream_max_fps"], plain_got["stream_max_frame_bytes"]) == (10, 524288)
    revisions = (
        (
            await db.execute(
                select(ServiceRevision).where(ServiceRevision.service_id == uuid.UUID(server_id))
            )
        )
        .scalars()
        .all()
    )
    assert [r.stream for r in revisions] == [{"tools": ["search"], "kinds": ["video", "text"]}]


@pytest.mark.asyncio
async def test_a_stream_block_with_daemons_is_refused_unless_daemon_safe(db, admin):
    daemons = [WEB]
    unsafe = _service_zip(_document(stream=STREAM, daemons=daemons))
    safe = _service_zip(_document(stream={**STREAM, "daemon_safe": True}, daemons=daemons))
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{route}", files=_upload(unsafe))
            assert refused.status_code == 422, (route, refused.text)
            detail = refused.json()["detail"]
            assert (detail["code"], detail["field"]) == ("definition_invalid", "stream.daemon_safe")
        imported = await client.post(f"{_DEFS}/import", files=_upload(safe))
        assert imported.status_code == 201, imported.text
        got = (await client.get(f"{_SERVICES}/{imported.json()['server_id']}")).json()
    assert got["stream_daemon_safe"] is True and got["daemons"][0]["name"] == "chrome"


@pytest.mark.asyncio
async def test_a_stdio_service_cannot_import_a_live_view(db, admin):
    document = _document(stream=STREAM, runtime="stdio_mcp", entry="launch.yaml")
    launch = 'package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n'
    zipped = _service_zip(document, entry="launch.yaml", code=launch)
    async with _client(_app(admin)) as client:
        refused = await client.post(f"{_DEFS}/import", files=_upload(zipped))
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "live_view_unsupported"


# --- the admin's switch ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_switch_turns_a_tool_on_or_off_over_the_definition_and_is_audited(
    db, runner, audit
):
    world = await make_service_world(db, runner, stream=ServiceStreamDefinition(**STREAM))
    sid, admin = world.service.id, world.admin
    # (the world's revision lists one tool; add a second the definition does not name)
    await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL, LOOKUP],
        minutes=2,
        publish=True,
        stream=world.service.stream,
    )
    fresh = await svc.get_service(sid)
    search, lookup = _by_name(fresh, "search"), _by_name(fresh, "lookup")
    assert (search.streams, search.streams_by_definition, search.live_view_override) == (
        True,
        True,
        None,
    )
    assert (lookup.streams, lookup.streams_by_definition) == (False, False)

    # Off over the definition's own list...
    off = await service_tool_settings.set_setting(
        admin, sid, "search", setting_body(live_view=False)
    )
    assert off.live_view is False
    # ...and on for a tool the definition does not name.
    await service_tool_settings.set_setting(admin, sid, "lookup", setting_body(live_view=True))
    fresh = await svc.get_service(sid)
    search, lookup = _by_name(fresh, "search"), _by_name(fresh, "lookup")
    assert (search.streams, search.live_view_override, search.streams_by_definition) == (
        False,
        False,
        True,
    )
    assert (lookup.streams, lookup.live_view_override, lookup.streams_by_definition) == (
        True,
        True,
        False,
    )
    assert {s.tool_name: s.live_view for s in await service_tool_settings.list_settings(sid)} == {
        "search": False,
        "lookup": True,
    }

    first, second = audit.rows(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)
    assert first.confirmed_payload["tool"] == "search"
    assert first.confirmed_payload["before"]["live_view"] is None
    assert first.confirmed_payload["after"]["live_view"] is False
    assert second.confirmed_payload["after"]["live_view"] is True

    # The model is not told: the manifest is the code's tools, untouched by the switch.
    server = await db.get(McpServer, sid)
    manifest = await resolve_server_manifest(db, server)
    assert [t["name"] for t in manifest["tools"]] == ["search", "lookup"]
    assert "live" not in str(manifest).lower()

    # The same setting again changes nothing and audits nothing; null follows the definition.
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=False))
    assert len(audit.rows(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)) == 2
    await service_tool_settings.set_setting(admin, sid, "search", setting_body())
    assert _by_name(await svc.get_service(sid), "search").streams is True
    rows = (
        (await db.execute(select(ServiceToolSetting).where(ServiceToolSetting.service_id == sid)))
        .scalars()
        .all()
    )
    assert [r.tool_name for r in rows] == ["lookup"]  # the all-default row is removed


@pytest.mark.asyncio
async def test_the_switch_survives_a_new_version(db, runner):
    world = await make_service_world(db, runner, stream=ServiceStreamDefinition(**STREAM))
    sid = world.service.id
    await service_tool_settings.set_setting(
        world.admin, sid, "search", setting_body(live_view=False)
    )
    updated = await svc.update_service(world.admin, sid, ServicePatch(source="# v2\n"))
    assert updated.has_unpublished_changes is True
    await finish_revision(
        db,
        sid,
        source="# v2\n",
        image_hash=updated.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        stream=updated.stream,
    )
    after = await svc.get_service(sid)
    assert after.latest_revision.number > world.revision.number
    tool = _by_name(after, "search")
    assert (tool.live_view_override, tool.streams, tool.streams_by_definition) == (
        False,
        False,
        True,
    )


@pytest.mark.asyncio
async def test_a_code_service_may_set_only_the_live_view(db, runner):
    world = await make_service_world(db, runner)
    sid, admin = world.service.id, world.admin
    for body in (
        setting_body(enabled=False),
        setting_body(read_only=True),
        setting_body(destructive=True),
        setting_body(description="Look"),
        setting_body(enabled=False, live_view=True),
    ):
        detail = await _refusal(service_tool_settings.set_setting(admin, sid, "search", body))
        assert detail["code"] == "tool_settings_unsupported"
    detail = await _refusal(
        service_tool_settings.set_setting(admin, sid, "nope", setting_body(live_view=True))
    )
    assert detail["code"] == "tool_not_found"
    saved = await service_tool_settings.set_setting(
        admin, sid, "search", setting_body(live_view=True)
    )
    assert (saved.live_view, saved.enabled, saved.read_only) == (True, True, None)


@pytest.mark.asyncio
async def test_a_stdio_mcp_service_has_no_live_view(db, admin):
    created = await svc.create_service(
        make_actor(admin),
        ServiceCreate(
            display_name="MCP",
            runtime="stdio_mcp",
            source='package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n',
        ),
    )
    detail = await _refusal(
        service_tool_settings.set_setting(
            make_actor(admin), created.id, "get_time", setting_body(live_view=True)
        )
    )
    assert detail["code"] == "live_view_unsupported"
    # ...and its definition cannot name one on a save either.
    patch_detail = await _refusal(
        svc.update_service(
            make_actor(admin), created.id, ServicePatch(stream={"tools": ["get_time"]})
        )
    )
    assert patch_detail["code"] == "live_view_unsupported"


# --- the limits and the daemon statement -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_limits_are_edited_audited_and_range_checked(db, runner, audit):
    world = await make_service_world(db, runner)
    sid, admin = world.service.id, world.admin
    saved = await svc.update_service(
        admin, sid, ServicePatch(stream_max_fps=30, stream_max_frame_bytes=2097152)
    )
    assert (saved.stream_max_fps, saved.stream_max_frame_bytes) == (30, 2097152)
    saved = await svc.update_service(
        admin, sid, ServicePatch(stream_max_fps=1, stream_max_frame_bytes=16384)
    )
    assert (saved.stream_max_fps, saved.stream_max_frame_bytes) == (1, 16384)
    payload = audit.rows(AdminActionType.SERVICE_UPDATED)[-1].confirmed_payload
    assert (payload["stream_max_fps"], payload["stream_max_frame_bytes"]) == (1, 16384)
    # A save of the limits is no new version: the code is the same.
    assert (await svc.get_service(sid)).has_unpublished_changes is False
    for patch_, code in (
        (ServicePatch(stream_max_fps=0), "stream_max_fps_out_of_range"),
        (ServicePatch(stream_max_fps=31), "stream_max_fps_out_of_range"),
        (ServicePatch(stream_max_frame_bytes=16383), "stream_max_frame_bytes_out_of_range"),
        (ServicePatch(stream_max_frame_bytes=2097153), "stream_max_frame_bytes_out_of_range"),
    ):
        detail = await _refusal(svc.update_service(admin, sid, patch_))
        assert detail["code"] == code
    create = await _refusal(
        svc.create_service(
            admin, ServiceCreate(display_name="Bad", runtime="python", stream_max_fps=99)
        )
    )
    assert create["code"] == "stream_max_fps_out_of_range"


@pytest.mark.asyncio
async def test_a_live_view_on_a_service_with_daemons_needs_the_statement_first(db, runner):
    world = await make_service_world(db, runner, daemons=[WEB])
    sid, admin = world.service.id, world.admin
    detail = await _refusal(
        service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=True))
    )
    assert (detail["code"], detail["field"]) == ("stream_daemons_unsafe", "live_view")
    assert await service_tool_settings.list_settings(sid) == []
    # Naming it in the definition by a save is refused the same way.
    detail = await _refusal(
        svc.update_service(admin, sid, ServicePatch(stream={"tools": ["search"]}))
    )
    assert detail["code"] == "stream_daemons_unsafe"
    # Turning the setting off needs no statement.
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=False))
    await service_tool_settings.set_setting(admin, sid, "search", setting_body())

    stated = await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=True))
    assert stated.stream_daemon_safe is True
    saved = await service_tool_settings.set_setting(
        admin, sid, "search", setting_body(live_view=True)
    )
    assert saved.live_view is True
    # The statement cannot be withdrawn while a tool streams over daemons.
    detail = await _refusal(svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False)))
    assert detail["code"] == "stream_daemons_unsafe"
    # With no streaming tool left anywhere, the statement may be withdrawn, and daemons added
    # to a service that then streams again are refused until it is stated.
    await service_tool_settings.set_setting(admin, sid, "search", setting_body())
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False))
    detail = await _refusal(
        service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=True))
    )
    assert detail["code"] == "stream_daemons_unsafe"


@pytest.mark.asyncio
async def test_the_statement_is_judged_on_the_published_version_too(db, runner):
    # Published: daemon chrome, the statement on, `search` switched on.
    world = await make_service_world(db, runner, daemons=[WEB], stream_daemon_safe=True)
    sid, admin = world.service.id, world.admin
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=True))
    # The draft drops its daemons (it changes nothing live)...
    await svc.update_service(admin, sid, ServicePatch(daemons=None))
    # ...but the published version still streams over its daemon, so the statement stays.
    detail = await _refusal(svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False)))
    assert (detail["code"], detail["field"]) == ("stream_daemons_unsafe", "stream_daemon_safe")
    assert (await svc.get_service(sid)).stream_daemon_safe is True
    # The response says the statement matters although the draft has no daemons.
    assert (await svc.get_service(sid)).stream_needs_daemon_statement is True


@pytest.mark.asyncio
async def test_a_definition_stream_dropped_from_the_draft_does_not_free_the_published_one(
    db, runner
):
    world = await make_service_world(
        db,
        runner,
        daemons=[WEB],
        stream=ServiceStreamDefinition(**STREAM),
        stream_daemon_safe=True,
    )
    sid, admin = world.service.id, world.admin
    await svc.update_service(admin, sid, ServicePatch(stream=ServiceStreamDefinition(tools=[])))
    detail = await _refusal(svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False)))
    assert detail["code"] == "stream_daemons_unsafe"
    # The admin's own switch overrides the definition, the published version's too.
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=False))
    stated = await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False))
    assert stated.stream_daemon_safe is False


@pytest.mark.asyncio
async def test_a_version_that_streams_over_daemons_is_not_published_without_the_statement(
    db, runner
):
    world = await make_service_world(db, runner, daemons=[WEB])
    sid, admin = world.service.id, world.admin
    streaming = await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=2,
        daemons=[WEB],
        stream=ServiceStreamDefinition(**STREAM),
    )
    detail = await _refusal(svc.publish_revision(admin, sid, streaming.id))
    assert (detail["code"], detail["field"]) == ("stream_daemons_unsafe", "stream_daemon_safe")
    assert (await svc.get_service(sid)).published_revision.id == world.revision.id
    # With the statement, it publishes.
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=True))
    published = await svc.publish_revision(admin, sid, streaming.id)
    assert published.published_revision.id == streaming.id
    # A newer plain version, then the statement withdrawn (nothing published streams)...
    plain = await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=3,
        daemons=[WEB],
    )
    await svc.publish_revision(admin, sid, plain.id)
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False))
    # ...and a rollback to the streaming version is refused.
    detail = await _refusal(svc.publish_revision(admin, sid, streaming.id))
    assert detail["code"] == "stream_daemons_unsafe"
    assert (await svc.get_service(sid)).published_revision.id == plain.id


# --- the build check --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_tools_the_code_does_not_define_fail_the_build_of_the_version(db, admin):
    created = await svc.create_service(
        make_actor(admin),
        ServiceCreate(
            display_name="Typo",
            runtime="python",
            source="# code\n",
            stream=ServiceStreamDefinition(tools=["search", "serach"]),
        ),
    )
    runner = ExtractionRunner(tools=[tool_spec("search")])
    while await orchestrator.run_once(lambda *_: runner):
        pass
    (revision,) = (
        (await db.execute(select(ServiceRevision).where(ServiceRevision.service_id == created.id)))
        .scalars()
        .all()
    )
    await db.refresh(revision)
    assert revision.status == "failed"
    assert "stream.tools" in revision.error and "'serach'" in revision.error
    assert "'search'," not in revision.error.split("which")[0]


@pytest.mark.asyncio
async def test_stream_tools_the_code_defines_build_fine(db, admin):
    created = await svc.create_service(
        make_actor(admin),
        ServiceCreate(
            display_name="Fine",
            runtime="python",
            source="# code\n",
            stream=ServiceStreamDefinition(tools=["search"]),
        ),
    )
    runner = ExtractionRunner(tools=[tool_spec("search")])
    while await orchestrator.run_once(lambda *_: runner):
        pass
    (revision,) = (
        (await db.execute(select(ServiceRevision).where(ServiceRevision.service_id == created.id)))
        .scalars()
        .all()
    )
    await db.refresh(revision)
    assert revision.status == "succeeded", revision.error


# --- export writes the effective settings -------------------------------------------------------


@pytest.mark.asyncio
async def test_export_writes_the_effective_live_view_and_declares_context_api_4(db, runner):
    world = await make_service_world(
        db,
        runner,
        stream=ServiceStreamDefinition(tools=["search"], kinds=["video"]),
        stream_max_fps=7,
        stream_max_frame_bytes=100000,
    )
    sid, admin = world.service.id, world.admin
    await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL, LOOKUP],
        minutes=2,
        publish=True,
        stream=world.service.stream,
    )
    document = _yaml_of(await definitions.export_service(sid))
    assert document["requires"]["context_api"] == 4
    assert document["stream"] == {
        "tools": ["search"],
        "kinds": ["video"],
        "max_fps": 7,
        "max_frame_bytes": 100000,
        "daemon_safe": False,
    }
    # The admin's switches are what is exported: search off, lookup on.
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=False))
    await service_tool_settings.set_setting(admin, sid, "lookup", setting_body(live_view=True))
    document = _yaml_of(await definitions.export_service(sid))
    assert document["stream"]["tools"] == ["lookup"]
    # With nothing streaming, no block and no new context API.
    await service_tool_settings.set_setting(admin, sid, "lookup", setting_body())
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=False))
    document = _yaml_of(await definitions.export_service(sid))
    assert "stream" not in document and document["requires"]["context_api"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "def run(context):\n    return context.streaming\n",
            SERVICE_STREAMING_FLAG_MIN_CONTEXT_API,
        ),
        (
            "export const run = async (context) => context.streaming;\n",
            SERVICE_STREAMING_FLAG_MIN_CONTEXT_API,
        ),
        ("def run(context):\n    return 1\n", 1),
    ],
)
async def test_export_declares_context_api_5_when_the_code_reads_the_streaming_flag(
    db, runner, source, expected
):
    world = await make_service_world(db, runner)
    sid = world.service.id
    await finish_revision(
        db,
        sid,
        source=source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=3,
        publish=True,
    )
    document = _yaml_of(await definitions.export_service(sid))
    assert document["requires"]["context_api"] == expected


def test_the_streaming_flag_is_not_looked_for_in_a_stdio_mcp_launch_spec():
    from backend.db.constants import ServiceRuntime

    assert definitions._reads_streaming_flag("x.streaming", ServiceRuntime.PYTHON)
    assert definitions._reads_streaming_flag("x.streaming", ServiceRuntime.NODE)
    assert not definitions._reads_streaming_flag("x.streaming", ServiceRuntime.STDIO_MCP)
    assert not definitions._reads_streaming_flag("streaming = 1", ServiceRuntime.PYTHON)


@pytest.mark.asyncio
async def test_export_lists_only_tools_the_exported_version_has(db, runner):
    old = tool_spec("old")
    world = await make_service_world(db, runner, tools=[SEARCH_TOOL, old])
    sid, admin = world.service.id, world.admin
    await service_tool_settings.set_setting(admin, sid, "old", setting_body(live_view=True))
    document = _yaml_of(await definitions.export_service(sid))
    assert document["stream"]["tools"] == ["old"] and document["requires"]["context_api"] == 4
    # A newer version without `old`: the switch is kept by name, but it streams nothing here.
    await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        publish=True,
    )
    document = _yaml_of(await definitions.export_service(sid))
    assert "stream" not in document and document["requires"]["context_api"] == 1
    # The earlier version still exports its own.
    document = _yaml_of(await definitions.export_service(sid, revision_id=world.revision.id))
    assert document["stream"]["tools"] == ["old"]


@pytest.mark.asyncio
async def test_an_exported_live_view_imports_again(db, admin, runner):
    async with _client(_app(admin)) as client:
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(
                _service_zip(_document(stream={"tools": ["search"], "max_fps": 3})),
            ),
            data={"display_name": "Original"},
        )
        sid = imported.json()["server_id"]
        exported = await client.get(f"{_SERVICES}/{sid}/export")
        assert exported.status_code == 200, exported.text
        document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
        assert document["stream"]["tools"] == ["search"] and document["stream"]["max_fps"] == 3
        again = await client.post(
            f"{_DEFS}/import", files=_upload(exported.content), data={"display_name": "Copy"}
        )
        assert again.status_code == 201, again.text
        copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
    assert copy["stream"]["tools"] == ["search"] and copy["stream_max_fps"] == 3


# --- environments ------------------------------------------------------------------------------


def _env_tool(name: str = "watch", **over: Any) -> EnvironmentToolSpec:
    return EnvironmentToolSpec(name=name, argv_template=["watch"], **over)


@pytest.mark.asyncio
async def test_an_environment_tool_has_a_live_view_flag_and_the_environment_its_limits(
    db, admin, audit
):
    actor = make_actor(admin)
    created = await environments.create_execution_environment(
        actor,
        ExecutionEnvironmentCreate(
            display_name="Shots",
            tools=[_env_tool(live_view=True), _env_tool("plain")],
            stream_max_fps=4,
            stream_max_frame_bytes=32768,
        ),
    )
    assert [(t.name, t.live_view) for t in created.tools] == [("watch", True), ("plain", False)]
    assert (created.stream_max_fps, created.stream_max_frame_bytes) == (4, 32768)
    assert audit.rows(AdminActionType.EXECUTION_ENVIRONMENT_CREATED)[-1].confirmed_payload[
        "live_view_tools"
    ] == ["watch"]
    # Off by default, and the defaults are the documented ones.
    plain = await environments.create_execution_environment(
        actor, ExecutionEnvironmentCreate(display_name="Plain", tools=[_env_tool()])
    )
    assert plain.tools[0].live_view is False
    assert (plain.stream_max_fps, plain.stream_max_frame_bytes) == (10, 524288)

    updated = await environments.update_execution_environment(
        actor,
        created.id,
        ExecutionEnvironmentPatch(
            tools=[_env_tool(live_view=False), _env_tool("plain", live_view=True)],
            stream_max_fps=30,
        ),
    )
    assert [(t.name, t.live_view) for t in updated.tools] == [("watch", False), ("plain", True)]
    assert (updated.stream_max_fps, updated.stream_max_frame_bytes) == (30, 32768)
    payload = audit.rows(AdminActionType.EXECUTION_ENVIRONMENT_UPDATED)[-1].confirmed_payload
    assert payload["live_view_tools"] == ["plain"] and payload["stream_max_fps"] == 30
    assert payload["previous_live_view_tools"] == ["watch"]
    # Turning the last one off is in the trail too: before and after.
    off = await environments.update_execution_environment(
        actor,
        created.id,
        ExecutionEnvironmentPatch(tools=[_env_tool(live_view=False), _env_tool("plain")]),
    )
    assert [t.live_view for t in off.tools] == [False, False]
    last = audit.rows(AdminActionType.EXECUTION_ENVIRONMENT_UPDATED)[-1].confirmed_payload
    assert (last["live_view_tools"], last["previous_live_view_tools"]) == ([], ["plain"])
    await environments.update_execution_environment(
        actor,
        created.id,
        ExecutionEnvironmentPatch(
            tools=[_env_tool(live_view=False), _env_tool("plain", live_view=True)]
        ),
    )
    # A save of the limits alone leaves the tools (and their flags) as they are.
    only = await environments.update_execution_environment(
        actor, created.id, ExecutionEnvironmentPatch(stream_max_frame_bytes=16384)
    )
    assert [(t.name, t.live_view) for t in only.tools] == [("watch", False), ("plain", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"stream_max_fps": 0}, "stream_max_fps_out_of_range"),
        ({"stream_max_fps": 31}, "stream_max_fps_out_of_range"),
        ({"stream_max_frame_bytes": 16383}, "stream_max_frame_bytes_out_of_range"),
        ({"stream_max_frame_bytes": 2097153}, "stream_max_frame_bytes_out_of_range"),
    ],
)
async def test_an_environments_limits_are_range_checked(db, admin, fields, code):
    actor = make_actor(admin)
    detail = await _refusal(
        environments.create_execution_environment(
            actor, ExecutionEnvironmentCreate(display_name="Bad", **fields)
        )
    )
    assert detail["code"] == code
    ok = await environments.create_execution_environment(
        actor, ExecutionEnvironmentCreate(display_name="Ok")
    )
    detail = await _refusal(
        environments.update_execution_environment(actor, ok.id, ExecutionEnvironmentPatch(**fields))
    )
    assert detail["code"] == code


@pytest.mark.asyncio
async def test_the_exec_tool_has_no_row_so_no_live_view_even_when_enabled(db, admin):
    actor = make_actor(admin)
    env = await environments.create_execution_environment(
        actor,
        ExecutionEnvironmentCreate(
            display_name="Execy", exec_tool_enabled=True, tools=[_env_tool(live_view=True)]
        ),
    )
    assert "exec" in env.manifest_tool_names
    assert [t.name for t in env.tools] == ["watch"]
    detail = await _refusal(
        environments.update_execution_environment(
            actor, env.id, ExecutionEnvironmentPatch(tools=[_env_tool("exec", live_view=True)])
        )
    )
    assert detail["code"] == "tool_name_reserved"


@pytest.mark.asyncio
async def test_a_workspace_export_declares_definition_schema_2_only_with_a_streaming_tool(
    db, admin
):
    actor = make_actor(admin)
    plain = await environments.create_execution_environment(
        actor, ExecutionEnvironmentCreate(display_name="Plain", tools=[_env_tool()])
    )
    document = _yaml_of(await definitions.export_environment(plain.id))
    assert document["requires"]["definition_schema"] == 1
    assert "stream" not in document and "live_view" not in document["tools"][0]

    live = await environments.create_execution_environment(
        actor,
        ExecutionEnvironmentCreate(
            display_name="Live",
            tools=[_env_tool(live_view=True), _env_tool("plain")],
            stream_max_fps=6,
            stream_max_frame_bytes=40000,
        ),
    )
    exported = await definitions.export_environment(live.id)
    document = _yaml_of(exported)
    assert document["requires"]["definition_schema"] == 2
    assert document["stream"] == {"max_fps": 6, "max_frame_bytes": 40000}
    assert document["tools"][0]["live_view"] is True and "live_view" not in document["tools"][1]

    # This CollHive imports it back, flag and limits intact.
    imported = await definitions.import_definition(actor, exported.content, "Live copy")
    copy = await environments.get_execution_environment(imported.server_id)
    assert [(t.name, t.live_view) for t in copy.tools] == [("watch", True), ("plain", False)]
    assert (copy.stream_max_fps, copy.stream_max_frame_bytes) == (6, 40000)


@pytest.mark.asyncio
async def test_a_workspace_with_a_live_view_tool_at_schema_1_is_refused_at_import(db, admin):
    document = {
        "kind": "workspace",
        "id": "shots",
        "name": "Shots",
        "version": "1.0.0",
        "requires": {"definition_schema": 1},
        "tools": [{"name": "watch", "argv_template": ["watch"], "live_view": True}],
    }
    with pytest.raises(ValidationError) as caught:
        await definitions.import_definition(make_actor(admin), yaml.safe_dump(document).encode())
    assert caught.value.detail["field"] == "requires.definition_schema"


# --- updating a record from a newer version of its definition ------------------------------------


def _current(**over: Any) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "stream": None,
            "stream_max_fps": 10,
            "stream_max_frame_bytes": 524288,
            **over,
        }
    )


def _definition(*, context_api: int, stream: Any = None) -> SimpleNamespace:
    return SimpleNamespace(requires=SimpleNamespace(context_api=context_api), stream=stream)


def test_an_update_speaks_for_the_live_view_only_when_the_definition_knows_it():
    from backend.services import definition_record_updates as updates

    block = SimpleNamespace(
        tools=["a"],
        version_part=lambda: ServiceStreamDefinition(tools=["a"]),
        max_fps=5,
        max_frame_bytes=65536,
    )
    keeps = _current(stream=ServiceStreamDefinition(tools=["old"]))
    # An older definition (context API below 4, no block) leaves the record's live view alone...
    assert updates._stream_after(keeps, _definition(context_api=3)).tools == ["old"]
    assert updates._stream_changes(keeps, _definition(context_api=3)) == []
    # ...a version that knows it and states none removes it...
    assert updates._stream_after(keeps, _definition(context_api=4)) is None
    (change,) = updates._stream_changes(keeps, _definition(context_api=4))
    assert (change.field, change.before, change.after) == ("stream", "old (video, text)", "none")
    # ...and one that states it replaces it, with the limits as a separate live-setting group.
    after = updates._stream_after(keeps, _definition(context_api=4, stream=block))
    assert after.tools == ["a"]
    assert updates._stream_limits_after(keeps, _definition(context_api=4, stream=block)) == (
        5,
        65536,
    )
    assert updates._stream_limits_after(keeps, _definition(context_api=3)) == (10, 524288)
    assert "stream" in updates.SETTING_GROUPS


@pytest.mark.asyncio
async def test_following_the_definition_again_needs_the_statement_too(db, runner):
    world = await make_service_world(
        db,
        runner,
        daemons=[WEB],
        stream=ServiceStreamDefinition(**STREAM),
        stream_daemon_safe=True,
    )
    sid, admin = world.service.id, world.admin
    await service_tool_settings.set_setting(admin, sid, "search", setting_body(live_view=False))
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False))
    # Back to "follow the definition" would stream `search` over the daemon: refused.
    detail = await _refusal(service_tool_settings.set_setting(admin, sid, "search", setting_body()))
    assert (detail["code"], detail["field"]) == ("stream_daemons_unsafe", "live_view")
    assert [s.live_view for s in await service_tool_settings.list_settings(sid)] == [False]
    # With the statement, it is allowed.
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=True))
    await service_tool_settings.set_setting(admin, sid, "search", setting_body())


@pytest.mark.asyncio
async def test_the_assistant_cannot_follow_the_definition_back_over_daemons_either(db, runner):
    from backend.tests.integration.test_service_admin_tools import Asked, tool

    world = await make_service_world(
        db,
        runner,
        daemons=[WEB],
        stream=ServiceStreamDefinition(**STREAM),
        stream_daemon_safe=True,
    )
    sid, admin = str(world.service.id), world.admin
    await service_tool_settings.set_setting(
        admin, world.service.id, "search", setting_body(live_view=False)
    )
    await svc.update_service(admin, world.service.id, ServicePatch(stream_daemon_safe=False))
    result = await tool(
        "set_service_tool_setting",
        {
            "service_id": sid,
            "tool_name": "search",
            "enabled": True,
            "classification": "server",
            "description": None,
            "live_view": None,
        },
        admin,
        confirm_cb=Asked(),
    )
    assert result.status == "error" and "stream_daemon_safe" in (result.error or "")


@pytest.mark.asyncio
async def test_a_kept_switch_for_a_tool_the_draft_lacks_does_not_block_the_statement(db, runner):
    old = tool_spec("old")
    world = await make_service_world(db, runner, daemons=[WEB], tools=[SEARCH_TOOL, old])
    sid, admin = world.service.id, world.admin
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=True))
    await service_tool_settings.set_setting(admin, sid, "old", setting_body(live_view=True))
    # A newer published and draft version without `old`; its switch is only a leftover.
    newer = await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        daemons=world.service.daemons,
        publish=True,
    )
    assert newer.id
    saved = await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False))
    assert saved.stream_daemon_safe is False


@pytest.mark.asyncio
async def test_a_fallback_draft_does_not_vouch_for_the_tools_new_code_brings_back(db, runner):
    old = tool_spec("old")
    world = await make_service_world(db, runner, daemons=[WEB], tools=[SEARCH_TOOL, old])
    sid, admin = world.service.id, world.admin
    await svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=True))
    await service_tool_settings.set_setting(admin, sid, "old", setting_body(live_view=True))
    # A newer published version without `old`...
    await finish_revision(
        db,
        sid,
        source=world.service.source,
        image_hash=world.service.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        daemons=world.service.daemons,
        publish=True,
    )
    # ...then new code that is not built yet: the draft falls back to a built version, whose
    # tools say nothing about the new code, so the kept switch counts at save time.
    await svc.update_service(admin, sid, ServicePatch(source="# new code\n"))
    detail = await _refusal(svc.update_service(admin, sid, ServicePatch(stream_daemon_safe=False)))
    assert detail["code"] == "stream_daemons_unsafe"
