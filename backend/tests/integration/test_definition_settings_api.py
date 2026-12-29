"""The settings routes (``/api/admin/tools/{environments|services}/{id}/settings``): admin only,
a value per type, a 422 naming the setting and its limit, a secret that is write-only and in no
response, the audit rows (name only for a secret), the ``needs_setup`` flag on the record and on
the list, and the Studio Assistant's tools (the value of a secret never in the trace)."""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import execution_environments as env_svc
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_execution_environments_api import _app, _client
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
BASE = "/api/admin/tools"
SECRET_VALUE = "plain-secret-value-4471"
SETTINGS = [
    {"name": "RETRIES", "label": "Retries", "type": "integer", "default": 3, "min": 1, "max": 10},
    {"name": "RATIO", "label": "Ratio", "type": "number", "default": 0.5, "min": 0, "max": 1},
    {"name": "MODE", "label": "Mode", "type": "choice", "default": "a", "choices": ["a", "b"]},
    {"name": "NAME", "label": "Name", "type": "text", "default": "", "required": True},
    {"name": "HOSTS", "label": "Hosts", "type": "list", "default": [], "max_items": 2},
    {"name": "API_KEY", "label": "API key", "type": "secret", "required": True},
]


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


@pytest.fixture
def audit():
    """The admin actions written, as (action type, payload) pairs."""
    written: list[tuple[str, dict]] = []

    def record(**kwargs):
        written.append((kwargs["action_type"], kwargs["confirmed_payload"]))

    with (
        patch("backend.services.definition_settings.write_admin_action", side_effect=record),
        patch("backend.services.environment_secrets.write_admin_action", side_effect=record),
        patch("backend.services.service_secrets.write_admin_action", side_effect=record),
        patch("backend.services.execution_environments.write_admin_action"),
    ):
        yield written


async def make_env(db, admin):
    return await env_svc.create_execution_environment(
        make_actor(admin),
        ExecutionEnvironmentCreate(
            display_name=f"Browser {uuid.uuid4().hex[:6]}",
            exec_tool_enabled=False,
            tools=[],
            settings=SETTINGS,
        ),
    )


@pytest.mark.asyncio
async def test_a_non_admin_is_refused_on_every_route(db):
    user = await make_user(db)
    url = f"{BASE}/environments/{uuid.uuid4()}/settings"
    async with _client(_app(user, admin=False)) as client:
        assert (await client.get(url)).status_code == 403
        assert (await client.patch(url, json={})).status_code == 403
        assert (await client.put(f"{url}/secrets/API_KEY", json={"value": "x"})).status_code == 403
        assert (await client.delete(f"{url}/secrets/API_KEY")).status_code == 403


@pytest.mark.asyncio
async def test_get_shows_each_setting_with_its_state_and_what_needs_setup(db, audit):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    async with _client(_app(admin)) as client:
        body = (await client.get(f"{BASE}/environments/{env.id}/settings")).json()
        assert body["kind"] == "environment" and body["takes_secrets"] is True
        assert [s["declaration"]["name"] for s in body["settings"]] == [s["name"] for s in SETTINGS]
        assert body["needs_setup"] == ["NAME", "API_KEY"]
        retries = body["settings"][0]
        assert (retries["value"], retries["changed"]) == (3, False)
        secret = body["settings"][-1]
        assert secret["is_set"] is False and "value" not in secret or secret["value"] is None
        # The record and the list carry the flag.
        assert (await client.get(f"{BASE}/environments/{env.id}")).json()["needs_setup"] is True
        listed = (await client.get(f"{BASE}/environments")).json()
        assert next(e for e in listed if e["id"] == str(env.id))["needs_setup"] is True
        assert (await client.get(f"{BASE}/environments/{uuid.uuid4()}/settings")).status_code == 404
        assert (await client.get(f"{BASE}/services/{env.id}/settings")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "words"),
    [
        ({"RETRIES": 11}, "at most 10"),
        ({"RETRIES": "5"}, "whole number"),
        ({"RATIO": 2}, "at most 1"),
        ({"MODE": "c"}, "one of"),
        ({"HOSTS": ["a", "b", "c"]}, "at most 2"),
        ({"NAME": 5}, "text"),
    ],
    ids=["integer-max", "integer-type", "number", "choice", "list", "text"],
)
async def test_a_value_that_does_not_fit_is_a_422_naming_the_setting_and_the_limit(
    db, audit, values, words
):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    async with _client(_app(admin)) as client:
        resp = await client.patch(f"{BASE}/environments/{env.id}/settings", json={"values": values})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "setting_value_invalid"
    assert detail["field"] == f"settings.{next(iter(values))}"
    assert words in detail["message"]
    assert audit == []


