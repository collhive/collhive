"""A stdio MCP service over REST: create with a launch spec and the
structured 422 codes, the per-tool settings and "Read tools as me" routes - admin-only,
their status codes. The behaviour behind them is ``test_service_stdio_mcp.py`` and
``test_service_stdio_read_tools.py``."""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.tests.fixtures.service_calls import ServiceRunner, use_service_runner
from backend.tests.integration.test_service_stdio_mcp import NPM_SPEC, PIP_SPEC
from backend.tests.integration.test_services_api import _app, _client
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/services"


def _whole(**fields):
    return {"enabled": True, "read_only": None, "destructive": None, "description": None, **fields}


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_tool_settings.write_admin_action"),
        patch("backend.services.service_tool_reader.write_admin_action"),
    ):
        yield


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_the_new_routes(db):
    user = await make_user(db)
    sid = uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        for call in (
            client.get(f"{_BASE}/{sid}/tool-settings"),
            client.put(f"{_BASE}/{sid}/tool-settings/echo", json={"enabled": False}),
            client.post(f"{_BASE}/{sid}/read-tools"),
        ):
            assert (await call).status_code == 403


@pytest.mark.asyncio
async def test_create_update_and_the_structured_refusals(db, runner):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = await client.post(
            _BASE, json={"display_name": "GitHub", "runtime": "stdio_mcp", "source": NPM_SPEC}
        )
        assert created.status_code == 201, created.text
        data = created.json()
        assert data["runtime"] == "stdio_mcp"
        assert data["npm_packages"] == ["@scope/server-thing@1.2.3"]
        assert data["missing_secrets"] == ["THING_KEY"]

        bad = await client.post(
            _BASE,
            json={
                "display_name": "Bad",
                "runtime": "stdio_mcp",
                "source": 'package: "x@latest"\ncommand: ["x"]',
            },
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "launch_package_not_pinned"
        assert bad.json()["detail"]["field"] == "source.package"

        patched = await client.patch(f"{_BASE}/{data['id']}", json={"source": PIP_SPEC})
        assert patched.status_code == 200
        assert patched.json()["pip_packages"] == ["mcp-server-time==2025.7.1"]
        assert patched.json()["npm_packages"] == []
        typed = await client.patch(f"{_BASE}/{data['id']}", json={"npm_packages": ["a@1.0.0"]})
        assert typed.status_code == 422
        assert typed.json()["detail"]["code"] == "package_lists_derived"


@pytest.mark.asyncio
async def test_tool_settings_and_read_tools_routes(db, runner):
    from backend.tests.integration.test_service_stdio_mcp import _world_tool

    admin_user = await make_user(db, is_admin=True)
    from backend.tests.fixtures.service_calls import make_service_world

    world = await make_service_world(
        db,
        runner,
        runtime="stdio_mcp",
        source=NPM_SPEC,
        tools=[_world_tool("echo", read_only=True), _world_tool("update_thing")],
    )
    async with _client(_app(admin_user)) as client:
        base = f"{_BASE}/{world.service.id}"
        assert (await client.get(f"{base}/tool-settings")).json() == []
        saved = await client.put(
            f"{base}/tool-settings/update_thing", json=_whole(enabled=False, read_only=True)
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["tool_name"] == "update_thing" and saved.json()["enabled"] is False
        assert saved.json()["read_only"] is True and saved.json()["destructive"] is None
        listed = (await client.get(f"{base}/tool-settings")).json()
        assert [row["tool_name"] for row in listed] == ["update_thing"]

        service = (await client.get(base)).json()
        tools = {t["name"]: t for t in service["tools"]}
        assert tools["update_thing"]["enabled"] is False
        assert tools["update_thing"]["read_only_override"] is True
        assert tools["echo"]["enabled"] is True
        assert service["manifest_tool_names"] == ["echo"]

        # The body is the WHOLE setting: a partial one is refused, never a silent reset.
        partial = await client.put(f"{base}/tool-settings/update_thing", json={"description": "x"})
        assert partial.status_code == 422
        assert {e["loc"][-1] for e in partial.json()["detail"]} >= {"enabled", "read_only"}
        assert (await client.get(f"{base}/tool-settings")).json()[0]["enabled"] is False

        missing = await client.put(f"{base}/tool-settings/nope", json=_whole(enabled=False))
        assert missing.status_code == 422 and missing.json()["detail"]["code"] == "tool_not_found"
        conflict = await client.put(
            f"{base}/tool-settings/echo", json=_whole(read_only=True, destructive=True)
        )
        assert conflict.status_code == 422
        assert conflict.json()["detail"]["code"] == "tool_flags_conflict"
        assert (
            await client.put(f"{_BASE}/{uuid.uuid4()}/tool-settings/x", json=_whole())
        ).status_code == 404

        # Read tools: nothing to connect with here (the service has no auth), so the bridge
        # is asked with no credential; the fake runner answers a listing.
        read = await client.post(f"{base}/read-tools?revision_id={world.revision.id}")
        assert read.status_code == 409  # that version is the published one
        assert read.json()["detail"]["code"] == "read_tools_published"
        unknown = await client.post(f"{base}/read-tools?revision_id={uuid.uuid4()}")
        assert unknown.status_code == 404
        code = await client.post(
            _BASE, json={"display_name": "Code", "runtime": "python", "source": "x = 1\n"}
        )
        refused = await client.post(f"{_BASE}/{code.json()['id']}/read-tools")
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "tools_not_readable"


@pytest.mark.asyncio
async def test_reading_the_tools_of_a_published_version_is_a_409_with_a_named_code(db, runner):
    from backend.tests.fixtures.service_calls import make_service_world
    from backend.tests.integration.test_service_stdio_mcp import _world_tool

    admin_user = await make_user(db, is_admin=True)
    world = await make_service_world(
        db, runner, runtime="stdio_mcp", source=NPM_SPEC, tools=[_world_tool("echo")]
    )
    async with _client(_app(admin_user)) as client:
        refused = await client.post(
            f"{_BASE}/{world.service.id}/read-tools?revision_id={world.revision.id}"
        )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "read_tools_published"
