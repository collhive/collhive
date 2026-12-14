"""A stdio MCP service as a definition over REST: preview shows the
package the launch spec installs, import creates the disabled unpublished service with the
canonical spec, export writes ``launch.yaml`` and re-imports cleanly, an invalid spec is
refused with the spec's own code, and the catalogue lists and uses it unchanged."""

from __future__ import annotations

import io
import os
import zipfile
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.main import create_app
from backend.tests.fixtures.definitions import (
    STDIO_FIXTURES,
    fixture_files,
    fixture_zip,
    zip_files,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_DEFS = "/api/admin/tools/definitions"
_SERVICES = "/api/admin/tools/services"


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
        patch("backend.services.definitions.write_admin_action"),
        patch("backend.services.tool_services.write_admin_action"),
    ):
        yield


def _client(user) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _upload(data: bytes) -> dict:
    return {"file": ("definition.zip", data, "application/zip")}


def _unzip(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {n: archive.read(n) for n in archive.namelist()}


@pytest.mark.asyncio
async def test_preview_import_and_export_round_trip(db):
    admin = await make_user(db, is_admin=True)
    (name,) = STDIO_FIXTURES
    data = fixture_zip(name)
    async with _client(admin) as client:
        preview = await client.post(f"{_DEFS}/preview", files=_upload(data))
        assert preview.status_code == 200, preview.text
        shown = preview.json()
        assert shown["entry"] == "launch.yaml" and shown["compatible"] is True
        assert shown["source"] == fixture_files(name)["launch.yaml"].decode()
        assert shown["needs"]["pip_packages"] == ["mcp-server-time==2026.10.28"]
        assert shown["needs"]["npm_packages"] == [] and shown["needs"]["tools_read_from_code"]

        imported = await client.post(f"{_DEFS}/import", files=_upload(data))
        assert imported.status_code == 201, imported.text
        server_id = imported.json()["server_id"]
        got = (await client.get(f"{_SERVICES}/{server_id}")).json()
        assert got["runtime"] == "stdio_mcp" and got["enabled"] is False
        assert got["published_revision"] is None
        assert got["pip_packages"] == ["mcp-server-time==2026.10.28"]
        assert got["imported_from"]["definition_id"] == "mcp-time"

        exported = await client.get(f"{_SERVICES}/{server_id}/export")
        assert exported.status_code == 200, exported.text
        files = _unzip(exported.content)
        assert set(files) == {"definition.yaml", "launch.yaml"}
        document = yaml.safe_load(files["definition.yaml"])
        assert document["runtime"] == "stdio_mcp" and document["entry"] == "launch.yaml"
        assert document["pip_packages"] == [] and document["npm_packages"] == []
        assert files["launch.yaml"].decode() == got["source"]

        # The export re-imports cleanly under another name.
        again = await client.post(
            f"{_DEFS}/import", files=_upload(exported.content), data={"display_name": "Time 2"}
        )
        assert again.status_code == 201, again.text
        second = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
        assert second["source"] == got["source"] and second["runtime"] == "stdio_mcp"


@pytest.mark.asyncio
async def test_an_invalid_launch_spec_is_refused_with_the_specs_own_code(db):
    admin = await make_user(db, is_admin=True)
    files = fixture_files(STDIO_FIXTURES[0])
    bad = zip_files({**files, "launch.yaml": 'package: "mcp-server-time"\ncommand: ["x"]\n'})
    async with _client(admin) as client:
        for path in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{path}", files=_upload(bad))
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["code"] == "launch_package_not_pinned"
            assert refused.json()["detail"]["field"] == "entry.package"


@pytest.mark.asyncio
async def test_an_export_of_a_stdio_service_made_by_hand_carries_its_secret_names(db):
    admin = await make_user(db, is_admin=True)
    source = (
        'package: "@scope/thing@1.0.0"\ncommand: ["thing"]\nenv: {KEY: "{{ secrets.THING_KEY }}"}\n'
    )
    async with _client(admin) as client:
        created = await client.post(
            _SERVICES, json={"display_name": "Thing", "runtime": "stdio_mcp", "source": source}
        )
        assert created.status_code == 201, created.text
        exported = await client.get(f"{_SERVICES}/{created.json()['id']}/export")
    files = _unzip(exported.content)
    assert yaml.safe_load(files["definition.yaml"])["secrets"] == ["THING_KEY"]
