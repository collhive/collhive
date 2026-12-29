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
