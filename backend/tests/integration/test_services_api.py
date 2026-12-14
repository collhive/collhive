"""Services: the ``/api/admin/tools/services`` REST
adapter (admin-only, status codes, the structured 422) and the generic
``/api/admin/tools/mcp-servers`` routes' refusal of a service row - both over
``backend.services.tool_services``, whose behaviour ``test_services.py`` covers.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer
from backend.db.models.services import ServiceRevision
from backend.main import create_app
from backend.sandbox_runner.schemas import EnvironmentImagesRemoved
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/services"
_MCP = "/api/admin/tools/mcp-servers"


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


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_route(db):
    user = await make_user(db)
    sid, rid = uuid.uuid4(), uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        calls = [
            client.get(_BASE),
            client.post(_BASE, json={"display_name": "X", "runtime": "python"}),
            client.get(f"{_BASE}/{sid}"),
            client.patch(f"{_BASE}/{sid}", json={"enabled": False}),
            client.delete(f"{_BASE}/{sid}"),
            client.post(f"{_BASE}/{sid}/build"),
            client.get(f"{_BASE}/{sid}/revisions"),
            client.get(f"{_BASE}/{sid}/revisions/{rid}"),
            client.get(f"{_BASE}/containers"),
        ]
        for call in calls:
            assert (await call).status_code == 403


@pytest.mark.asyncio
async def test_crud_status_codes_the_structured_422_and_revisions(db, monkeypatch):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    admin = await make_user(db, is_admin=True)
    body = {
        "display_name": "Cloud files",
        "runtime": "node",
        "source": "export const a = 1",
        "npm_packages": ["lodash@4.17.21"],
        "network_allowlist": ["Cloud.Example.com"],
    }
    async with _client(_app(admin)) as client:
        created = await client.post(_BASE, json=body)
        assert created.status_code == 201, created.text
        data = created.json()
        service_id = data["id"]
        assert (data["runtime"], data["network_allowlist"], data["tools"]) == (
            "node",
            ["cloud.example.com"],
            [],
        )
        assert data["latest_revision"]["status"] == "queued"
        assert data["image_status"] == "building"
        assert data["latest_build"]["service_id"] == service_id
        assert "environment_id" not in data["latest_build"]

        assert (await client.get(_BASE)).json()[0]["id"] == service_id
        assert (await client.get(f"{_BASE}/{service_id}")).json()["display_name"] == "Cloud files"
        assert (await client.get(f"{_BASE}/{uuid.uuid4()}")).status_code == 404

        # Validation: a structured 422 {code, field, message}.
        refused = await client.post(
            _BASE, json={**body, "display_name": "Other", "pip_packages": ["x"]}
        )
        assert refused.status_code == 422
        detail = refused.json()["detail"]
        assert (detail["code"], detail["field"]) == ("pip_packages_need_python", "pip_packages")
        assert detail["message"]
        # More concurrent calls than the container's memory can give the floor each.
        crowded = await client.post(
            _BASE, json={**body, "display_name": "Crowded", "max_concurrent_calls": 8}
        )
        assert crowded.status_code == 422
        assert crowded.json()["detail"] == {
            "code": "max_concurrent_calls_too_high",
            "field": "max_concurrent_calls",
            "message": (
                "8 concurrent calls with 2048 MiB give each call 236 MiB; the minimum is 320 MiB. "
                "Lower concurrent calls to 5 or fewer, or raise memory to 2720 MiB or more."
            ),
        }
        tight = await client.patch(f"{_BASE}/{service_id}", json={"max_concurrent_calls": 6})
        assert tight.status_code == 422
        assert tight.json()["detail"]["code"] == "max_concurrent_calls_too_high"
        assert data["max_concurrent_calls_allowed"] == 5 and data["call_memory_mib"] == 377
        # A missing runtime is the framework's own 422; a stray `name` is refused.
        assert (await client.post(_BASE, json={"display_name": "R"})).status_code == 422
        named = await client.post(_BASE, json={**body, "name": "x"})
        assert named.status_code == 422
        # A taken name (any tool source) is a 409.
        assert (
            await client.post(_BASE, json={**body, "display_name": "CLOUD FILES"})
        ).status_code == 409

        # Patch: runtime is refused, other fields apply, a source change queues a revision.
        runtime = await client.patch(f"{_BASE}/{service_id}", json={"runtime": "python"})
        assert runtime.status_code == 422
        assert runtime.json()["detail"]["code"] == "runtime_immutable"
        patched = await client.patch(
            f"{_BASE}/{service_id}", json={"source": "export const b = 2", "enabled": False}
        )
        assert patched.status_code == 200
        assert (patched.json()["enabled"], patched.json()["source"]) == (
            False,
            "export const b = 2",
        )
        assert (
            await client.patch(f"{_BASE}/{uuid.uuid4()}", json={"enabled": True})
        ).status_code == 404
        bad = await client.patch(f"{_BASE}/{service_id}", json={"call_timeout_seconds": 0})
        assert (
            bad.status_code == 422 and bad.json()["detail"]["code"] == "call_timeout_out_of_range"
        )

        listed = await client.get(f"{_BASE}/{service_id}/revisions")
        assert listed.status_code == 200
        revisions = listed.json()
        assert [r["status"] for r in revisions] == ["queued", "queued"]
        assert "source" not in revisions[0] and "tools" not in revisions[0]
        one = await client.get(f"{_BASE}/{service_id}/revisions/{revisions[0]['id']}")
        assert one.status_code == 200
        assert one.json()["source"] == "export const b = 2" and one.json()["tools"] is None
        assert (
            await client.get(f"{_BASE}/{service_id}/revisions/{uuid.uuid4()}")
        ).status_code == 404
        assert (await client.get(f"{_BASE}/{uuid.uuid4()}/revisions")).status_code == 404

        # Build: 202, the open build for the hash, and a 404 for an unknown id.
        build = await client.post(f"{_BASE}/{service_id}/build")
        assert build.status_code == 202
        assert build.json()["service_id"] == service_id and build.json()["status"] == "queued"
        assert build.json()["image"].startswith(f"collhive-env/{service_id}:")
        assert (await client.post(f"{_BASE}/{uuid.uuid4()}/build")).status_code == 404

        # The environments API does not see it.
        assert (await client.get(f"/api/admin/tools/environments/{service_id}")).status_code == 404
        assert (
            await client.get(f"/api/admin/tools/environments/{service_id}/builds")
        ).status_code == 404

        deleted = await client.delete(f"{_BASE}/{service_id}")
        assert deleted.status_code == 204
        assert (await client.delete(f"{_BASE}/{service_id}")).status_code == 404
        assert (await client.get(f"{_BASE}/{service_id}")).status_code == 404

    revisions_left = await db.execute(select(func.count()).select_from(ServiceRevision))
    assert revisions_left.scalar_one() == 0


@pytest.mark.asyncio
async def test_the_generic_mcp_server_routes_refuse_a_service(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = await client.post(_BASE, json={"display_name": "Svc", "runtime": "python"})
        service_id = created.json()["id"]
        route = f"/api/admin/tools/services/{service_id}"

        got = await client.get(f"{_MCP}/{service_id}")
        assert got.status_code == 200
        assert (got.json()["kind"], got.json()["base_url"]) == ("service", None)

        patch = await client.patch(f"{_MCP}/{service_id}", json={"base_url": "https://x.example"})
        assert patch.status_code == 422 and route in patch.json()["detail"]
        rename = await client.patch(f"{_MCP}/{service_id}", json={"display_name": "Renamed"})
        assert rename.status_code == 422 and route in rename.json()["detail"]
        deleted = await client.delete(f"{_MCP}/{service_id}")
        assert deleted.status_code == 409 and route in deleted.json()["detail"]
        tested = await client.post(f"{_MCP}/{service_id}/test")
        assert tested.status_code == 400 and route in tested.json()["detail"]
        refreshed = await client.post(f"{_MCP}/{service_id}/refresh")
        assert refreshed.status_code == 400 and route in refreshed.json()["detail"]

        # The manifest view works: no tools while no revision succeeded.
        manifest = await client.get(f"{_MCP}/{service_id}/manifest")
        assert manifest.status_code == 200 and manifest.json()["manifest"] == {"tools": []}
        tools = await client.get(f"{_MCP}/{service_id}/tools")
        assert tools.status_code == 200 and tools.json() == []

    server = await db.get(McpServer, uuid.UUID(service_id))
    assert server is not None and server.display_name == "Svc"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime", "field", "spec", "code"),
    [
        ("python", "pip_packages", "collhive", "pip_package_invalid"),
        ("python", "pip_packages", "CollHive==1.0", "pip_package_invalid"),
        ("node", "npm_packages", "collhive", "npm_package_invalid"),
        ("node", "npm_packages", "collhive@1.2.3", "npm_package_invalid"),
    ],
)
async def test_a_package_named_collhive_is_a_structured_422_on_create_and_patch(
    db, monkeypatch, runtime, field, spec, code
):
    """The shim is installed under `collhive` after the packages and would
    be replaced (or shadowed) by an admin's package of that name."""

    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        refused = await client.post(
            _BASE, json={"display_name": "Shadow", "runtime": runtime, field: [spec]}
        )
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert (detail["code"], detail["field"]) == (code, f"{field}[0]")
        assert "reserved" in detail["message"]
        created = await client.post(_BASE, json={"display_name": "Fine", "runtime": runtime})
        assert created.status_code == 201, created.text
        patched = await client.patch(f"{_BASE}/{created.json()['id']}", json={field: [spec]})
        assert patched.status_code == 422, patched.text
        assert patched.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_the_lease_settings_are_editable_and_refused_with_structured_codes(db, monkeypatch):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = await client.post(_BASE, json={"display_name": "Leases", "runtime": "python"})
        assert created.status_code == 201, created.text
        data = created.json()
        assert (data["idle_timeout_seconds"], data["max_lifetime_seconds"]) == (900, 7200)
        service_id = data["id"]

        patched = await client.patch(
            f"{_BASE}/{service_id}", json={"idle_timeout_seconds": 120, "max_lifetime_seconds": 600}
        )
        assert patched.status_code == 200, patched.text
        assert (patched.json()["idle_timeout_seconds"], patched.json()["max_lifetime_seconds"]) == (
            120,
            600,
        )
        got = await client.get(f"{_BASE}/{service_id}")
        assert got.json()["idle_timeout_seconds"] == 120

        for body, code, field in [
            ({"idle_timeout_seconds": 59}, "idle_timeout_out_of_range", "idle_timeout_seconds"),
            ({"max_lifetime_seconds": 86401}, "max_lifetime_out_of_range", "max_lifetime_seconds"),
            ({"idle_timeout_seconds": 601}, "idle_exceeds_lifetime", "idle_timeout_seconds"),
        ]:
            refused = await client.patch(f"{_BASE}/{service_id}", json=body)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == code
            assert refused.json()["detail"]["field"] == field
        created_bad = await client.post(
            _BASE,
            json={
                "display_name": "Bad leases",
                "runtime": "python",
                "idle_timeout_seconds": 3600,
                "max_lifetime_seconds": 300,
            },
        )
        assert created_bad.status_code == 422
        assert created_bad.json()["detail"]["code"] == "idle_exceeds_lifetime"