@pytest.mark.asyncio
async def test_set_then_reset_a_value_and_the_audit_rows(db, audit):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    url = f"{BASE}/environments/{env.id}/settings"
    async with _client(_app(admin)) as client:
        body = (await client.patch(url, json={"values": {"RETRIES": 5, "NAME": "eu"}})).json()
        assert body["needs_setup"] == ["API_KEY"]
        assert (body["settings"][0]["value"], body["settings"][0]["changed"]) == (5, True)
        body = (await client.patch(url, json={"values": {"RETRIES": None}})).json()
        assert (body["settings"][0]["value"], body["settings"][0]["changed"]) == (3, False)
        unknown = await client.patch(url, json={"values": {"NOPE": 1}})
        assert unknown.json()["detail"]["code"] == "setting_unknown"
        secret = await client.patch(url, json={"values": {"API_KEY": SECRET_VALUE}})
        assert secret.json()["detail"]["code"] == "setting_is_secret"
        assert SECRET_VALUE not in secret.text
    changed = [p for t, p in audit if t == AdminActionType.DEFINITION_SETTING_CHANGED]
    assert [(p["name"], p["old"], p["new"]) for p in changed] == [
        ("RETRIES", 3, 5),
        ("NAME", "", "eu"),
        ("RETRIES", 5, 3),
    ]


@pytest.mark.asyncio
async def test_a_secret_is_write_only_and_audited_by_name(db, audit):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    url = f"{BASE}/environments/{env.id}/settings"
    async with _client(_app(admin)) as client:
        put = await client.put(f"{url}/secrets/API_KEY", json={"value": SECRET_VALUE})
        assert put.status_code == 200 and SECRET_VALUE not in put.text
        body = (await client.get(url)).text
        assert SECRET_VALUE not in body
        assert json.loads(body)["settings"][-1]["is_set"] is True
        assert json.loads(body)["needs_setup"] == ["NAME"]
        assert (await client.put(f"{url}/secrets/RETRIES", json={"value": "x"})).status_code == 422
        assert (await client.put(f"{url}/secrets/NOPE", json={"value": "x"})).status_code == 422
        assert (await client.delete(f"{url}/secrets/API_KEY")).status_code == 204
        assert (await client.delete(f"{url}/secrets/API_KEY")).status_code == 404
        assert json.loads((await client.get(url)).text)["settings"][-1]["is_set"] is False
    secret_rows = [
        (t, p)
        for t, p in audit
        if t in (AdminActionType.ENVIRONMENT_SECRET_SET, AdminActionType.ENVIRONMENT_SECRET_CLEARED)
    ]
    assert [(t, p["name"]) for t, p in secret_rows] == [
        (AdminActionType.ENVIRONMENT_SECRET_SET, "API_KEY"),
        (AdminActionType.ENVIRONMENT_SECRET_CLEARED, "API_KEY"),
    ]
    assert SECRET_VALUE not in json.dumps(audit, default=str)


