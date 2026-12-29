"""Daemons of a workspace: the admin API (create, edit, the structured 422 against the sandbox's
own memory and processes, also when its size changes), the image hash and the build each change
queues (the daemons frozen on it), the audit row, and the definitions import, export and update
round trip. The database and the validators are real."""

from __future__ import annotations

import io
import os
import uuid
import zipfile
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.services import ServiceRevision
from backend.main import create_app
from backend.tests.fixtures.definitions import fixture_files, zip_files
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_ENVS = "/api/admin/tools/environments"
_SERVICES = "/api/admin/tools/services"
_DEFS = "/api/admin/tools/definitions"
_SCRIPT = "#!/bin/sh\necho hi\n"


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
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def payloads(self, action_type: AdminActionType) -> list[dict]:
        return [c["confirmed_payload"] for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.execution_environments.write_admin_action", recorder),
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.definitions.write_admin_action", recorder),
    ):
        yield recorder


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


@pytest_asyncio.fixture
async def admin(db):
    return await make_user(db, is_admin=True)


async def _environment(client, name="Scripts") -> str:
    created = await client.post(
        _ENVS,
        json={
            "display_name": name,
            "tools": [{"name": "go", "argv_template": ["/opt/collhive/definition/run.sh"]}],
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _service(client, name="Helpers svc", runtime="python") -> str:
    source = "from collhive import tool\n" if runtime == "python" else "export const a = 1\n"
    created = await client.post(
        _SERVICES, json={"display_name": name, "runtime": runtime, "source": source}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _latest_revision(db, service_id: str) -> ServiceRevision:
    rows = (
        (
            await db.execute(
                select(ServiceRevision)
                .where(ServiceRevision.service_id == uuid.UUID(service_id))
                .order_by(ServiceRevision.number.desc())
            )
        )
        .scalars()
        .all()
    )
    return rows[0]


def _put(content="x", executable=False, rename_to=None) -> dict:
    return {"content": content, "executable": executable, "rename_to": rename_to}


async def _add(client, collection: str, path: str, content="x", executable=False):
    """Create the file at *path* (POST on the collection): the only way to add one."""
    return await client.post(
        f"{collection}/helper-files",
        json={"path": path, "content": content, "executable": executable},
    )


BROWSER = {
    "name": "browser",
    "command": ["chromium", "--headless"],
    "ready": {"port": 9222},
    "memory_mib": 512,
    "max_processes": 100,
}
SIDECAR = {"name": "sidecar", "command": ["sleep", "infinity"], "restart": "never"}


async def _with_daemons(client, daemons, name="Daemons", **extra):
    created = await client.post(
        _ENVS,
        json={
            "display_name": name,
            "tools": [{"name": "go", "argv_template": ["echo", "hi"]}],
            "daemons": daemons,
            **extra,
        },
    )
    return created


async def _builds(db, env: str) -> list[EnvironmentBuild]:
    return list(
        (
            await db.execute(
                select(EnvironmentBuild)
                .where(EnvironmentBuild.environment_id == uuid.UUID(env))
                .order_by(EnvironmentBuild.created_at)
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_a_workspace_stores_its_daemons_and_the_build_freezes_them(db, admin, audit):
    async with _client(_app(admin)) as client:
        created = await _with_daemons(client, [BROWSER, SIDECAR])
        assert created.status_code == 201, created.text
        env = created.json()
        assert [d["name"] for d in env["daemons"]] == ["browser", "sidecar"]
        assert env["daemons"][0]["memory_mib"] == 512
        assert env["daemons"][1]["restart"] == "never"
        # The same image hash as a workspace with none differs: a session starts the daemons of
        # the image it starts on.
        plain = await client.post(
            _ENVS,
            json={
                "display_name": "Plain",
                "tools": [{"name": "go", "argv_template": ["echo", "hi"]}],
            },
        )
        assert plain.json()["daemons"] == []
        assert plain.json()["image_hash"] != env["image_hash"]
        [build] = await _builds(db, env["id"])
        assert [d["name"] for d in build.daemons] == ["browser", "sidecar"]
        assert build.image_hash == env["image_hash"]
        (created_audit,) = audit.payloads(AdminActionType.EXECUTION_ENVIRONMENT_CREATED)[:1]
        assert created_audit["daemons"][0]["name"] == "browser"


@pytest.mark.asyncio
async def test_an_edit_of_the_daemons_is_a_new_image_and_clearing_them_is_the_old_one(db, admin):
    async with _client(_app(admin)) as client:
        env = (await _with_daemons(client, [BROWSER])).json()
        before = env["image_hash"]
        patched = await client.patch(
            f"{_ENVS}/{env['id']}", json={"daemons": [{**BROWSER, "memory_mib": 600}]}
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["image_hash"] != before
        assert patched.json()["daemons"][0]["memory_mib"] == 600
        # Not sending them leaves them.
        other = await client.patch(f"{_ENVS}/{env['id']}", json={"max_instances": 3})
        assert other.json()["daemons"][0]["memory_mib"] == 600
        cleared = await client.patch(f"{_ENVS}/{env['id']}", json={"daemons": []})
        assert cleared.json()["daemons"] == []
        # A workspace with none hashes exactly as it did before daemons existed.
        plain = (await _with_daemons(client, [], name="Plain")).json()
        assert cleared.json()["image_hash"] == plain["image_hash"]
        builds = await _builds(db, env["id"])
        assert len(builds) == 3
        assert [bool(b.daemons) for b in builds] == [True, True, False]


@pytest.mark.asyncio
async def test_daemons_that_leave_too_little_memory_are_refused_naming_the_field(db, admin):
    async with _client(_app(admin)) as client:
        too_big = [
            {**BROWSER, "name": f"d{i}", "memory_mib": 600, "max_processes": 20} for i in range(4)
        ]
        refused = await _with_daemons(client, too_big)
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["field"] == "daemons.memory_mib"
        assert "2400" in detail["message"] and "256" in detail["message"]
        assert (await client.get(_ENVS)).json() == []


@pytest.mark.asyncio
async def test_daemons_that_leave_too_few_processes_are_refused(db, admin):
    async with _client(_app(admin)) as client:
        many = [{**SIDECAR, "name": f"d{i}", "max_processes": 64} for i in range(4)]
        refused = await _with_daemons(client, many)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["field"] == "daemons.max_processes"


@pytest.mark.asyncio
async def test_a_size_change_rechecks_the_daemons(db, admin):
    async with _client(_app(admin)) as client:
        env = (
            await _with_daemons(client, [{**BROWSER, "memory_mib": 1100}], memory_mib=2048)
        ).json()
        ok = await client.patch(f"{_ENVS}/{env['id']}", json={"memory_mib": 1400, "work_mib": 256})
        assert ok.status_code == 200, ok.text
        refused = await client.patch(f"{_ENVS}/{env['id']}", json={"memory_mib": 1300})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["field"] == "daemons.memory_mib"
        assert (await client.get(f"{_ENVS}/{env['id']}")).json()["memory_mib"] == 1400
        # Raising the daemons past what the size leaves is refused the same way.
        more = await client.patch(
            f"{_ENVS}/{env['id']}", json={"daemons": [{**BROWSER, "memory_mib": 1200}]}
        )
        assert more.status_code == 422 and more.json()["detail"]["field"] == "daemons.memory_mib"


@pytest.mark.asyncio
async def test_a_daemon_name_must_be_unique_and_a_fifth_is_refused(db, admin):
    async with _client(_app(admin)) as client:
        twice = await _with_daemons(client, [SIDECAR, SIDECAR])
        assert twice.status_code == 422
        five = await _with_daemons(client, [{**SIDECAR, "name": f"d{i}"} for i in range(5)])
        assert five.status_code == 422


# --- definitions: import, export, the round trip -----


def _workspace_zip(schema=4, daemons=None) -> bytes:
    document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
    document["requires"] = {"definition_schema": schema}
    document["daemons"] = daemons if daemons is not None else [BROWSER, SIDECAR]
    return zip_files({"definition.yaml": yaml.safe_dump(document)})


def _upload(data: bytes) -> dict:
    return {"file": ("definition.zip", data, "application/zip")}


def _unzip(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {n: archive.read(n) for n in archive.namelist()}


@pytest.mark.asyncio
async def test_a_workspace_with_daemons_imports_exports_schema_4_and_imports_again(db, admin):
    async with _client(_app(admin)) as client:
        preview = await client.post(f"{_DEFS}/preview", files=_upload(_workspace_zip()))
        assert preview.status_code == 200, preview.text
        assert preview.json()["compatible"] is True
        assert preview.json()["needs"]["daemons"] == ["browser", "sidecar"]
        imported = await client.post(f"{_DEFS}/import", files=_upload(_workspace_zip()))
        assert imported.status_code == 201, imported.text
        env = imported.json()["server_id"]
        record = (await client.get(f"{_ENVS}/{env}")).json()
        assert [d["name"] for d in record["daemons"]] == ["browser", "sidecar"]

        exported = await client.get(f"{_ENVS}/{env}/export")
        document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
        assert document["requires"]["definition_schema"] == 4
        assert [d["name"] for d in document["daemons"]] == ["browser", "sidecar"]
        assert document["daemons"][0]["ready"]["port"] == 9222

        again = await client.post(
            _DEFS + "/import", files=_upload(exported.content), data={"display_name": "Copy"}
        )
        assert again.status_code == 201, again.text
        second = (await client.get(f"{_ENVS}/{again.json()['server_id']}")).json()
        assert second["daemons"] == record["daemons"]
        assert second["image_hash"] == record["image_hash"]


@pytest.mark.asyncio
async def test_a_workspace_without_daemons_exports_no_daemons_key(db, admin):
    async with _client(_app(admin)) as client:
        env = (await _with_daemons(client, [], name="No daemons")).json()["id"]
        exported = await client.get(f"{_ENVS}/{env}/export")
    document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
    assert document["requires"]["definition_schema"] == 1
    assert "daemons" not in document


@pytest.mark.asyncio
async def test_import_refuses_daemons_under_schema_4_and_daemons_over_the_size(db, admin):
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            low = await client.post(f"{_DEFS}/{route}", files=_upload(_workspace_zip(schema=3)))
            assert low.status_code == 422, low.text
            assert low.json()["detail"]["field"] == "requires.definition_schema"
        document = yaml.safe_load(fixture_files("text_tools")["definition.yaml"])
        document["requires"] = {"definition_schema": 4}
        document["memory_mib"] = 1400
        document["work_mib"] = 256
        document["daemons"] = [{**BROWSER, "memory_mib": 1200}]
        big = zip_files({"definition.yaml": yaml.safe_dump(document)})
        refused = await client.post(f"{_DEFS}/import", files=_upload(big))
        assert refused.status_code == 422, refused.text
        assert "daemons" in refused.text
        assert (await client.get(_ENVS)).json() == []
