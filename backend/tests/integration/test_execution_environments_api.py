"""Execution environments: the
``/api/admin/tools/environments`` REST adapter (admin-only, status
codes, the structured 422) and the Admin Assistant tools behind the confirm
gate — both over ``backend.services.execution_environments``, whose own
behaviour ``test_execution_environments.py`` covers.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.environments import EnvironmentTool
from backend.db.models.governance import AdminAction
from backend.main import create_app
from backend.sandbox_runner.schemas import EnvironmentImagesRemoved
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import execution_environments as env_svc
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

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
# REST adapter
# ---------------------------------------------------------------------------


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


_BASE = "/api/admin/tools/environments"


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_route(db):
    user = await make_user(db)
    eid = uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        calls = [
            client.get(_BASE),
            client.post(_BASE, json={"display_name": "X"}),
            client.get(f"{_BASE}/{eid}"),
            client.patch(f"{_BASE}/{eid}", json={"max_instances": 2}),
            client.delete(f"{_BASE}/{eid}"),
        ]
        for call in calls:
            assert (await call).status_code == 403


@pytest.mark.asyncio
async def test_api_crud_status_codes_and_structured_422(db):
    admin = await make_user(db, is_admin=True)
    body = {
        "display_name": "Web browser",
        "packages": ["chromium"],
        "internet_access": True,
        "tools": [
            {
                "name": "screenshot",
                "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}},
                "argv_template": ["shot", "--url", "{url}"],
                "read_only": True,
            }
        ],
    }
    async with _client(_app(admin)) as client:
        resp = await client.post(_BASE, json=body)
        assert resp.status_code == 201, resp.text
        created = resp.json()
        eid = created["id"]
        assert "name" not in created
        assert created["tools"][0]["position"] == 0
        assert created["tools"][0]["timeout_seconds"] == 60
        assert "screenshot" in created["manifest_tool_names"]

        # Display names are unique across every tool source, ignoring case.
        dup = await client.post(_BASE, json={**body, "display_name": "WEB browser"})
        assert dup.status_code == 409
        assert dup.json()["detail"] == "A tool source with that name already exists."
        # No ignored transition field: a stray ``name`` is a 422.
        named = await client.post(_BASE, json={**body, "display_name": "Other", "name": "x"})
        assert named.status_code == 422

        refused = await client.post(
            _BASE,
            json={
                **body,
                "tools": [{**body["tools"][0], "argv_template": ["shot", "{link}", "{url}"]}],
            },
        )
        assert refused.status_code == 422
        assert refused.json()["detail"] == {
            "code": "argv_placeholder_unknown",
            "field": "tools[0].argv_template[1]",
            "message": refused.json()["detail"]["message"],
        }

        listed = await client.get(_BASE)
        assert eid in [e["id"] for e in listed.json()]
        assert (await client.get(f"{_BASE}/{eid}")).json()["packages"] == ["chromium"]

        patched = await client.patch(
            f"{_BASE}/{eid}", json={"exec_tool_enabled": True, "max_instances": 7}
        )
        assert patched.status_code == 200
        assert patched.json()["max_instances"] == 7
        assert "exec" in patched.json()["manifest_tool_names"]
        assert [t["name"] for t in patched.json()["tools"]] == ["screenshot"]

        bad_patch = await client.patch(f"{_BASE}/{eid}", json={"packages": ["Bad Name"]})
        assert bad_patch.status_code == 422
        assert bad_patch.json()["detail"]["code"] == "package_name_invalid"

        # The generic MCP server listing sees it too, as kind "environment".
        servers = (await client.get("/api/admin/tools/mcp-servers")).json()
        assert [s["kind"] for s in servers if s["id"] == eid] == ["environment"]

        assert (await client.get(f"{_BASE}/{uuid.uuid4()}")).status_code == 404
        assert (await client.patch(f"{_BASE}/{uuid.uuid4()}", json={})).status_code == 404
        assert (await client.delete(f"{_BASE}/{eid}")).status_code == 204
        assert (await client.get(f"{_BASE}/{eid}")).status_code == 404
        assert (await client.delete(f"{_BASE}/{eid}")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "code", "field"),
    [
        ({"packages": ["curl\n"]}, "package_name_invalid", "packages[0]"),
        ({"base_image": "debian:trixie-slim\n"}, "base_image_invalid", "base_image"),
        (
            {"tools": [{"name": "shot\n", "argv_template": ["shot"]}]},
            "tool_name_invalid",
            "tools[0].name",
        ),
        (
            {
                "tools": [
                    {
                        "name": "shot",
                        "input_schema": {
                            "type": "object",
                            "properties": {"url\n": {"type": "string"}},
                        },
                        "argv_template": ["shot"],
                    }
                ]
            },
            "input_schema_property_invalid",
            "tools[0].input_schema.properties.url\n",
        ),
    ],
)
async def test_create_refuses_with_a_structured_422_never_a_500(db, override, code, field):
    """A trailing newline passes Python's ``$`` but not Postgres's: the
    validator must refuse it (422), not let the CHECK raise (500) or let it
    in (201)."""
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        resp = await client.post(_BASE, json={"display_name": "Env", **override})
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert (detail["code"], detail["field"]) == (code, field)


# ---------------------------------------------------------------------------
# The generic /api/admin/tools/mcp-servers routes on an environment row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generic_mcp_server_routes_refuse_what_an_environment_does_not_have(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = (await client.post(_BASE, json={"display_name": "Generic probe"})).json()
        eid = created["id"]
        generic = f"/api/admin/tools/mcp-servers/{eid}"
        own_route = f"/api/admin/tools/environments/{eid}"

        for body in (
            {"base_url": "https://x.example"},
            {"auth_type": "oauth"},
            {"oauth_token_url": "https://x.example/token"},
            {"static_api_key": "k"},
        ):
            resp = await client.patch(generic, json=body)
            assert resp.status_code == 422, (body, resp.text)
            assert own_route in resp.json()["detail"]

        refresh = await client.post(f"{generic}/refresh")
        assert refresh.status_code == 400
        assert own_route in refresh.json()["detail"]
        test = await client.post(f"{generic}/test")
        assert test.status_code == 400
        assert own_route in test.json()["detail"]
        delete = await client.delete(generic)
        assert delete.status_code == 409
        assert own_route in delete.json()["detail"]

        # A blank display name would lock the environment (its own PATCH
        # validates the merged name) and blank its built-in descriptions.
        for blank in (" ", ""):
            resp = await client.patch(generic, json={"display_name": blank})
            assert resp.status_code == 422, resp.text
        assert (await client.get(own_route)).json()["display_name"] == "Generic probe"

        # What stays: reads, the display name, enable/disable.
        assert (await client.get(generic)).json()["kind"] == "environment"
        renamed = await client.patch(generic, json={"display_name": "Renamed"})
        assert renamed.status_code == 200, renamed.text
        assert (await client.post(f"{generic}/disable")).json()["enabled"] is False
        assert (await client.post(f"{generic}/enable")).json()["enabled"] is True
        assert (await client.get(own_route)).json()["display_name"] == "Renamed"
        assert (await client.delete(own_route)).status_code == 204


@pytest.mark.asyncio
async def test_generic_patch_refuses_a_blank_display_name_for_every_kind(db):
    admin = await make_user(db, is_admin=True)
    server = McpServer(
        display_name="Native",
        base_url="https://x.example",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    async with _client(_app(admin)) as client:
        resp = await client.patch(
            f"/api/admin/tools/mcp-servers/{server.id}", json={"display_name": "  "}
        )
        assert resp.status_code == 422, resp.text
        assert "display_name" in resp.json()["detail"]
    await db.refresh(server)
    assert server.display_name == "Native"


# ---------------------------------------------------------------------------
# Admin Assistant tools
# ---------------------------------------------------------------------------


def _ctx() -> AdminToolAuditCtx:
    return AdminToolAuditCtx(audit_event_id=uuid.uuid4())


async def _run(tool_name: str, args: dict, actor, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        get_admin_tool(tool_name), args, actor=actor, audit_ctx=_ctx(), **kwargs
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


class _RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[uuid.UUID] = []

    async def remove_environment_images(self, environment_id, *, timeout):
        self.calls.append(environment_id)
        return EnvironmentImagesRemoved(removed=1, in_use=0)


@pytest.mark.asyncio
async def test_both_delete_paths_ask_the_runner_to_remove_the_images(session_factory, monkeypatch):
    """The REST route and the Admin Assistant's tool both go
    through the one service function, which asks the runner once per delete
    (and not for a delete that found nothing)."""
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    runner = _RecordingRunner()
    use_fake_runner_monkeypatch(monkeypatch, runner)
    via_rest = await env_svc.create_execution_environment(
        actor, ExecutionEnvironmentCreate(display_name=f"REST {uuid.uuid4().hex[:6]}")
    )
    async with _client(_app(user)) as client:
        assert (await client.delete(f"{_BASE}/{via_rest.id}")).status_code == 204
        assert (await client.delete(f"{_BASE}/{via_rest.id}")).status_code == 404
    assert runner.calls == [via_rest.id]

    via_tool = await env_svc.create_execution_environment(
        actor, ExecutionEnvironmentCreate(display_name=f"Tool {uuid.uuid4().hex[:6]}")
    )
    deleted = await _run(
        "delete_environment",
        {"environment_id": str(via_tool.id)},
        actor,
        confirmed=True,
    )
    assert deleted.status == "success", deleted.error
    assert runner.calls == [via_rest.id, via_tool.id]


def test_tools_are_registered_with_the_right_mutating_flag():
    expected = {
        "list_environments": False,
        "get_environment": False,
        "create_environment": True,
        "update_environment": True,
        "delete_environment": True,
    }
    for name, mutating in expected.items():
        tool = get_admin_tool(name)
        assert tool is not None, name
        assert tool.mutating is mutating, name


@pytest.mark.asyncio
async def test_admin_tools_crud_through_the_confirm_gate(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    display_name = f"Assistant env {uuid.uuid4().hex[:6]}"
    create_args = {
        "display_name": display_name,
        "packages": ["python3"],
        "tools": [{"name": "py_version", "argv_template": ["python3", "--version"]}],
    }

    # Declined: nothing created.
    calls: list = []

    async def _decline(tool, args):
        calls.append(tool.name)
        return False

    declined = await _run("create_environment", create_args, actor, confirm_cb=_decline)
    assert declined.status == "declined"
    assert calls == ["create_environment"]
    # No confirm callback and not confirmed: blocked, nothing created.
    blocked = await _run("create_environment", create_args, actor)
    assert blocked.status != "success"
    async with session_factory() as s:
        count = await s.execute(
            select(func.count())
            .select_from(McpServer)
            .where(McpServer.display_name == display_name)
        )
        assert count.scalar_one() == 0

    # Approved.
    async def _approve(tool, args):
        return True

    created = await _run("create_environment", create_args, actor, confirm_cb=_approve)
    assert created.status == "success", created.error
    eid = str(created.payload.id)

    listed = await _run("list_environments", {}, actor)
    assert listed.status == "success"
    assert eid in [str(e.id) for e in listed.payload]
    got = await _run("get_environment", {"environment_id": eid}, actor)
    assert got.payload.manifest_tool_names == [
        "session_start",
        "session_end",
        "py_version",
        "read_file",
        "write_file",
        "import_attachment",
    ]

    refused = await _run(
        "update_environment",
        {"environment_id": eid, "tools": [{"name": "write_file", "argv_template": ["x"]}]},
        actor,
        confirmed=True,
    )
    assert refused.status == "error"
    assert "built-in" in refused.error

    updated = await _run(
        "update_environment",
        {"environment_id": eid, "max_instances": 2},
        actor,
        confirmed=True,
    )
    assert updated.status == "success", updated.error
    assert updated.payload.max_instances == 2
    assert [t.name for t in updated.payload.tools] == ["py_version"]  # tools untouched

    deleted = await _run("delete_environment", {"environment_id": eid}, actor, confirmed=True)
    assert deleted.status == "success"
    missing = await _run("get_environment", {"environment_id": eid}, actor)
    assert missing.status == "error"

    async with session_factory() as s:
        actions = (
            (
                await s.execute(
                    select(AdminAction.action_type).where(AdminAction.admin_user_id == user.id)
                )
            )
            .scalars()
            .all()
        )
    assert sorted(actions) == sorted(
        [
            AdminActionType.EXECUTION_ENVIRONMENT_CREATED.value,
            AdminActionType.EXECUTION_ENVIRONMENT_UPDATED.value,
            AdminActionType.EXECUTION_ENVIRONMENT_DELETED.value,
        ]
    )


# ---------------------------------------------------------------------------
# Structured argv templates
# ---------------------------------------------------------------------------

_GROUPED_TOOL = {
    "name": "convert",
    "input_schema": {
        "type": "object",
        "properties": {
            "input": {"type": "string", "x-collhive-allow-leading-dash": True},
            "quality": {"type": "integer"},
            "strip": {"type": "boolean"},
        },
        "required": ["input"],
    },
    "argv_template": [
        "convert",
        "{input}",
        {"when": "quality", "tokens": ["-quality", "{quality}"]},
        {"when": "strip", "tokens": ["--strip"]},
        "out.jpg",
    ],
}


@pytest.mark.asyncio
async def test_api_round_trips_a_template_with_groups(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        resp = await client.post(_BASE, json={"display_name": "Img", "tools": [_GROUPED_TOOL]})
        assert resp.status_code == 201, resp.text
        created = resp.json()
        assert created["tools"][0]["argv_template"] == _GROUPED_TOOL["argv_template"]
        assert created["tools"][0]["input_schema"] == _GROUPED_TOOL["input_schema"]
        got = (await client.get(f"{_BASE}/{created['id']}")).json()
        assert got["tools"][0]["argv_template"] == _GROUPED_TOOL["argv_template"]
        # Sending back what was read changes nothing.
        resp = await client.patch(f"{_BASE}/{created['id']}", json={"tools": got["tools"]})
        assert resp.status_code == 200, resp.text
        assert resp.json()["tools"][0]["argv_template"] == _GROUPED_TOOL["argv_template"]
    stored = (
        await db.execute(
            select(EnvironmentTool.argv_template).where(
                EnvironmentTool.environment_id == uuid.UUID(created["id"])
            )
        )
    ).scalar_one()
    assert stored == _GROUPED_TOOL["argv_template"]


def _with(argv, **props) -> dict:
    return {
        "tools": [
            {
                "name": "t",
                "input_schema": {
                    "type": "object",
                    "properties": props,
                    **({"required": ["q"]} if "q" in props else {}),
                },
                "argv_template": argv,
            }
        ]
    }


_BOOL = {"type": "boolean"}
_INT = {"type": "integer"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "code", "field"),
    [
        (_with(["x", "{f}"], f=_BOOL), "argv_boolean_placeholder", "tools[0].argv_template[1]"),
        (
            _with(["x", "{q}", {"when": "q", "tokens": ["-v"]}], q=_INT),
            "argv_group_condition_required",
            "tools[0].argv_template[2].when",
        ),
        (
            _with(["x", {"when": "nope", "tokens": ["-v"]}]),
            "argv_group_condition_unknown",
            "tools[0].argv_template[1].when",
        ),
        (
            _with([{"when": "f", "tokens": ["ls"]}], f=_BOOL),
            "argv_program_templated",
            "tools[0].argv_template[0]",
        ),
        (
            _with(["x", {"when": "f", "tokens": []}], f=_BOOL),
            "argv_group_invalid",
            "tools[0].argv_template[1]",
        ),
        (
            _with(["x", "{s}"], s={"type": "string", "x-collhive-allow-leading-dash": "yes"}),
            "input_schema_property_invalid",
            "tools[0].input_schema.properties.s",
        ),
        (
            _with(["x", "{s}"], s={"type": "string", "default": "-v"}),
            "input_schema_value_leading_dash",
            "tools[0].input_schema.properties.s",
        ),
    ],
)
async def test_group_rules_refuse_with_a_structured_422(db, override, code, field):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        resp = await client.post(_BASE, json={"display_name": "Env", **override})
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert (detail["code"], detail["field"]) == (code, field)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item",
    [
        {"when": "f", "tokens": [{"when": "f", "tokens": ["-v"]}]},  # nested
        {"when": "f", "tokens": ["-v"], "if_true": False},  # an unknown key
        3,
    ],
)
async def test_a_nested_or_unknown_shaped_item_never_reaches_the_service(db, item):
    """The request schema (``ArgvGroup``, extra keys forbidden) refuses it
    first, with FastAPI's own 422."""
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        resp = await client.post(_BASE, json={"display_name": "Env", **_with(["x", item], f=_BOOL)})
    assert resp.status_code == 422, resp.text
    assert isinstance(resp.json()["detail"], list)


