"""Definitions and a service's network access: ``network_access`` in a service
definition (absent: derived from ``network_allowlist``, so every existing definition reads the
same), the same pairing and credential guard at preview and import, the preview line, export,
and the update-from-newer-version path."""

from __future__ import annotations

import os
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
    """The writer is a fire-and-forget task on its own connection, which cannot see this
    test's uncommitted users."""
    with (
        patch("backend.services.definitions.write_admin_action"),
        patch("backend.services.tool_services.write_admin_action"),
    ):
        yield


def _web(**changes) -> dict:
    """A definition of a page-fetching service: no auth, no secret, any public website."""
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
async def test_an_absent_network_access_is_derived_from_the_allowlist(db, admin):
    async with _client(_app(admin)) as client:
        listed = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(_service_yaml())))
        assert listed.status_code == 201, listed.text
        got = (await client.get(f"{_SERVICES}/{listed.json()['server_id']}")).json()
        assert (got["network_access"], got["network_allowlist"]) == (
            "allowlist",
            ["files.example.com:445"],
        )
        closed = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(_web())),
            data={"display_name": "Closed"},
        )
        assert closed.status_code == 201, closed.text
        got = (await client.get(f"{_SERVICES}/{closed.json()['server_id']}")).json()
        assert (got["network_access"], got["network_allowlist"]) == ("none", [])


@pytest.mark.asyncio
async def test_public_web_previews_and_imports(db, admin):
    document = _web(network_access="public_web")
    async with _client(_app(admin)) as client:
        shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
        assert shown.status_code == 200, shown.text
        needs = shown.json()["needs"]
        assert needs["network_access"] == "public_web" and needs["network_allowlist"] == []
        imported = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(document)))
        assert imported.status_code == 201, imported.text
        got = (await client.get(f"{_SERVICES}/{imported.json()['server_id']}")).json()
    assert (got["network_access"], got["network_allowlist"], got["auth_type"]) == (
        "public_web",
        [],
        None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "code", "field"),
    [
        (
            {"network_access": "public_web", "network_allowlist": ["example.com"]},
            "allowlist_with_public_web",
            "network_allowlist",
        ),
        (
            {"network_access": "none", "network_allowlist": ["example.com"]},
            "allowlist_with_network_none",
            "network_allowlist",
        ),
        ({"network_access": "allowlist"}, "allowlist_required", "network_allowlist"),
        (
            {"network_access": "public_web", "auth_type": "static_api_key"},
            "public_web_with_credential",
            "network_access",
        ),
        (
            {"network_access": "public_web", "secrets": ["API_TOKEN"]},
            "public_web_with_credential",
            "network_access",
        ),
        ({"network_access": "everywhere"}, "definition_invalid", "network_access"),
    ],
)
async def test_the_pairing_and_the_guard_refuse_at_preview_and_import_alike(
    db, admin, changes, code, field
):
    zipped = _service_zip(_web(**changes))
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{route}", files=_upload(zipped))
            assert refused.status_code == 422, (route, refused.text)
            detail = refused.json()["detail"]
            assert (detail["code"], detail["field"]) == (code, field), route


@pytest.mark.asyncio
async def test_export_writes_the_field_only_when_it_is_not_derived_and_round_trips(db, admin):
    async with _client(_app(admin)) as client:
        for access, extra in (
            ("public_web", {}),
            ("none", {}),
            ("allowlist", {"network_allowlist": ["a.example.com"]}),
        ):
            imported = await client.post(
                f"{_DEFS}/import",
                files=_upload(_service_zip(_web(network_access=access, **extra))),
                data={"display_name": f"Pages {access}"},
            )
            assert imported.status_code == 201, imported.text
            sid = imported.json()["server_id"]
            exported = await client.get(f"{_SERVICES}/{sid}/export")
            document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
            # Written only when the allowlist does not already say it, so a none or allowlist
            # export still imports into a CollHive that predates the field.
            if access == "public_web":
                assert document["network_access"] == "public_web"
            else:
                assert "network_access" not in document
            again = await client.post(
                f"{_DEFS}/import",
                files=_upload(exported.content),
                data={"display_name": f"Pages {access} copy"},
            )
            assert again.status_code == 201, again.text
            copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
            assert copy["network_access"] == access


def test_the_published_schema_names_the_field():
    import json
    from pathlib import Path

    schema = json.loads(Path("backend/definitions/definition.v1.json").read_text())
    service = schema["$defs"]["ServiceDefinition"]["properties"]
    assert service["network_access"]["anyOf"][0]["enum"] == ["none", "allowlist", "public_web"]
