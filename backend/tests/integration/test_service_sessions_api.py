"""The admin's kept-open process routes: ``GET`` and ``DELETE``
``/api/admin/tools/services/{id}/sessions``, admin-only, the structured answers, and the
service's new lifecycle fields on the REST adapter. The behaviour is in
``test_service_sessions.py``."""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.main import create_app
from backend.services import me as me_service
from backend.tests.fixtures.persona_access import connect
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    make_service_world,
    use_service_runner,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_service_sessions import SPEC, TOOL
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
BASE = "/api/admin/tools/services"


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
def _no_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_sessions.write_admin_action") as audit,
    ):
        yield audit


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def _client(user, *, admin: bool = True) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _world(db, runner):
    world = await make_service_world(
        db, runner, tools=[TOOL], runtime="stdio_mcp", source=SPEC, auth_type="static_api_key"
    )
    await me_service.set_static_credential(world.user.id, world.service.id, "cred-one-aaaaaaaa")
    return world


@pytest.mark.asyncio
async def test_the_session_routes_are_admin_only(db):
    user = await make_user(db)
    sid = uuid.uuid4()
    async with _client(user, admin=False) as client:
        assert (await client.get(f"{BASE}/{sid}/sessions")).status_code == 403
        assert (await client.delete(f"{BASE}/{sid}/sessions/{'a' * 64}")).status_code == 403


@pytest.mark.asyncio
async def test_list_and_end_a_session_over_rest(db, runner, _no_audit_writes):
    world = await _world(db, runner)
    other = await make_user(db)
    await connect(db, other.id, world.persona.id)
    await me_service.set_static_credential(other.id, world.service.id, "cred-two-bbbbbbbb")
    await drive(world, db, {"timezone": "UTC"}, tool="get_current_time")
    await drive(world, db, {"timezone": "UTC"}, tool="get_current_time", user=other)

    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        listed = await client.get(f"{BASE}/{world.service.id}/sessions")
        assert listed.status_code == 200, listed.text
        rows = listed.json()
        assert len(rows) == 2
        assert set(rows[0]) == {
            "id",
            "container_id",
            "user",
            "revision_id",
            "revision_number",
            "started_at",
            "last_used_at",
            "busy",
            "requests",
        }
        assert set(rows[0]["user"]) == {"id", "display_name", "email"}
        assert "cred-" not in json.dumps(rows)

        ended = await client.delete(f"{BASE}/{world.service.id}/sessions/{rows[0]['id']}")
        assert ended.status_code == 200 and ended.json() == {"ended": True}
        again = await client.delete(f"{BASE}/{world.service.id}/sessions/{rows[0]['id']}")
        assert again.json() == {"ended": False}
        assert len((await client.get(f"{BASE}/{world.service.id}/sessions")).json()) == 1
        assert (await client.get(f"{BASE}/{uuid.uuid4()}/sessions")).status_code == 404
        assert (
            await client.delete(f"{BASE}/{uuid.uuid4()}/sessions/{rows[0]['id']}")
        ).status_code == 404
    assert _no_audit_writes.call_count == 1


@pytest.mark.asyncio
async def test_the_rest_adapter_takes_and_refuses_the_lifecycle_fields(db, runner):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        created = await client.post(
            BASE,
            json={
                "display_name": "Kept",
                "runtime": "stdio_mcp",
                "source": SPEC,
                "session_idle_seconds": 90,
            },
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert (body["lifecycle"], body["lifecycle_options"], body["session_idle_seconds"]) == (
            "per_user",
            ["per_call", "per_user"],
            90,
        )
        assert body["max_warm_sessions_allowed"] == 5
        patched = await client.patch(f"{BASE}/{body['id']}", json={"lifecycle": "per_call"})
        assert patched.json()["lifecycle"] == "per_call"
        refused = await client.patch(f"{BASE}/{body['id']}", json={"session_idle_seconds": 30})
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "session_idle_out_of_range"
        wrong = await client.patch(f"{BASE}/{body['id']}", json={"lifecycle": "forever"})
        assert wrong.status_code == 422
        code = await client.post(
            BASE,
            json={"display_name": "Code", "runtime": "python", "lifecycle": "per_user"},
        )
        assert code.status_code == 422
        assert code.json()["detail"]["code"] == "lifecycle_not_supported"