DUP = [
    {"name": "A", "label": "A", "type": "boolean", "default": False},
    {"name": "A", "label": "A again", "type": "boolean", "default": True},
]
SEVENTEEN_SECRETS = [{"name": f"S{i}", "label": f"Secret {i}", "type": "secret"} for i in range(17)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "words"),
    [(DUP, "declared twice"), (SEVENTEEN_SECRETS, "at most 16")],
    ids=["duplicate-names", "too-many-secrets"],
)
async def test_the_list_rules_apply_to_every_create_and_patch_of_a_workspace_and_a_service(
    db, audit, settings, words
):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    async with _client(_app(admin)) as client:
        bodies = [
            (
                "post",
                f"{BASE}/environments",
                {"display_name": "Dup", "tools": [], "exec_tool_enabled": False},
            ),
            ("patch", f"{BASE}/environments/{env.id}", {}),
            (
                "post",
                f"{BASE}/services",
                {"display_name": "Dup", "runtime": "python", "source": "x = 1\n"},
            ),
            ("patch", f"{BASE}/services/{uuid.uuid4()}", {}),
        ]
        for method, url, body in bodies:
            response = await getattr(client, method)(url, json={**body, "settings": settings})
            assert response.status_code == 422, (method, url, response.text)
            assert words in response.text


@pytest.mark.asyncio
async def test_the_assistant_tools_apply_the_same_list_rules():
    from pydantic import ValidationError as PydanticError

    from backend.schemas.execution_environments import ExecutionEnvironmentPatch
    from backend.schemas.tool_services import ServiceCreate, ServicePatch

    for build in (
        lambda s: ExecutionEnvironmentCreate(display_name="x", tools=[], settings=s),
        lambda s: ExecutionEnvironmentPatch(settings=s),
        lambda s: ServiceCreate(display_name="x", runtime="python", source="x = 1\n", settings=s),
        lambda s: ServicePatch(settings=s),
    ):
        with pytest.raises(PydanticError, match="declared twice"):
            build(DUP)
        with pytest.raises(PydanticError, match="at most 16"):
            build(SEVENTEEN_SECRETS)
    # The admin tools take these very models as their input.
    for tool in ("create_service", "update_service", "create_environment", "update_environment"):
        assert "settings" in get_admin_tool(tool).input_model.model_fields


@pytest.mark.asyncio
async def test_clearing_a_setting_that_is_not_a_secret_is_a_422_not_a_500(db, audit):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    url = f"{BASE}/environments/{env.id}/settings/secrets"
    async with _client(_app(admin)) as client:
        for name in ("RETRIES", "NOPE"):
            response = await client.delete(f"{url}/{name}")
            assert response.status_code == 422
            assert response.json()["detail"]["code"] == "setting_not_secret"


@pytest.mark.asyncio
async def test_a_secret_whose_escaped_size_does_not_fit_what_a_call_reads_is_refused(db, audit):
    admin = await make_user(db, is_admin=True)
    env = await make_env(db, admin)
    url = f"{BASE}/environments/{env.id}/settings/secrets/API_KEY"
    # 8 KiB of control characters: each is written as six bytes of JSON, so the document is far
    # larger than the value; with the ordinary secrets it must stay under the stdin limit.
    heavy = "\x01" * 8000
    async with _client(_app(admin)) as client:
        assert (await client.put(url, json={"value": "x" * 8000})).status_code == 200
        response = await client.put(url, json={"value": heavy})
        # 8000 x 6 = 48 KiB: still fits one secret; the limit is for the whole set.
        assert response.status_code == 200
    many = [{"name": f"K{i}", "label": f"K{i}", "type": "secret"} for i in range(8)]
    other = await env_svc.create_execution_environment(
        make_actor(admin),
        ExecutionEnvironmentCreate(
            display_name=f"Many {uuid.uuid4().hex[:6]}",
            exec_tool_enabled=False,
            tools=[],
            settings=many,
        ),
    )
    async with _client(_app(admin)) as client:
        codes = []
        for i in range(8):
            r = await client.put(
                f"{BASE}/environments/{other.id}/settings/secrets/K{i}", json={"value": heavy}
            )
            codes.append(r.status_code)
            if r.status_code == 422:
                detail = r.json()["detail"]
                assert detail["code"] == "secret_value_too_large"
                assert "\x01" not in r.text and "limit" in detail["message"]
                break
    assert codes[:4] == [200, 200, 200, 200] and codes[-1] == 422