@pytest.mark.asyncio
async def test_threads_per_call_are_editable_and_refused_with_a_structured_code(db, monkeypatch):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = await client.post(_BASE, json={"display_name": "Plain", "runtime": "python"})
        assert created.status_code == 201, created.text
        assert created.json()["call_nproc"] == 64
        service_id = created.json()["id"]
        patched = await client.patch(f"{_BASE}/{service_id}", json={"call_nproc": 256})
        assert patched.status_code == 200, patched.text
        assert patched.json()["call_nproc"] == 256
        assert (await client.get(f"{_BASE}/{service_id}")).json()["call_nproc"] == 256
        for value in (63, 513):
            refused = await client.patch(f"{_BASE}/{service_id}", json={"call_nproc": value})
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == "call_nproc_out_of_range"
            assert refused.json()["detail"]["field"] == "call_nproc"
        browser = await client.post(
            _BASE, json={"display_name": "Browser", "runtime": "python", "call_nproc": 512}
        )
        assert browser.status_code == 201, browser.text
        assert browser.json()["call_nproc"] == 512
        bad = await client.post(
            _BASE, json={"display_name": "Bad", "runtime": "python", "call_nproc": 600}
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "call_nproc_out_of_range"


@pytest.mark.asyncio
async def test_the_live_containers_are_listed_for_admins(db, monkeypatch):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        listed = await client.get(f"{_BASE}/containers")
        assert listed.status_code == 200 and listed.json() == []
        filtered = await client.get(f"{_BASE}/containers", params={"service_id": str(uuid.uuid4())})
        assert filtered.status_code == 200 and filtered.json() == []
        assert (
            await client.get(f"{_BASE}/containers", params={"service_id": "no"})
        ).status_code == 422
