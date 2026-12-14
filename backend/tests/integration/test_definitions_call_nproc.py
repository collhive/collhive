"""Definitions and a service's threads per call: ``call_nproc`` in a service
definition (absent: 64, so every existing definition reads the same), the range refused at
preview and import, the preview, and export writing the field only when it is not 64."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_definitions_api import (
    _DEFS,
    _SERVICES,
    _app,
    _client,
    _service_yaml,
    _service_zip,
    _unzip,
    _upload,
)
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
async def admin(db):
    return await make_user(db, is_admin=True)


@pytest.fixture(autouse=True)
def _no_audit_writer():
    with (
        patch("backend.services.definitions.write_admin_action"),
        patch("backend.services.tool_services.write_admin_action"),
    ):
        yield


def _browser(**changes) -> dict:
    document = _service_yaml(
        pip_packages=[],
        npm_packages=[],
        network_allowlist=[],
        auth_type="none",
        credential_scope="per_user",
        credential_scheme="bearer",
    )
    document.pop("secrets", None)
    document.update(changes)
    return document


@pytest.mark.asyncio
async def test_an_absent_value_is_64_and_a_stated_one_is_imported_and_previewed(db, admin):
    async with _client(_app(admin)) as client:
        plain = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(_browser())))
        assert plain.status_code == 201, plain.text
        assert (await client.get(f"{_SERVICES}/{plain.json()['server_id']}")).json()[
            "call_nproc"
        ] == 64
        document = _browser(call_nproc=256)
        shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
        assert shown.status_code == 200, shown.text
        assert shown.json()["needs"]["call_nproc"] == 256
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(document)),
            data={"display_name": "Browser"},
        )
        assert imported.status_code == 201, imported.text
        got = (await client.get(f"{_SERVICES}/{imported.json()['server_id']}")).json()
    assert got["call_nproc"] == 256


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [63, 513])
async def test_a_value_out_of_range_is_refused_at_preview_and_import(db, admin, value):
    zipped = _service_zip(_browser(call_nproc=value))
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{route}", files=_upload(zipped))
            assert refused.status_code == 422, (route, refused.text)
            detail = refused.json()["detail"]
            assert (detail["code"], detail["field"]) == ("call_nproc_out_of_range", "call_nproc")


@pytest.mark.asyncio
async def test_export_writes_the_field_only_when_it_is_not_64_and_round_trips(db, admin):
    async with _client(_app(admin)) as client:
        for value in (64, 256):
            imported = await client.post(
                f"{_DEFS}/import",
                files=_upload(_service_zip(_browser(call_nproc=value))),
                data={"display_name": f"Pages {value}"},
            )
            assert imported.status_code == 201, imported.text
            exported = await client.get(f"{_SERVICES}/{imported.json()['server_id']}/export")
            document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
            # Omitted at 64, so an export still imports into a CollHive that predates the field.
            if value == 64:
                assert "call_nproc" not in document
            else:
                assert document["call_nproc"] == 256
            again = await client.post(
                f"{_DEFS}/import",
                files=_upload(exported.content),
                data={"display_name": f"Pages {value} copy"},
            )
            assert again.status_code == 201, again.text
            copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
            assert copy["call_nproc"] == value


def test_the_published_schema_names_the_field():
    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    field = schema["$defs"]["ServiceDefinition"]["properties"]["call_nproc"]
    assert field["default"] is None and "64" in field["description"]
