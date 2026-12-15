"""A service's persistent data folder over the API and definitions: ``storage`` in a service
definition (absent: no folder, so every existing definition reads the same), what an import
copies onto the service, the admin's PATCH, the refusal of a size out of range, the preview, and
export writing the block only when the folder is on."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ServiceRevisionStatus,
    ServiceRuntime,
)
from backend.db.models.services import Service, ServiceRevision
from backend.services import service_revisions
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


def _document(**changes) -> dict:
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
    if "storage" in changes:
        # A data folder needs context API 2 (older CollHives then say "needs a newer CollHive").
        document["requires"] = {**document["requires"], "context_api": 2}
    return document


@pytest.mark.asyncio
async def test_an_absent_block_is_no_folder_and_a_stated_one_is_imported_and_previewed(db, admin):
    async with _client(_app(admin)) as client:
        plain = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(_document())))
        assert plain.status_code == 201, plain.text
        got = (await client.get(f"{_SERVICES}/{plain.json()['server_id']}")).json()
        assert (got["storage_enabled"], got["storage_size_mb"]) == (False, 512)

        document = _document(storage={"enabled": True, "size_mb": 128})
        shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
        assert shown.status_code == 200, shown.text
        assert shown.json()["needs"]["storage_enabled"] is True
        assert shown.json()["needs"]["storage_size_mb"] == 128
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(document)),
            data={"display_name": "Notes"},
        )
        assert imported.status_code == 201, imported.text
        got = (await client.get(f"{_SERVICES}/{imported.json()['server_id']}")).json()
    assert (got["storage_enabled"], got["storage_size_mb"]) == (True, 128)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [15, 10241])
async def test_a_size_out_of_range_is_refused_at_preview_and_import(db, admin, value):
    zipped = _service_zip(_document(storage={"enabled": True, "size_mb": value}))
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{route}", files=_upload(zipped))
            assert refused.status_code == 422, (route, refused.text)


@pytest.mark.asyncio
async def test_export_writes_the_block_only_when_the_folder_is_on_and_round_trips(db, admin):
    async with _client(_app(admin)) as client:
        for enabled in (False, True):
            imported = await client.post(
                f"{_DEFS}/import",
                files=_upload(_service_zip(_document(storage={"enabled": enabled, "size_mb": 64}))),
                data={"display_name": f"Notes {enabled}"},
            )
            assert imported.status_code == 201, imported.text
            exported = await client.get(f"{_SERVICES}/{imported.json()['server_id']}/export")
            document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
            # Omitted while off, so an export still imports into a CollHive that predates it;
            # a data folder needs context API 2, a plain service stays readable by 1.
            assert document["requires"]["context_api"] == (2 if enabled else 1)
            if enabled:
                assert document["storage"] == {"enabled": True, "size_mb": 64}
            else:
                assert "storage" not in document
            again = await client.post(
                f"{_DEFS}/import",
                files=_upload(exported.content),
                data={"display_name": f"Notes {enabled} copy"},
            )
            assert again.status_code == 201, again.text
            copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
            assert copy["storage_enabled"] is enabled
            if enabled:
                assert copy["storage_size_mb"] == 64


@pytest.mark.asyncio
async def test_the_admin_turns_the_folder_on_and_off_and_resizes_it(db, admin):
    async with _client(_app(admin)) as client:
        created = await client.post(
            f"{_SERVICES}", json={"display_name": "Plain", "runtime": "python"}
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert (body["storage_enabled"], body["storage_size_mb"]) == (False, 512)
        url = f"{_SERVICES}/{body['id']}"
        on = await client.patch(url, json={"storage_enabled": True, "storage_size_mb": 2048})
        assert on.status_code == 200, on.text
        assert (on.json()["storage_enabled"], on.json()["storage_size_mb"]) == (True, 2048)
        resized = await client.patch(url, json={"storage_size_mb": 64})
        assert (resized.json()["storage_enabled"], resized.json()["storage_size_mb"]) == (True, 64)
        off = await client.patch(url, json={"storage_enabled": False})
        assert off.json()["storage_enabled"] is False and off.json()["storage_size_mb"] == 64
        assert (await client.get(url)).json()["storage_enabled"] is False
        for value in (15, 10241):
            refused = await client.patch(url, json={"storage_size_mb": value})
            assert refused.status_code == 422, refused.text
            detail = refused.json()["detail"]
            assert (detail["code"], detail["field"]) == (
                "storage_size_out_of_range",
                "storage_size_mb",
            )
        bad = await client.post(
            _SERVICES, json={"display_name": "Bad", "runtime": "python", "storage_size_mb": 5}
        )
        assert bad.status_code == 422
        direct = await client.post(
            _SERVICES,
            json={
                "display_name": "Direct",
                "runtime": "python",
                "storage_enabled": True,
                "storage_size_mb": 256,
            },
        )
        assert direct.status_code == 201, direct.text
        assert (direct.json()["storage_enabled"], direct.json()["storage_size_mb"]) == (True, 256)


def test_the_published_schema_names_the_block():
    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    block = schema["$defs"]["ServiceStorageDefinition"]
    assert block["properties"]["size_mb"]["minimum"] == 16
    assert block["properties"]["size_mb"]["maximum"] == 10240
    assert block["properties"]["size_mb"]["default"] == 512
    assert "storage" in schema["$defs"]["ServiceDefinition"]["properties"]
    # Additive: nothing became required, and the workspace definition does not have it.
    assert "storage" not in schema["$defs"]["ServiceDefinition"].get("required", [])
    assert "storage" not in schema["$defs"]["WorkspaceDefinition"]["properties"]


@pytest.mark.asyncio
async def test_export_declares_context_api_2_for_a_forget_hook_even_with_the_folder_off(db, admin):
    async with _client(_app(admin)) as client:
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(_document())),
            data={"display_name": "Hooked"},
        )
        assert imported.status_code == 201, imported.text
        service_id = imported.json()["server_id"]
        service = await db.get(Service, uuid.UUID(service_id))
        assert service is not None and service.storage_enabled is False
        revision = ServiceRevision(
            service_id=service.id,
            source=service.source,
            source_hash="a" * 64,
            image_hash="b" * 64,
            runtime=service.runtime,
            status=ServiceRevisionStatus.SUCCEEDED,
            hooks=["forget_user"],
            finished_at=datetime.now(UTC),
            published_at=datetime.now(UTC),
        )
        db.add(revision)
        await db.flush()
        service.published_revision_id = revision.id
        service.published_at = datetime.now(UTC)
        await db.flush()
        exported = await client.get(f"{_SERVICES}/{service_id}/export")
        document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
        assert "storage" not in document
        assert document["requires"]["context_api"] == 2


async def _draft_export_document(client, db, name, *, source=None, hooks=None):
    imported = await client.post(
        f"{_DEFS}/import",
        files=_upload(_service_zip(_document())),
        data={"display_name": name},
    )
    assert imported.status_code == 201, imported.text
    service_id = imported.json()["server_id"]
    service = await db.get(Service, uuid.UUID(service_id))
    assert service is not None and service.storage_enabled is False
    assert service.published_revision_id is None
    if source is not None:
        service.source = source
    if hooks is not None:
        db.add(
            ServiceRevision(
                service_id=service.id,
                source=service.source,
                source_hash=service_revisions.source_hash(service.source),
                image_hash="d" * 64,
                runtime=service.runtime,
                status=ServiceRevisionStatus.SUCCEEDED,
                hooks=hooks,
                finished_at=datetime.now(UTC),
            )
        )
    await db.flush()
    exported = await client.get(f"{_SERVICES}/{service_id}/export")
    assert exported.status_code == 200, exported.text
    return yaml.safe_load(_unzip(exported.content)["definition.yaml"])


@pytest.mark.asyncio
async def test_export_of_an_unpublished_draft_takes_hooks_from_its_matching_build(db, admin):
    async with _client(_app(admin)) as client:
        document = await _draft_export_document(client, db, "Built", hooks=["forget_user"])
    assert "storage" not in document
    assert document["requires"]["context_api"] == 2


@pytest.mark.asyncio
async def test_export_of_an_unbuilt_draft_scans_its_source_for_the_hook(db, admin):
    source = (
        "from collhive import forget_user\n\n@forget_user\n"
        "def forget(context, user_id):\n    pass\n"
    )
    async with _client(_app(admin)) as client:
        document = await _draft_export_document(client, db, "Unbuilt", source=source)
    assert document["requires"]["context_api"] == 2


@pytest.mark.asyncio
async def test_export_of_a_plain_unpublished_draft_stays_context_api_1(db, admin):
    async with _client(_app(admin)) as client:
        document = await _draft_export_document(client, db, "Plain", source="print('hi')\n")
    assert document["requires"]["context_api"] == 1


@pytest.mark.asyncio
async def test_export_of_a_never_built_stdio_draft_is_not_scanned_for_hooks(db, admin):
    async with _client(_app(admin)) as client:
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(_document())),
            data={"display_name": "Stdio"},
        )
        assert imported.status_code == 201, imported.text
        service_id = imported.json()["server_id"]
        service = await db.get(Service, uuid.UUID(service_id))
        assert service is not None
        service.runtime = ServiceRuntime.STDIO_MCP
        service.source = "command: [server, --on, forget_user]\n"
        await db.flush()
        exported = await client.get(f"{_SERVICES}/{service_id}/export")
        assert exported.status_code == 200, exported.text
        document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
    assert document["requires"]["context_api"] == 1
