"""Settings in a definition file: the version gates (workspace schema 7, service context API 8),
the preview's needs, an import that stores the declaration, an export that carries it at the
lowest version that fits and holds no value or secret, and a workspace without settings that
exports as it always did."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.services import definition_settings as settings_svc
from backend.tests.fixtures.definitions import WORKSPACE_FIXTURES, fixture_files, zip_files
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_definitions_api import _app, _client, _unzip, _upload
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEFS = "/api/admin/tools/definitions"
ENVS = "/api/admin/tools/environments"
SECRET_VALUE = "exported-secret-value-5521"

SETTINGS_YAML = """
settings:
  - {name: RETRIES, label: Retries, type: integer, default: 3, min: 1, max: 10}
  - {name: REGION, label: Region, type: text, default: "", required: true}
  - {name: API_KEY, label: API key, type: secret, required: true}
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


@pytest.fixture(autouse=True)
def _no_audit_writes():
    with (
        patch("backend.services.definitions.write_admin_action"),
        patch("backend.services.definition_settings.write_admin_action"),
        patch("backend.services.environment_secrets.write_admin_action"),
        patch("backend.services.service_secrets.write_admin_action"),
        patch("backend.services.execution_environments.write_admin_action"),
    ):
        yield


@pytest_asyncio.fixture
async def admin(db):
    return await make_user(db, is_admin=True)


def workspace_zip(*, schema: int, with_settings: bool = True, exec_tool: bool = False) -> bytes:
    (name,) = WORKSPACE_FIXTURES
    text = fixture_files(name)["definition.yaml"].decode()
    text = text.replace("definition_schema: 1", f"definition_schema: {schema}")
    text = text.replace("exec_tool_enabled: true", f"exec_tool_enabled: {str(exec_tool).lower()}")
    if with_settings:
        text += SETTINGS_YAML
    return zip_files({"definition.yaml": text})


@pytest.mark.asyncio
async def test_a_workspace_with_settings_needs_schema_7(db, admin):
    async with _client(_app(admin)) as client:
        old = await client.post(f"{DEFS}/preview", files=_upload(workspace_zip(schema=6)))
        refused = await client.post(f"{DEFS}/import", files=_upload(workspace_zip(schema=6)))
    assert old.status_code == refused.status_code == 422
    assert old.json()["detail"]["field"] == "requires.definition_schema"
    assert "7" in refused.json()["detail"]["message"]


@pytest.mark.asyncio
async def test_the_preview_names_the_settings_and_which_need_setup(db, admin):
    async with _client(_app(admin)) as client:
        preview = await client.post(f"{DEFS}/preview", files=_upload(workspace_zip(schema=7)))
    assert preview.status_code == 200, preview.text
    assert preview.json()["needs"]["settings"] == [
        {"name": "RETRIES", "label": "Retries", "type": "integer", "required": False},
        {"name": "REGION", "label": "Region", "type": "text", "required": True},
        {"name": "API_KEY", "label": "API key", "type": "secret", "required": True},
    ]


@pytest.mark.asyncio
async def test_an_import_stores_the_declaration_and_an_export_carries_it_without_values(db, admin):
    async with _client(_app(admin)) as client:
        imported = await client.post(
            f"{DEFS}/import", files=_upload(workspace_zip(schema=7)), data={"display_name": "W"}
        )
        assert imported.status_code == 201, imported.text
        server_id = imported.json()["server_id"]
        got = (await client.get(f"{ENVS}/{server_id}")).json()
        assert [s["name"] for s in got["settings"]] == ["RETRIES", "REGION", "API_KEY"]
        assert got["needs_setup"] is True
        # Values and a secret an admin set are never in the export.
        actor = make_actor(admin)
        from backend.schemas.definition_settings import SettingsPatch

        await settings_svc.update_settings(
            actor, server_id_of(server_id), SettingsPatch(values={"REGION": "private-eu"})
        )
        await settings_svc.set_secret(
            actor, server_id_of(server_id), "API_KEY", SECRET_VALUE, kind="environment"
        )
        exported = await client.get(f"{ENVS}/{server_id}/export")
        assert exported.status_code == 200
    document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
    assert document["requires"]["definition_schema"] == 7
    assert [s["name"] for s in document["settings"]] == ["RETRIES", "REGION", "API_KEY"]
    assert "private-eu" not in exported.text and SECRET_VALUE not in exported.text
    assert all("value" not in s for s in document["settings"])


@pytest.mark.asyncio
async def test_a_workspace_without_settings_exports_at_the_lowest_version_that_fits(db, admin):
    async with _client(_app(admin)) as client:
        imported = await client.post(
            f"{DEFS}/import",
            files=_upload(workspace_zip(schema=1, with_settings=False, exec_tool=True)),
            data={"display_name": "Plain"},
        )
        assert imported.status_code == 201, imported.text
        exported = await client.get(f"{ENVS}/{imported.json()['server_id']}/export")
    document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
    assert document["requires"]["definition_schema"] == 1
    assert "settings" not in document


def server_id_of(value: str):
    import uuid

    return uuid.UUID(value)
