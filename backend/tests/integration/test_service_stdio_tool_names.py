"""A stdio MCP service's tool names: an MCP server's own names -
camelCase, hyphenated, even an environment's built-in ``read_file`` - work end to end.

The model-facing name of an attached tool is its own name, made unique PER SERVER by the
persona's tool registration (``PersonaSubagent.run``: the server's id is added when two
attached servers publish one name). Calls are dispatched by (server id, tool name), never by
the model-facing name, and the ask-before-running settings, the security-profile tool entries and
``persona_servers.tool_names`` all key on (server id, the tool's own name) as free text. These
tests attach an environment AND a stdio service that both have ``read_file`` to one persona.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ProfileEffect,
)
from backend.db.models.configuration import McpServer
from backend.mcp_client.mutating import infer_mutating
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.services import persona_servers
from backend.services.tool_confirm import decide_ask, set_tool_ask_mode
from backend.tests.fixtures.environment_sessions import SessionRunner, make_environment, use_runner
from backend.tests.fixtures.persona_access import attach_server
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.fixtures.service_calls import ServiceRunner, use_service_runner
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_service_stdio_mcp import _stdio_world, _world_tool

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DENY = ProfileEffect.DENY

NAMES = ("read_file", "getTinyImage", "get-tiny-image")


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


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.tool_confirm.write_admin_action"),
        patch("backend.services.persona_servers.write_admin_action"),
    ):
        yield


async def _world(db):
    runner = ServiceRunner()
    env_runner = SessionRunner()
    with use_service_runner(runner), use_runner(env_runner):
        environment = await make_environment(db, env_runner)
        world = await _stdio_world(
            db,
            runner,
            tools=[_world_tool("read_file", read_only=True)] + [_world_tool(n) for n in NAMES[1:]],
        )
        await attach_server(db, world.persona.id, environment.id, None)
        yield world, environment, runner


@pytest_asyncio.fixture
async def worlds(db):
    gen = _world(db)
    yield await gen.__anext__()
    await gen.aclose()


def _run_model(offered: list[set[str]], call: dict | None = None):
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append({t.name for t in info.function_tools})
        n[0] += 1
        if call and n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=call["name"], args=call["args"])])
        return ModelResponse(parts=[TextPart(content="done")])

    return fn


async def _run(db, world, fn):
    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        return await PersonaSubagent(world.persona.id, None).run(
            user_id=world.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="go",
            db=db,
        )


@pytest.mark.asyncio
async def test_two_servers_with_the_same_tool_name_are_told_apart_per_server(db, worlds):
    world, environment, runner = worlds
    offered: list[set[str]] = []
    with use_service_runner(runner):
        await _run(db, world, _run_model(offered))
    names = offered[0]
    # `read_file` is published by BOTH servers: each gets the server's id as a discriminator.
    assert f"read_file__{environment.id.hex}" in names
    assert f"read_file__{world.service.id.hex}" in names
    assert "read_file" not in names
    # The names that are unique stay as the server wrote them (camelCase, hyphens).
    assert {"getTinyImage", "get-tiny-image"} <= names


@pytest.mark.asyncio
async def test_the_call_goes_to_the_server_the_name_belongs_to(db, worlds):
    world, environment, runner = worlds
    offered: list[set[str]] = []
    call = {"name": f"read_file__{world.service.id.hex}", "args": {"text": "x"}}
    with use_service_runner(runner):
        await _run(db, world, _run_model(offered, call))
    # The service's runner got the call; nothing went to the environment's tool.
    assert [req.payload["tool"] for _s, req in runner.requests] == ["read_file"]


@pytest.mark.asyncio
async def test_a_hyphenated_and_a_camel_case_name_work_through_every_key(db, worlds):
    world, environment, runner = worlds
    admin = world.admin
    service_id = world.service.id
    server = await db.get(McpServer, service_id)
    manifest = {t["name"] for t in (await resolve_server_manifest(db, server))["tools"]}
    assert set(NAMES) <= manifest

    # persona_servers.tool_names: validated against the manifest, kept as written.
    item = await persona_servers.set_persona_server(
        admin, world.persona.id, service_id, ["get-tiny-image", "getTinyImage"]
    )
    assert set(item.tool_names) == {"get-tiny-image", "getTinyImage"}
    offered: list[set[str]] = []
    with use_service_runner(runner):
        await _run(db, world, _run_model(offered))
    assert {"getTinyImage", "get-tiny-image"} <= offered[0]
    assert not any(n.startswith("read_file__" + service_id.hex) for n in offered[0])
    await attach_server(db, world.persona.id, service_id, None)

    # The ask setting is keyed (server, the tool's own name).
    await set_tool_ask_mode(admin, service_id, "get-tiny-image", "dont_ask")
    await set_tool_ask_mode(admin, service_id, "getTinyImage", "ask")
    mutating = await infer_mutating(db, service_id, "getTinyImage")
    assert (
        await decide_ask(db, service_id, "getTinyImage", mutating=mutating, user_id=None)
    ).ask is True
    assert (
        await decide_ask(db, service_id, "get-tiny-image", mutating=True, user_id=None)
    ).ask is False
    assert (
        await decide_ask(db, service_id, "read_file", mutating=False, user_id=None)
    ).source == "workspace"

    # A security profile's tool entry names the same (server, name).
    await assign_profile(db, world.user.id, tools={(service_id, "get-tiny-image"): DENY})
    offered.clear()
    with use_service_runner(runner):
        await _run(db, world, _run_model(offered))
    assert "get-tiny-image" not in offered[0] and "getTinyImage" in offered[0]
    # The other still runs end to end.
    with use_service_runner(runner):
        await _run(db, world, _run_model([], {"name": "getTinyImage", "args": {}}))
    assert "getTinyImage" in [req.payload["tool"] for _s, req in runner.requests]