@pytest.mark.asyncio
async def test_admin_assistant_writes_and_refuses_groups(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    created = await _run(
        "create_environment",
        {"display_name": f"Img {uuid.uuid4().hex[:6]}", "tools": [_GROUPED_TOOL]},
        actor,
        confirmed=True,
    )
    assert created.status == "success", created.error
    try:
        tool = created.payload.tools[0]
        assert [
            item if isinstance(item, str) else item.model_dump() for item in tool.argv_template
        ] == _GROUPED_TOOL["argv_template"]
        refused = await _run(
            "update_environment",
            {"environment_id": str(created.payload.id), **_with(["x", "{f}"], f=_BOOL)},
            actor,
            confirmed=True,
        )
        assert refused.status == "error"
        assert "boolean" in refused.error
    finally:
        await _run(
            "delete_environment",
            {"environment_id": str(created.payload.id)},
            actor,
            confirmed=True,
        )


def test_the_assistant_tool_descriptions_state_the_group_rules():
    for name in ("create_environment", "update_environment"):
        description = get_admin_tool(name).description
        for phrase in ("only when", "x-collhive-allow-leading-dash", "never a placeholder"):
            assert phrase in description, (name, phrase)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_item",
    [{"when": "quality", "tokens": "abc"}, {"foo": 1}, {"when": "quality", "tokens": []}],
)
async def test_a_malformed_stored_group_reads_back_and_is_refused_on_save(db, bad_item):
    """The CHECK does not look inside a group, so a row written around the
    service can hold one ``ArgvGroup`` cannot parse. GET must not 500: the
    item reads back as its JSON text, and saving that back is refused at
    the very item."""
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = (
            await client.post(_BASE, json={"display_name": "Img", "tools": [_GROUPED_TOOL]})
        ).json()
        eid = uuid.UUID(created["id"])
        bad = [*_GROUPED_TOOL["argv_template"][:2], bad_item, *_GROUPED_TOOL["argv_template"][3:]]
        await db.execute(
            update(EnvironmentTool)
            .where(EnvironmentTool.environment_id == eid)
            .values(argv_template=bad)
        )
        await db.flush()

        resp = await client.get(f"{_BASE}/{eid}")
        assert resp.status_code == 200, resp.text
        read = resp.json()["tools"][0]
        assert read["argv_template"][2] == json.dumps(bad_item, sort_keys=True)
        assert (await client.get(_BASE)).status_code == 200

        resp = await client.patch(f"{_BASE}/{eid}", json={"tools": [read]})
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert (detail["code"], detail["field"]) == (
            "argv_template_invalid",
            "tools[0].argv_template[2]",
        )
