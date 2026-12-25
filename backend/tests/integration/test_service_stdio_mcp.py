"""Existing stdio MCP servers as services: authoring over
``backend.services.tool_services`` (the launch spec as the versioned source, the package
derived from it, the image/revision queueing), extraction through the orchestrator over a
fake runner, publishing, per-tool settings, the manifest and the classification.

The database and the services are real; the runner client is the only fake. The real
Docker builds are ``test_service_mcp_docker.py``.
"""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend import orchestrator
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.services import Service, ServiceRevision
from backend.environments.image import definition_image_hash
from backend.mcp_client.mutating import infer_mutating
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.sandbox_runner.schemas import ExecResponse
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import environment_builds as builds
from backend.services import service_secrets, service_tool_settings
from backend.services import tool_services as svc
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_service_extraction import ExtractionRunner
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

NPM_SPEC = """package: "@scope/server-thing@1.2.3"
command: ["server-thing", "--stdio"]
env:
  GITHUB_TOKEN: "{{ credential.value }}"
  API_KEY: "{{ secrets.THING_KEY }}"
"""
PIP_SPEC = """package: "mcp-server-time==2025.7.1"
command: ["mcp-server-time"]
"""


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


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def rows(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [SimpleNamespace(**c) for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit(monkeypatch) -> _Audit:
    recorder = _Audit()
    monkeypatch.setattr(svc, "write_admin_action", recorder)
    monkeypatch.setattr(builds, "write_admin_action", recorder)
    monkeypatch.setattr(service_tool_settings, "write_admin_action", recorder)
    monkeypatch.setattr(service_secrets, "write_admin_action", recorder)
    return recorder


def _create(**overrides: Any) -> ServiceCreate:
    values: dict[str, Any] = {
        "display_name": f"MCP {uuid.uuid4().hex[:6]}",
        "runtime": "stdio_mcp",
        "source": NPM_SPEC,
    }
    values.update(overrides)
    return ServiceCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as exc_info:
        await coro
    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert set(detail) == {"code", "field", "message"}
    return detail


async def _builds(db: AsyncSession, service_id: uuid.UUID) -> list[EnvironmentBuild]:
    result = await db.execute(
        select(EnvironmentBuild)
        .where(EnvironmentBuild.environment_id == service_id)
        .order_by(EnvironmentBuild.created_at)
    )
    return list(result.scalars().all())


async def _revisions(db: AsyncSession, service_id: uuid.UUID) -> list[ServiceRevision]:
    result = await db.execute(
        select(ServiceRevision)
        .where(ServiceRevision.service_id == service_id)
        .order_by(ServiceRevision.created_at, ServiceRevision.id)
    )
    rows = list(result.scalars().all())
    for row in rows:
        await db.refresh(row)
    return rows


# --- authoring --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_stores_the_canonical_spec_derives_the_package_and_queues_the_image(db, audit):
    admin = await _admin(db)
    messy = (
        "# the GitHub server\n"
        'env: {API_KEY: "{{ secrets.THING_KEY }}", GITHUB_TOKEN: "{{ credential.value }}"}\n'
        'command: ["server-thing",   "--stdio"]\n'
        "package:   '@scope/server-thing@1.2.3'\n"
    )
    created = await svc.create_service(admin, _create(source=messy))

    assert created.runtime == "stdio_mcp"
    assert created.source.startswith("package:") and "# the GitHub server" not in created.source
    assert "{{ credential.value }}" in created.source
    assert created.npm_packages == ["@scope/server-thing@1.2.3"] and created.pip_packages == []
    # The parsed spec, so the editor's form needs no YAML parser; placeholders, never values.
    assert created.launch.package == "@scope/server-thing@1.2.3"
    assert created.launch.command == ["server-thing", "--stdio"]
    assert created.launch.env == {
        "API_KEY": "{{ secrets.THING_KEY }}",
        "GITHUB_TOKEN": "{{ credential.value }}",
    }
    assert created.launch.config_file is None
    service = await db.get(Service, created.id)
    assert (service.python_enabled, service.node_enabled) == (True, True)
    assert service.mcp_program == "server-thing"

    (build,) = await _builds(db, created.id)
    assert build.mcp_program == "server-thing"
    assert (build.python_enabled, build.node_enabled) == (True, True)
    assert build.npm_packages == ["@scope/server-thing@1.2.3"]
    assert build.image_hash == created.image_hash == definition_image_hash(service)

    (revision,) = await _revisions(db, created.id)
    assert revision.runtime == "stdio_mcp" and revision.source == service.source

    (action,) = audit.rows(AdminActionType.SERVICE_CREATED)
    assert "source" not in action.confirmed_payload
    assert action.confirmed_payload["source_hash"] == created.source_hash


@pytest.mark.asyncio
async def test_a_pip_package_derives_the_pip_list_and_no_node(db):
    created = await svc.create_service(await _admin(db), _create(source=PIP_SPEC))
    assert created.pip_packages == ["mcp-server-time==2025.7.1"] and created.npm_packages == []
    service = await db.get(Service, created.id)
    assert (service.python_enabled, service.node_enabled) == (True, False)


@pytest.mark.asyncio
async def test_the_package_lists_are_never_typed(db):
    admin = await _admin(db)
    detail = await _refusal(svc.create_service(admin, _create(npm_packages=["lodash@4.17.21"])))
    assert detail["code"] == "package_lists_derived"
    detail = await _refusal(svc.create_service(admin, _create(pip_packages=["requests==2.0.0"])))
    assert detail["code"] == "package_lists_derived"
    created = await svc.create_service(admin, _create())
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(pip_packages=["requests==2.0.0"]))
    )
    assert detail["code"] == "package_lists_derived"
    # An empty list (a client echoing the response) is harmless.
    await svc.update_service(admin, created.id, ServicePatch(npm_packages=[]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "code", "field"),
    [
        ("", "launch_spec_invalid", None),
        ('package: "a@^1.0.0"\ncommand: ["a"]', "launch_package_not_pinned", "source.package"),
        (
            'package: "a@1.0.0"\ncommand: ["sh", "-c", "x"]',
            "launch_command_shell",
            "source.command[0]",
        ),
        ('package: "a@1.0.0"\ncommand: ["npx", "a"]', "launch_command_runner", "source.command[0]"),
        (
            'package: "a@1.0.0"\ncommand: ["a", "{{ credential.value }}"]',
            "launch_command_placeholder",
            "source.command[1]",
        ),
        (
            'package: "a@1.0.0"\ncommand: ["a"]\nenv: {K: "{{ nope }}"}',
            "launch_template_invalid",
            "source.env.K",
        ),
        (
            'package: "a@1.0.0"\ncommand: ["a"]\nenv: {PATH: x}',
            "launch_env_reserved",
            "source.env.PATH",
        ),
    ],
)
async def test_a_refused_launch_spec_names_its_code_and_field_and_writes_nothing(
    db, source, code, field
):
    admin = await _admin(db)
    detail = await _refusal(svc.create_service(admin, _create(source=source)))
    assert detail["code"] == code
    if field is not None:
        assert detail["field"] == field
    assert (await db.execute(select(Service))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_save_that_changes_only_the_env_makes_a_version_but_no_build(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    changed = NPM_SPEC.replace("--stdio", "--other-flag")
    updated = await svc.update_service(admin, created.id, ServicePatch(source=changed))
    assert updated.image_hash == created.image_hash
    assert len(await _builds(db, created.id)) == 1
    assert len(await _revisions(db, created.id)) == 2


@pytest.mark.asyncio
async def test_a_new_package_or_program_rebuilds_the_image(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    bumped = await svc.update_service(
        admin, created.id, ServicePatch(source=NPM_SPEC.replace("1.2.3", "1.2.4"))
    )
    assert bumped.npm_packages == ["@scope/server-thing@1.2.4"]
    assert bumped.image_hash != created.image_hash
    program = await svc.update_service(
        admin, created.id, ServicePatch(source=NPM_SPEC.replace('"server-thing"', '"other-bin"'))
    )
    assert program.image_hash not in (created.image_hash, bumped.image_hash)
    builds_ = await _builds(db, created.id)
    assert [b.mcp_program for b in builds_] == ["server-thing", "server-thing", "other-bin"]
    # Another ecosystem flips the language boxes.
    pip = await svc.update_service(admin, created.id, ServicePatch(source=PIP_SPEC))
    assert pip.pip_packages == ["mcp-server-time==2025.7.1"] and pip.npm_packages == []
    service = await db.get(Service, created.id)
    assert (service.python_enabled, service.node_enabled) == (True, False)


@pytest.mark.asyncio
async def test_the_runtime_stays_immutable(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    detail = await _refusal(svc.update_service(admin, created.id, ServicePatch(runtime="python")))
    assert detail["code"] == "runtime_immutable"


@pytest.mark.asyncio
async def test_missing_secrets_come_from_the_secrets_placeholders(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    assert created.missing_secrets == ["THING_KEY"]
    await service_secrets.set_secret(admin, created.id, "THING_KEY", "sekrit-value-123")
    assert (await svc.get_service(created.id)).missing_secrets == []


@pytest.mark.asyncio
async def test_a_literal_credential_in_the_env_is_warned_about_and_a_stored_secret_value_too(db):
    admin = await _admin(db)
    source = (
        'package: "a@1.0.0"\ncommand: ["a"]\n'
        "env:\n  API_TOKEN: abcdef0123456789abcdef\n  LOG_LEVEL: debug\n"
    )
    created = await svc.create_service(admin, _create(source=source))
    warnings = (await svc.get_service(created.id)).source_warnings
    assert [(w.kind, w.line) for w in warnings] == [("credential_literal", 4)]
    assert "abcdef0123456789abcdef" not in warnings[0].message
    await service_secrets.set_secret(admin, created.id, "THING", "debug")
    warnings = (await svc.get_service(created.id)).source_warnings
    assert [(w.kind, w.line) for w in warnings] == [
        ("credential_literal", 4),
        ("stored_secret", 5),
    ]
    assert "{{ secrets.THING }}" in warnings[1].message


# --- extraction through the orchestrator ------------------------------------------------------


def _listing_stdout(tools: list[dict[str, Any]]) -> ExecResponse:
    document = {"runtime": "stdio_mcp", "context_api": 1, "tools": tools}
    return ExecResponse(
        outcome="completed", exit_code=0, stdout=json.dumps(document) + "\n", stderr=""
    )


def _mcp_tool(name: str = "echo", **overrides: Any) -> dict[str, Any]:
    tool = {
        "name": name,
        "description": f"Run {name}.",
        "input_schema": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "text": {"type": "string", "description": "t"},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
        "read_only": False,
        "destructive": False,
    }
    tool.update(overrides)
    return tool


async def _drain(runner) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


@pytest.mark.asyncio
async def test_extraction_writes_the_launch_json_and_runs_the_bridge_in_list_mode(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.listing = _listing_stdout([_mcp_tool("echo", read_only=True), _mcp_tool("delete_all")])
    assert await _drain(runner) == 2
    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded", revision.error
    # The spec went in as JSON with the templates unrendered; list mode is the bridge.
    launch = json.loads(runner.files["/work/launch.json"])
    assert launch["program"] == "server-thing" and launch["args"] == ["--stdio"]
    assert launch["env"]["GITHUB_TOKEN"] == "{{ credential.value }}"
    assert launch["package"] == "@scope/server-thing@1.2.3"
    [(argv, _)] = runner.execs
    assert argv == [
        "/opt/collhive/python/bin/python3",
        "-I",
        "/opt/collhive/runtime/mcp/bridge.py",
        "list",
        "/work/launch.json",
    ]
    # No credential, token or secret value is anywhere in what was written.
    assert "placeholder" not in runner.files["/work/launch.json"].decode()
    # A real MCP schema ($schema, arrays, objects) is stored as the server sent it.
    stored = {t["name"]: t for t in revision.tools}
    assert stored["echo"]["input_schema"]["properties"]["items"]["type"] == "array"
    assert stored["echo"]["read_only"] is True


@pytest.mark.asyncio
async def test_a_server_that_will_not_start_fails_the_version_with_its_own_message(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    document = {
        "runtime": "stdio_mcp",
        "context_api": 1,
        "error": "The server exited (exit code 2) before it answered. Its error output: "
        "GITHUB_TOKEN is required",
    }
    runner.listing = ExecResponse(
        outcome="completed", exit_code=1, stdout=json.dumps(document) + "\n", stderr=""
    )
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed"
    assert "GITHUB_TOKEN is required" in revision.error
    assert (await svc.get_service(created.id)).draft_revision is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "needle"),
    [
        (_mcp_tool("has space"), "name"),  # outside letters, digits, '_' and '-'
        (_mcp_tool("a" * 65), "name"),
        (_mcp_tool("a", description="d" * 8001), "8000"),
        (_mcp_tool("a", description=""), "description"),
        (_mcp_tool("a", read_only=True, destructive=True), "read-only and destructive"),
        (_mcp_tool("a", input_schema={"type": "array"}), "input_schema"),
    ],
)
async def test_a_bad_tool_refuses_the_version(db, tool, needle):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.listing = _listing_stdout([tool])
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed" and needle in revision.error


@pytest.mark.asyncio
async def test_the_schema_is_checked_for_size_and_depth_not_for_keywords(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    huge = _mcp_tool("a")
    huge["input_schema"] = {"type": "object", "properties": {"x": {"description": "d" * 40_000}}}
    runner.listing = _listing_stdout([huge])
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed" and "larger than" in revision.error
    del created


@pytest.mark.asyncio
async def test_a_published_stdio_service_serves_its_tools_to_the_manifest(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.listing = _listing_stdout(
        [_mcp_tool("lookup", read_only=True), _mcp_tool("update_thing")]
    )
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    await svc.publish_revision(admin, created.id, revision.id)
    server = await db.get(McpServer, created.id)
    manifest = await resolve_server_manifest(db, server)
    names = [t["name"] for t in manifest["tools"]]
    assert names == ["lookup", "update_thing"]
    assert manifest["tools"][0]["annotations"]["readOnlyHint"] is True
    # An unannotated tool is a write: it asks first.
    assert await infer_mutating(db, created.id, "lookup") is False
    assert await infer_mutating(db, created.id, "update_thing") is True


# --- the call path ----------------------------------------------------------------------------


def _world_tool(name: str, *, read_only: bool = False, destructive: bool = False) -> dict[str, Any]:
    tool = _mcp_tool(name, read_only=read_only, destructive=destructive)
    tool["input_schema"]["required"] = []
    return tool


async def _stdio_world(db, runner, tools=None, **overrides):
    from backend.tests.fixtures.service_calls import make_service_world

    return await make_service_world(
        db,
        runner,
        runtime="stdio_mcp",
        source=NPM_SPEC,
        tools=tools or [_world_tool("echo", read_only=True), _world_tool("update_thing")],
        **overrides,
    )


@pytest.mark.asyncio
async def test_the_container_gets_the_launch_json_and_a_call_uses_the_stdio_runtime(db):
    from backend.tests.fixtures.service_calls import ServiceRunner, drive, use_service_runner

    runner = ServiceRunner()
    with use_service_runner(runner):
        world = await _stdio_world(db, runner)
        await drive(world, db, {"text": "hi"}, tool="echo")
    [(_sandbox, path, data)] = runner.writes
    assert path == "/work/launch.json"
    launch = json.loads(data)
    assert launch["program"] == "server-thing" and launch["env"]["API_KEY"] == (
        "{{ secrets.THING_KEY }}"
    )
    [(_s, request)] = runner.requests
    assert request.runtime == "stdio_mcp"
    assert request.payload["tool"] == "echo" and request.payload["args"] == {"text": "hi"}
    assert request.payload["limits"]["max_files"] > 0
    # Only the call's own payload carries values; the container's file has templates only.
    assert "context" in request.payload


@pytest.mark.asyncio
async def test_a_tool_the_admin_switched_off_is_not_offered_and_cannot_run(db):
    from pydantic_ai import ModelRetry

    from backend.agents.exceptions import PersonaToolNotAttachedError
    from backend.environments.service_dispatch import prepare_service_call
    from backend.services import service_tool_settings
    from backend.tests.fixtures.persona_access import attach_server
    from backend.tests.fixtures.service_calls import (
        ServiceRunner,
        drive,
        setting_body,
        use_service_runner,
    )

    runner = ServiceRunner()
    with use_service_runner(runner):
        world = await _stdio_world(db, runner)
        server = await db.get(McpServer, world.service.id)
        await service_tool_settings.set_setting(
            world.admin, world.service.id, "echo", setting_body(enabled=False)
        )
        # Not in the manifest the persona attaches from, so the access chokepoint refuses it.
        names = [t["name"] for t in (await resolve_server_manifest(db, server))["tools"]]
        assert names == ["update_thing"]
        with pytest.raises(PersonaToolNotAttachedError):
            await drive(world, db, {"text": "hi"}, tool="echo")
        # An explicit tool list does not get around it, and the dispatch refuses it too
        # (the second line: it re-reads the published tools and the switch).
        await attach_server(db, world.persona.id, world.service.id, ["echo"])
        with pytest.raises(PersonaToolNotAttachedError):
            await drive(world, db, {"text": "hi"}, tool="echo")
        with pytest.raises(ModelRetry, match="no tool 'echo'"):
            await prepare_service_call(world.service.id, "echo", {"text": "hi"})
        assert runner.requests == []
        # Try it names a version, and may still run it.
        prepared = await prepare_service_call(
            world.service.id, "echo", {"text": "hi"}, revision_id=world.revision.id
        )
        assert prepared.tool == "echo"
        await attach_server(db, world.persona.id, world.service.id, None)
        assert await drive(world, db, {}, tool="update_thing") is not None
        # Back on, it runs again.
        await service_tool_settings.set_setting(
            world.admin, world.service.id, "echo", setting_body()
        )
        assert await drive(world, db, {"text": "x"}, tool="echo") is not None


@pytest.mark.asyncio
async def test_a_bad_schema_keyword_in_an_mcp_tool_never_breaks_the_dispatch(db):
    from backend.tests.fixtures.service_calls import ServiceRunner, drive, use_service_runner

    tool = _world_tool("odd", read_only=True)
    tool["input_schema"]["properties"]["n"] = {"type": "integer", "minimum": "zero"}
    runner = ServiceRunner()
    with use_service_runner(runner):
        world = await _stdio_world(db, runner, tools=[tool])
        assert await drive(world, db, {"n": 3}, tool="odd") is not None


# --- per-tool settings ------------------------------------------------------------------------


async def _published_stdio(db, audit, tools=None):
    """A stdio service with its tools extracted and published; returns (admin, created)."""
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.listing = _listing_stdout(
        tools
        or [
            _mcp_tool("lookup", read_only=True),
            _mcp_tool("update_thing"),
            _mcp_tool("delete_all", destructive=True),
        ]
    )
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    await svc.publish_revision(admin, created.id, revision.id)
    return admin, created


@pytest.mark.asyncio
async def test_a_tool_switched_off_leaves_the_manifest_and_the_response_says_so(db, audit):
    from backend.services import service_tool_settings as settings
    from backend.tests.fixtures.service_calls import setting_body

    admin, created = await _published_stdio(db, audit)
    saved = await settings.set_setting(admin, created.id, "lookup", setting_body(enabled=False))
    assert (saved.tool_name, saved.enabled, saved.updated_by) == ("lookup", False, admin.id)

    server = await db.get(McpServer, created.id)
    manifest = await resolve_server_manifest(db, server)
    assert [t["name"] for t in manifest["tools"]] == ["update_thing", "delete_all"]
    fresh = await svc.get_service(created.id)
    assert fresh.manifest_tool_names == ["update_thing", "delete_all"]
    by_name = {t.name: t for t in fresh.tools}
    assert by_name["lookup"].enabled is False and by_name["update_thing"].enabled is True
    assert [s.tool_name for s in await settings.list_settings(created.id)] == ["lookup"]

    (row,) = audit.rows(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)
    assert row.confirmed_payload["tool"] == "lookup"
    assert row.confirmed_payload["before"] == {
        "enabled": True,
        "read_only": None,
        "destructive": None,
        "description": None,
        "live_view": None,
    }
    assert row.confirmed_payload["after"]["enabled"] is False
    assert row.tables_written == ["service_tool_settings"]

    # Saving the same setting again changes nothing and audits nothing.
    await settings.set_setting(admin, created.id, "lookup", setting_body(enabled=False))
    assert len(audit.rows(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)) == 1
    # Back to the default removes the row.
    await settings.set_setting(admin, created.id, "lookup", setting_body())
    assert await settings.list_settings(created.id) == []
    assert len(audit.rows(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)) == 2


@pytest.mark.asyncio
async def test_the_overrides_change_the_classification_the_manifest_and_the_ask_rule_read(
    db, audit
):
    from backend.db.constants import AskBeforeTool
    from backend.db.models.platform import SystemConfig
    from backend.services import service_tool_settings as settings
    from backend.services.tool_confirm import decide_ask
    from backend.tests.fixtures.service_calls import setting_body

    admin, created = await _published_stdio(db, audit)
    server = await db.get(McpServer, created.id)

    async def asks(tool: str) -> bool:
        mutating = await infer_mutating(db, created.id, tool)
        return (await decide_ask(db, created.id, tool, mutating=mutating, user_id=None)).ask

    # The server's own annotations: a read does not ask, an unannotated tool does.
    assert (await asks("lookup"), await asks("update_thing")) == (False, True)

    # The admin says update_thing only reads: it no longer asks, and the manifest agrees.
    await settings.set_setting(admin, created.id, "update_thing", setting_body(read_only=True))
    assert await asks("update_thing") is False
    manifest = {t["name"]: t for t in (await resolve_server_manifest(db, server))["tools"]}
    assert manifest["update_thing"]["annotations"]["readOnlyHint"] is True
    fresh = (await svc.get_service(created.id)).tools
    tool = next(t for t in fresh if t.name == "update_thing")
    assert (tool.read_only, tool.read_only_override, tool.server_read_only) == (True, True, False)

    # ...and that lookup is a write: it asks.
    await settings.set_setting(admin, created.id, "lookup", setting_body(read_only=False))
    assert await asks("lookup") is True

    # With "ask only for destructive tools", the destructive override is what asks.
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1)
        db.add(config)
    config.ask_before_tool = AskBeforeTool.DESTRUCTIVE_ONLY
    await db.flush()
    assert (await asks("delete_all"), await asks("lookup")) == (True, False)
    await settings.set_setting(admin, created.id, "delete_all", setting_body(destructive=False))
    await settings.set_setting(
        admin, created.id, "lookup", setting_body(read_only=False, destructive=True)
    )
    assert (await asks("delete_all"), await asks("lookup")) == (False, True)


@pytest.mark.asyncio
async def test_settings_are_refused_for_a_code_service_an_unknown_tool_and_a_conflict(db, audit):
    from backend.services import service_tool_settings as settings
    from backend.tests.fixtures.service_calls import setting_body

    admin, created = await _published_stdio(db, audit)
    detail = await _refusal(
        settings.set_setting(admin, created.id, "nope", setting_body(enabled=False))
    )
    assert detail["code"] == "tool_not_found"
    # lookup is read-only for the server: read-only plus destructive is a contradiction.
    detail = await _refusal(
        settings.set_setting(admin, created.id, "lookup", setting_body(destructive=True))
    )
    assert detail["code"] == "tool_flags_conflict"
    code = await svc.create_service(
        admin,
        ServiceCreate(display_name="Code", runtime="python", source="x = 1\n"),
    )
    detail = await _refusal(settings.set_setting(admin, code.id, "x", setting_body(enabled=False)))
    assert detail["code"] == "tool_settings_unsupported"
    from backend.services.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await settings.set_setting(admin, uuid.uuid4(), "x", setting_body())


@pytest.mark.asyncio
async def test_settings_survive_a_new_version_and_a_conflict_resolves_to_the_cautious_side(
    db, audit
):
    from backend.services import service_tool_settings as settings
    from backend.tests.fixtures.service_calls import setting_body

    admin, created = await _published_stdio(db, audit)
    await settings.set_setting(
        admin, created.id, "update_thing", setting_body(enabled=False, read_only=True)
    )
    # A new version in which the server now calls update_thing destructive: the override
    # (read-only) and the annotation now contradict; the tool asks (destructive wins).
    await svc.update_service(
        admin, created.id, ServicePatch(source=NPM_SPEC.replace("--stdio", "--v2"))
    )
    runner = ExtractionRunner()
    runner.listing = _listing_stdout(
        [
            _mcp_tool("lookup", read_only=True),
            _mcp_tool("update_thing", destructive=True),
        ]
    )
    await _drain(runner)
    revisions = await _revisions(db, created.id)
    await svc.publish_revision(admin, created.id, revisions[-1].id)
    row = (await settings.list_settings(created.id))[0]
    assert (row.tool_name, row.enabled, row.read_only) == ("update_thing", False, True)
    tools = {t.name: t for t in (await svc.get_service(created.id)).tools}
    assert (tools["update_thing"].read_only, tools["update_thing"].destructive) == (False, True)


# --- the bridge's measurements in the admin part -----------------------------------------------


@pytest.mark.asyncio
async def test_the_bridges_timings_are_kept_in_the_admin_part_only_and_only_as_numbers(db):
    from sqlalchemy import select as sa_select

    from backend.db.models.governance import AgentTraceEvent
    from backend.sandbox_runner.schemas import CallResponse
    from backend.telemetry.writer import drain_pending_writes
    from backend.tests.fixtures.service_calls import (
        ServiceRunner,
        document,
        drive,
        use_service_runner,
    )

    runner = ServiceRunner()
    timings = {
        "start_handshake_ms": 412,
        "call_ms": 9,
        "server_peak_rss_kib": 81234,
        "bridge_peak_rss_kib": 20111,
        "evil": 1,
        "also_evil_ms": "x" * 50,
    }
    runner.call_handler = lambda request: CallResponse(
        outcome="completed",
        exit_code=0,
        stdout=document(ok=True, result="done", logs=[], timings=timings) + "\n",
        stderr="",
        duration_seconds=0.5,
    )
    with use_service_runner(runner):
        world = await _stdio_world(db, runner)
        audit_event_id = uuid.uuid4()
        assert (
            await drive(world, db, {"text": "x"}, tool="echo", audit_event_id=audit_event_id)
            == "done"
        )
        await drain_pending_writes()
    rows = (
        (
            await db.execute(
                sa_select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    (call,) = [r for r in rows if r.event_type == "service_call"]
    assert call.payload["admin"]["timings"] == {
        "start_handshake_ms": 412,
        "call_ms": 9,
        "server_peak_rss_kib": 81234,
        "bridge_peak_rss_kib": 20111,
    }


@pytest.mark.asyncio
async def test_an_mcp_servers_own_names_and_long_descriptions_are_accepted(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.listing = _listing_stdout(
        [
            _mcp_tool("getTinyImage"),
            _mcp_tool("get-tiny-image", description="d" * 8000),
            _mcp_tool("read_file", read_only=True),
        ]
    )
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded", revision.error
    assert [t["name"] for t in revision.tools] == ["getTinyImage", "get-tiny-image", "read_file"]


@pytest.mark.asyncio
async def test_a_description_override_is_live_audited_and_what_the_manifest_says(db, audit):
    from backend.services import service_tool_settings as settings
    from backend.tests.fixtures.service_calls import setting_body

    admin, created = await _published_stdio(db, audit)
    server = await db.get(McpServer, created.id)

    async def manifest_description(name: str) -> str:
        tools = (await resolve_server_manifest(db, server))["tools"]
        return next(t for t in tools if t["name"] == name)["description"]

    assert await manifest_description("lookup") == "Run lookup."
    saved = await settings.set_setting(
        admin, created.id, "lookup", setting_body(description="  Look a ticket up.  ")
    )
    assert saved.description == "Look a ticket up."
    assert await manifest_description("lookup") == "Look a ticket up."
    tool = next(t for t in (await svc.get_service(created.id)).tools if t.name == "lookup")
    assert (tool.description, tool.description_override, tool.server_description) == (
        "Look a ticket up.",
        "Look a ticket up.",
        "Run lookup.",
    )
    (row,) = audit.rows(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)
    assert row.confirmed_payload["before"]["description"] is None
    assert row.confirmed_payload["after"]["description"] == "Look a ticket up."

    # A blank description, with nothing else set, is the default: the row goes.
    await settings.set_setting(admin, created.id, "lookup", setting_body(description=" "))
    assert await settings.list_settings(created.id) == []
    assert await manifest_description("lookup") == "Run lookup."

    detail = await _refusal(
        settings.set_setting(admin, created.id, "lookup", setting_body(description="d" * 8001))
    )
    assert detail["code"] == "tool_description_invalid"
    await settings.set_setting(admin, created.id, "lookup", setting_body(description="d" * 8000))


@pytest.mark.asyncio
async def test_an_open_object_schema_takes_arguments_its_properties_do_not_list(db):
    from backend.tests.fixtures.service_calls import ServiceRunner, drive, use_service_runner

    open_tool = _world_tool("free_form", read_only=True)
    open_tool["input_schema"] = {"type": "object"}
    closed = _world_tool("closed", read_only=True)
    closed["input_schema"] = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": False,
    }
    runner = ServiceRunner()
    with use_service_runner(runner):
        world = await _stdio_world(db, runner, tools=[open_tool, closed])
        await drive(world, db, {"anything": 1, "more": {"x": 2}}, tool="free_form")
        with pytest.raises(Exception, match="Unknown argument"):
            await drive(world, db, {"nope": 1}, tool="closed")
    assert runner.payloads()[0]["args"] == {"anything": 1, "more": {"x": 2}}
