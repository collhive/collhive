"""A service's daemons over the API and definitions: ``daemons`` in a service definition (absent:
none), what an import stores and the preview shows, the context API a definition needs, the
export rule (3 with daemons, 2 with storage only, 1 otherwise) and the container's config hash and
runner request read back from the stored service."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.services import Service
from backend.schemas.service_daemons import ServiceDaemonDefinition
from backend.services import service_containers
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

DAEMON = {
    "name": "searxng",
    "command": ["/usr/local/searxng/run.sh"],
    "ready": {"port": 8888, "timeout_seconds": 30},
    "env": {"SEARXNG_SETTINGS_PATH": "/etc/searxng/settings.yml"},
}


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


def _document(context_api: int | None = None, **changes) -> dict:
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
    if context_api is None:
        context_api = 3 if "daemons" in changes else 2 if "storage" in changes else 1
    document["requires"] = {**document["requires"], "context_api": context_api}
    return document


async def _stored(db, server_id: str) -> Service:
    return await db.get(Service, uuid.UUID(server_id))


@pytest.mark.asyncio
async def test_an_absent_key_is_no_daemons_and_a_stated_list_is_stored_previewed_and_hashed(
    db, admin
):
    async with _client(_app(admin)) as client:
        plain = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(_document())))
        assert plain.status_code == 201, plain.text
        got = (await client.get(f"{_SERVICES}/{plain.json()['server_id']}")).json()
        assert got["daemons"] is None
        plain_service = await _stored(db, plain.json()["server_id"])
        assert plain_service.daemons is None

        document = _document(daemons=[DAEMON])
        shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
        assert shown.status_code == 200, shown.text
        assert shown.json()["needs"]["daemons"] == ["searxng"]
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(document)),
            data={"display_name": "Search"},
        )
        assert imported.status_code == 201, imported.text
        server_id = imported.json()["server_id"]
        got = (await client.get(f"{_SERVICES}/{server_id}")).json()
    assert got["daemons"][0]["name"] == "searxng"
    assert got["daemons"][0]["ready"] == {"port": 8888, "command": None, "timeout_seconds": 30}
    service = await _stored(db, server_id)
    # Stored as the model's JSON, nulls left out.
    assert service.daemons == [
        {
            "name": "searxng",
            "command": ["/usr/local/searxng/run.sh"],
            "ready": {"port": 8888, "timeout_seconds": 30},
            "restart": "on_failure",
            "memory_mib": 256,
            "max_processes": 64,
            "env": {"SEARXNG_SETTINGS_PATH": "/etc/searxng/settings.yml"},
        }
    ]
    # What the container's hash and the runner request are made of.
    with_daemons = tuple(ServiceDaemonDefinition.model_validate(d) for d in service.daemons)
    without = service_containers.config_hash([], 2, 900, 7200)
    changed = service_containers.config_hash(
        [],
        2,
        900,
        7200,
        daemons=[d.model_dump(mode="json", exclude_none=True) for d in with_daemons],
    )
    assert changed != without
    assert service_containers.service_daemons(with_daemons)[0].ready.port == 8888


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "daemons",
    [
        [],
        [{"name": "A", "command": ["x"]}],
        [{"name": "a", "command": ["x"]}, {"name": "a", "command": ["y"]}],
        [{"name": f"d{i}", "command": ["x"]} for i in range(5)],
        [{"name": "a", "command": ["x"], "ready": {}}],
    ],
)
async def test_invalid_daemons_are_refused_at_preview_and_import(db, admin, daemons):
    zipped = _service_zip(_document(daemons=daemons))
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{route}", files=_upload(zipped))
            assert refused.status_code == 422, (route, refused.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [1, 2])
async def test_daemons_with_an_older_context_api_are_refused(db, admin, declared):
    zipped = _service_zip(_document(context_api=declared, daemons=[DAEMON]))
    async with _client(_app(admin)) as client:
        refused = await client.post(f"{_DEFS}/import", files=_upload(zipped))
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["field"] == "requires.context_api"


@pytest.mark.asyncio
async def test_export_declares_3_with_daemons_2_with_storage_only_and_1_otherwise(db, admin):
    cases = {
        "daemons": ({"daemons": [DAEMON]}, 3),
        "both": ({"daemons": [DAEMON], "storage": {"enabled": True, "size_mb": 64}}, 3),
        "storage": ({"storage": {"enabled": True, "size_mb": 64}}, 2),
        "plain": ({}, 1),
    }
    async with _client(_app(admin)) as client:
        for label, (changes, expected) in cases.items():
            imported = await client.post(
                f"{_DEFS}/import",
                files=_upload(_service_zip(_document(context_api=3, **changes))),
                data={"display_name": f"Svc {label}"},
            )
            assert imported.status_code == 201, imported.text
            exported = await client.get(f"{_SERVICES}/{imported.json()['server_id']}/export")
            document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
            assert document["requires"]["context_api"] == expected, label
            if "daemons" in changes:
                assert document["daemons"][0]["name"] == "searxng"
            else:
                assert "daemons" not in document
            again = await client.post(
                f"{_DEFS}/import",
                files=_upload(exported.content),
                data={"display_name": f"Svc {label} copy"},
            )
            assert again.status_code == 201, again.text
            copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
            assert (copy["daemons"] or [{}])[0].get("name") == (
                "searxng" if "daemons" in changes else None
            )


@pytest.mark.asyncio
async def test_the_admin_patch_sets_and_removes_daemons(db, admin):
    async with _client(_app(admin)) as client:
        created = await client.post(_SERVICES, json={"display_name": "P", "runtime": "python"})
        assert created.status_code == 201, created.text
        url = f"{_SERVICES}/{created.json()['id']}"
        on = await client.patch(url, json={"daemons": [{"name": "a", "command": ["run"]}]})
        assert on.status_code == 200, on.text
        assert on.json()["daemons"][0]["name"] == "a"
        # Unrelated patches and an unset field leave them; an explicit null removes them.
        other = await client.patch(url, json={"call_timeout_seconds": 90})
        assert other.json()["daemons"][0]["name"] == "a"
        off = await client.patch(url, json={"daemons": None})
        assert off.status_code == 200, off.text
        assert off.json()["daemons"] is None
        assert (await _stored(db, created.json()["id"])).daemons is None
        bad = await client.patch(url, json={"daemons": []})
        assert bad.status_code == 422


def test_the_published_schema_names_the_block():
    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    daemon = schema["$defs"]["ServiceDaemonDefinition"]
    assert daemon["additionalProperties"] is False
    assert set(daemon["properties"]) == {
        "name",
        "command",
        "ready",
        "restart",
        "memory_mib",
        "max_processes",
        "env",
    }
    service = schema["$defs"]["ServiceDefinition"]["properties"]["daemons"]
    assert "daemons" not in schema["$defs"]["ServiceDefinition"].get("required", [])
    assert any(branch.get("maxItems") == 4 for branch in service["anyOf"])
