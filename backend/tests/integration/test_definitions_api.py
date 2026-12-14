"""Definitions: preview, import and export.

The ``/api/admin/tools/definitions`` and ``.../{environments,services}/{id}/export``
REST adapter over ``backend.services.definitions``, with the database, the create
services and the validators real. Every example fixture is zipped, previewed and
imported; both kinds round-trip through export; every refusal is a named code with a
path into the definition.
"""

from __future__ import annotations

import io
import os
import uuid
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFINITION_UPLOAD_MAX_BYTES, SERVICE_CONTEXT_API_VERSION
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.services import DefinitionImport
from backend.main import create_app
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import service_secrets
from backend.services import tool_services as svc
from backend.tests.fixtures.definitions import (
    SERVICE_FIXTURES,
    WORKSPACE_FIXTURES,
    fixture_files,
    fixture_zip,
    zip_files,
)
from backend.tests.fixtures.service_calls import SEARCH_TOOL, finish_revision
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_DEFS = "/api/admin/tools/definitions"
_ENVS = "/api/admin/tools/environments"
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


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def of(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(**c["confirmed_payload"], _tables=c["tables_written"])
            for c in self.calls
            if c["action_type"] == action_type
        ]


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with patch("backend.services.definitions.write_admin_action", recorder):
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


def _upload(data: bytes, name: str = "definition.zip") -> dict:
    return {"file": (name, data, "application/zip")}


async def _server_count(db) -> int:
    return (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()


def _unzip(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {n: archive.read(n) for n in archive.namelist()}


@pytest_asyncio.fixture
async def admin(db):
    return await make_user(db, is_admin=True)


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_route(db):
    user = await make_user(db)
    sid = uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        calls = [
            client.post(f"{_DEFS}/preview", files=_upload(b"x")),
            client.post(f"{_DEFS}/import", files=_upload(b"x")),
            client.get(f"{_ENVS}/{sid}/export"),
            client.get(f"{_SERVICES}/{sid}/export"),
        ]
        for call in calls:
            assert (await call).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SERVICE_FIXTURES)
async def test_a_service_fixture_is_previewed_then_imported_disabled_and_unpublished(
    db, admin, audit, name
):
    data = fixture_zip(name)
    files = fixture_files(name)
    before = await _server_count(db)
    async with _client(_app(admin)) as client:
        preview = await client.post(f"{_DEFS}/preview", files=_upload(data))
        assert preview.status_code == 200, preview.text
        shown = preview.json()
        assert await _server_count(db) == before  # a preview writes nothing
        assert shown["kind"] == "service" and shown["compatible"] is True
        assert shown["version"] == "1.0.0"
        assert shown["requires"] == {"definition_schema": 1, "context_api": 1}
        assert shown["source"] == files[shown["entry"]].decode()
        assert {f["path"] for f in shown["files"]} == set(files)
        assert shown["needs"]["tools_read_from_code"] is True
        assert shown["needs"]["network_allowlist"]
        assert shown["needs"]["auth_type"] == "static_api_key"

        imported = await client.post(f"{_DEFS}/import", files=_upload(data))
        assert imported.status_code == 201, imported.text
        server_id = imported.json()["server_id"]
        assert imported.json()["kind"] == "service"

        got = (await client.get(f"{_SERVICES}/{server_id}")).json()
    assert got["display_name"] == shown["name"]
    assert got["enabled"] is False
    assert got["published_revision"] is None and got["has_unpublished_changes"] is True
    assert got["source"] == shown["source"]
    assert got["latest_build"]["status"] == "queued"
    assert got["latest_revision"]["status"] == "queued"
    origin = got["imported_from"]
    assert origin["definition_id"] == shown["id"] and origin["definition_version"] == "1.0.0"
    assert origin["source"] is None and origin["kind"] == "service"
    assert origin["service_revision_id"] == got["latest_revision"]["id"]
    assert origin["imported_by"] == str(admin.id)
    assert {f["path"]: f["sha256"] for f in origin["files"]} == {
        f["path"]: f["sha256"] for f in shown["files"]
    }

    (event,) = audit.of(AdminActionType.DEFINITION_IMPORTED)
    assert (event.kind, event.server_id, event.definition_id) == ("service", server_id, shown["id"])
    assert event.definition_version == "1.0.0"
    assert {f["path"] for f in event.files} == set(files)
    assert shown["source"] not in str(event.__dict__)  # never the source text


@pytest.mark.asyncio
async def test_the_workspace_fixture_is_previewed_then_imported_disabled(db, admin, audit):
    (name,) = WORKSPACE_FIXTURES
    for upload in (fixture_zip(name), fixture_files(name)["definition.yaml"]):  # zip or bare yaml
        async with _client(_app(admin)) as client:
            preview = await client.post(f"{_DEFS}/preview", files=_upload(upload))
            assert preview.status_code == 200, preview.text
            shown = preview.json()
            assert shown["kind"] == "workspace" and shown["source"] is None
            assert shown["needs"]["tools"] == ["count_words", "count_matches"]
            assert shown["needs"]["pip_packages"] == ["requests>=2,<3"]
            assert shown["needs"]["tools_read_from_code"] is False
            display_name = f"Text tools {uuid.uuid4().hex[:6]}"
            imported = await client.post(
                f"{_DEFS}/import", files=_upload(upload), data={"display_name": display_name}
            )
            assert imported.status_code == 201, imported.text
            got = (await client.get(f"{_ENVS}/{imported.json()['server_id']}")).json()
        assert got["display_name"] == display_name  # the admin's name, not the definition's
        assert got["enabled"] is False
        assert got["internet_access"] is False and got["exec_tool_enabled"] is True
        assert [t["name"] for t in got["tools"]] == ["count_words", "count_matches"]
        assert got["latest_build"]["status"] == "queued"
        assert got["imported_from"]["definition_id"] == "text-tools"
        assert got["imported_from"]["service_revision_id"] is None
        assert [f["path"] for f in got["imported_from"]["files"]][0] == "definition.yaml"
    assert len(audit.of(AdminActionType.DEFINITION_IMPORTED)) == 2
    rows = (await db.execute(select(func.count()).select_from(DefinitionImport))).scalar_one()
    assert rows == 2


@pytest.mark.asyncio
async def test_a_taken_display_name_is_a_409_the_ui_can_answer_with_another_name(db, admin):
    data = fixture_zip(SERVICE_FIXTURES[0])
    async with _client(_app(admin)) as client:
        assert (await client.post(f"{_DEFS}/import", files=_upload(data))).status_code == 201
        taken = await client.post(f"{_DEFS}/import", files=_upload(data))
        assert taken.status_code == 409
        assert taken.json()["detail"]["code"] == "display_name_taken"
        # Any tool source's name counts, case-insensitively - and nothing was left half-written.
        count = await _server_count(db)
        upper = await client.post(
            f"{_DEFS}/import",
            files=_upload(data),
            data={"display_name": "WINDOWS FILE SHARES (SMB)"},
        )
        assert upper.status_code == 409 and await _server_count(db) == count
        again = await client.post(
            f"{_DEFS}/import", files=_upload(data), data={"display_name": "SMB shares, second"}
        )
        assert again.status_code == 201


def _service_yaml(**changes) -> dict:
    document = yaml.safe_load(fixture_files(SERVICE_FIXTURES[0])["definition.yaml"])
    document.update(changes)
    return document


def _service_zip(document: dict, entry: str = "service.py", code: str = "print(1)\n") -> bytes:
    return zip_files({"definition.yaml": yaml.safe_dump(document), entry: code})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "code", "field"),
    [
        ({"pip_packages": ["not a spec!!"]}, "pip_package_invalid", "pip_packages[0]"),
        (
            {"network_allowlist": ["ok.example.com", "bad host"]},
            "network_allowlist_invalid",
            "network_allowlist[1]",
        ),
        ({"call_timeout_seconds": 0}, "call_timeout_out_of_range", "call_timeout_seconds"),
        (
            {"memory_mib": 1024, "max_concurrent_calls": 9},
            "max_concurrent_calls_too_high",
            "max_concurrent_calls",
        ),
        ({"base_image": "NOT AN IMAGE"}, "base_image_invalid", "base_image"),
        ({"runtime": "node"}, "pip_packages_need_python", "pip_packages"),
        (
            {"auth_type": "static_api_key", "credential_scope": "shared"},
            "shared_credential_unsupported",
            "credential_scope",
        ),
        ({"auth_type": "oauth"}, "oauth_authorize_url_required", "oauth_authorize_url"),
        ({"kind": "widget"}, "definition_invalid", "kind"),
        ({"version": "one"}, "definition_invalid", "version"),
        ({"surprise": 1}, "unknown_field", "surprise"),
        ({"oauth_client_secret": "s3cret"}, "forbidden_field", "oauth_client_secret"),
        ({"oauth_client_id": "abc"}, "forbidden_field", "oauth_client_id"),
        ({"enabled": True}, "forbidden_field", "enabled"),
        ({"secrets": {"API_TOKEN": "hunter2"}}, "forbidden_field", "secrets"),
        (
            {"requires": {"definition_schema": 2, "context_api": 1}},
            "definition_schema_unsupported",
            "requires.definition_schema",
        ),
    ],
)
async def test_a_refused_definition_fails_the_preview_and_the_import_alike(
    db, admin, changes, code, field
):
    data = _service_zip(_service_yaml(**changes))
    count = await _server_count(db)
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            response = await client.post(f"{_DEFS}/{route}", files=_upload(data))
            assert response.status_code == 422, (route, response.text)
            detail = response.json()["detail"]
            assert (detail["code"], detail["field"]) == (code, field)
            assert "s3cret" not in response.text and "hunter2" not in response.text
    assert await _server_count(db) == count


@pytest.mark.asyncio
async def test_a_bad_workspace_tool_names_its_path(db, admin):
    document = yaml.safe_load(fixture_files(WORKSPACE_FIXTURES[0])["definition.yaml"])
    document["tools"][1]["argv_template"] = ["grep", "-e", "{nowhere}"]
    async with _client(_app(admin)) as client:
        response = await client.post(
            f"{_DEFS}/preview", files=_upload(yaml.safe_dump(document).encode())
        )
    assert response.status_code == 422
    assert response.json()["detail"]["field"].startswith("tools[1]")


@pytest.mark.asyncio
async def test_the_file_refusals(db, admin):
    bare_service = fixture_files(SERVICE_FIXTURES[0])["definition.yaml"]
    traversal = zip_files({**fixture_files(SERVICE_FIXTURES[0]), "../escape.py": b"x"})
    unknown = zip_files({**fixture_files(SERVICE_FIXTURES[0]), "extra.sh": b"x"})
    missing_entry = zip_files({"definition.yaml": bare_service})
    cases = [
        (bare_service, "entry_file_missing"),
        (missing_entry, "entry_file_missing"),
        (traversal, "zip_unsafe_path"),
        (unknown, "zip_unknown_file"),
        (b"", "file_missing"),
        (b"PK\x03\x04junk", "not_a_zip"),
        (b"just: [unclosed", "yaml_invalid"),
    ]
    async with _client(_app(admin)) as client:
        for data, code in cases:
            response = await client.post(f"{_DEFS}/preview", files=_upload(data or b""))
            assert response.status_code == 422, (code, response.text)
            assert response.json()["detail"]["code"] == code
    # The bare-yaml refusal names the file the service is missing.
    async with _client(_app(admin)) as client:
        response = await client.post(f"{_DEFS}/preview", files=_upload(bare_service))
    assert "service.py" in response.json()["detail"]["message"]


@pytest.mark.asyncio
async def test_a_newer_context_api_previews_as_incompatible_and_is_refused_on_import(db, admin):
    data = _service_zip(
        _service_yaml(
            requires={"definition_schema": 1, "context_api": SERVICE_CONTEXT_API_VERSION + 1}
        )
    )
    async with _client(_app(admin)) as client:
        preview = await client.post(f"{_DEFS}/preview", files=_upload(data))
        assert preview.status_code == 200
        assert preview.json()["compatible"] is False
        assert preview.json()["incompatible"]["code"] == "context_api_unsupported"
        imported = await client.post(f"{_DEFS}/import", files=_upload(data))
    assert imported.status_code == 422
    assert imported.json()["detail"]["code"] == "context_api_unsupported"


@pytest.mark.asyncio
async def test_an_oauth_definition_imports_without_a_client_and_without_secrets(db, admin):
    document = _service_yaml(
        auth_type="oauth",
        credential_scope="shared",
        oauth_authorize_url="https://idp.example.com/authorize",
        oauth_token_url="https://idp.example.com/token",
        oauth_scopes=["read"],
        secrets=["API_TOKEN"],
        pip_packages=[],
    )
    async with _client(_app(admin)) as client:
        imported = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(document)))
        assert imported.status_code == 201, imported.text
        got = (await client.get(f"{_SERVICES}/{imported.json()['server_id']}")).json()
    assert got["auth_type"] == "oauth"
    assert got["oauth_authorize_url"] == "https://idp.example.com/authorize"
    assert got["oauth_scopes"] == ["read"]
    assert got["oauth_client_id"] is None and got["has_oauth_client_secret"] is False
    assert got["enabled"] is False


_COMPARED = (
    "runtime", "source", "base_image", "packages", "pip_packages", "npm_packages",
    "allow_install_scripts", "network_allowlist", "call_timeout_seconds",
    "max_concurrent_calls", "memory_mib", "idle_timeout_seconds", "max_lifetime_seconds",
    "auth_type", "credential_scope", "credential_scheme", "credential_header",
    "oauth_authorize_url", "oauth_token_url", "oauth_scopes",
)  # fmt: skip


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SERVICE_FIXTURES)
async def test_a_service_round_trips_through_export_and_import(db, admin, name):
    async with _client(_app(admin)) as client:
        first = await client.post(f"{_DEFS}/import", files=_upload(fixture_zip(name)))
        first_id = first.json()["server_id"]
        original = (await client.get(f"{_SERVICES}/{first_id}")).json()

        exported = await client.get(f"{_SERVICES}/{first_id}/export")
        assert exported.status_code == 200
        assert exported.headers["content-type"] == "application/zip"
        assert "attachment" in exported.headers["content-disposition"]
        members = _unzip(exported.content)
        entry = "service.mjs" if original["runtime"] == "node" else "service.py"
        assert set(members) == {"definition.yaml", entry}
        document = yaml.safe_load(members["definition.yaml"])
        # The defaults: the id from the display name, the imported version.
        assert document["version"] == "1.0.0" and document["kind"] == "service"
        assert document["id"] == document["id"].lower() and " " not in document["id"]
        assert document["requires"] == {"definition_schema": 1, "context_api": 1}

        again = await client.post(
            f"{_DEFS}/import",
            files=_upload(exported.content),
            data={"display_name": f"{original['display_name']} (copy)"},
        )
        assert again.status_code == 201, again.text
        copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
    for key in _COMPARED:
        assert copy[key] == original[key], key
    assert copy["imported_from"]["definition_id"] == document["id"]


@pytest.mark.asyncio
async def test_a_workspace_round_trips_through_export_and_import(db, admin):
    (name,) = WORKSPACE_FIXTURES
    async with _client(_app(admin)) as client:
        first = await client.post(f"{_DEFS}/import", files=_upload(fixture_zip(name)))
        first_id = first.json()["server_id"]
        original = (await client.get(f"{_ENVS}/{first_id}")).json()
        exported = await client.get(
            f"{_ENVS}/{first_id}/export", params={"definition_id": "my-tools", "version": "2.1.0"}
        )
        assert exported.status_code == 200
        assert 'filename="my-tools-2.1.0.zip"' in exported.headers["content-disposition"]
        members = _unzip(exported.content)
        assert set(members) == {"definition.yaml"}
        document = yaml.safe_load(members["definition.yaml"])
        assert (document["id"], document["version"], document["kind"]) == (
            "my-tools",
            "2.1.0",
            "workspace",
        )
        assert "enabled" not in document and "display_name" not in document
        again = await client.post(
            f"{_DEFS}/import", files=_upload(exported.content), data={"display_name": "Copy"}
        )
        assert again.status_code == 201, again.text
        copy = (await client.get(f"{_ENVS}/{again.json()['server_id']}")).json()
    for key in (
        "base_image", "packages", "python_enabled", "node_enabled", "pip_packages",
        "npm_packages", "allow_install_scripts", "internet_access", "exec_tool_enabled",
        "idle_timeout_seconds", "max_lifetime_seconds", "max_instances", "helper_max_count",
        "helper_max_bytes",
    ):  # fmt: skip
        assert copy[key] == original[key], key
    strip = lambda tools: [{k: v for k, v in t.items() if k != "position"} for t in tools]  # noqa: E731
    assert strip(copy["tools"]) == strip(original["tools"])
    assert copy["imported_from"]["definition_version"] == "2.1.0"


@pytest.mark.asyncio
async def test_an_export_defaults_and_its_query_refusals(db, admin):
    created = await svc.create_service(
        make_actor(admin),
        ServiceCreate(display_name="Cloud Files — v2!", runtime="python", source="print('d')\n"),
    )
    async with _client(_app(admin)) as client:
        done = await client.get(f"{_SERVICES}/{created.id}/export")
        assert done.status_code == 200
        document = yaml.safe_load(_unzip(done.content)["definition.yaml"])
        assert document["id"] == "cloud-files-v2"  # generated on the fly from the display name
        assert document["version"] == "1.0.0"  # no provenance
        assert document["name"] == "Cloud Files — v2!"
        bad_id = await client.get(
            f"{_SERVICES}/{created.id}/export", params={"definition_id": "Bad Id"}
        )
        assert bad_id.status_code == 422
        assert bad_id.json()["detail"] == {
            "code": "definition_id_invalid",
            "field": "definition_id",
            "message": bad_id.json()["detail"]["message"],
        }
        bad_version = await client.get(f"{_SERVICES}/{created.id}/export", params={"version": "1"})
        assert bad_version.json()["detail"]["code"] == "version_invalid"
        unknown = await client.get(f"{_SERVICES}/{uuid.uuid4()}/export")
        assert unknown.status_code == 404
        assert (await client.get(f"{_ENVS}/{uuid.uuid4()}/export")).status_code == 404
        wrong_kind = await client.get(f"{_ENVS}/{created.id}/export")
        assert wrong_kind.status_code == 404
        no_revision = await client.get(
            f"{_SERVICES}/{created.id}/export", params={"revision_id": str(uuid.uuid4())}
        )
        assert no_revision.status_code == 404


@pytest.mark.asyncio
async def test_a_service_exports_the_published_code_else_the_draft_or_the_chosen_version(db, admin):
    actor = make_actor(admin)
    created = await svc.create_service(
        actor, ServiceCreate(display_name="Versions", runtime="python", source="v1 = 1\n")
    )
    async with _client(_app(admin)) as client:

        async def code(**params) -> str:
            response = await client.get(f"{_SERVICES}/{created.id}/export", params=params)
            assert response.status_code == 200, response.text
            return _unzip(response.content)["service.py"].decode()

        assert await code() == "v1 = 1\n"  # unpublished: the draft
        first = await finish_revision(
            db, created.id, source="v1 = 1\n", image_hash=created.image_hash,
            tools=[SEARCH_TOOL], minutes=1, publish=True,
        )  # fmt: skip
        await svc.update_service(actor, created.id, ServicePatch(source="v2 = 2\n"))
        assert await code() == "v1 = 1\n"  # published wins over the newer draft
        assert await code(revision_id=str(first.id)) == "v1 = 1\n"
        latest = await svc.get_service(created.id)
        assert await code(revision_id=str(latest.latest_revision.id)) == "v2 = 2\n"


@pytest.mark.asyncio
async def test_an_export_holds_no_secret_no_client_no_key(db, admin):
    secret_value = "sk-live-VERY-SECRET-9f3a"
    client_secret = "client-secret-ZZZ-777"
    client_id = "client-id-QQQ-123"
    actor = make_actor(admin)
    created = await svc.create_service(
        actor,
        ServiceCreate(
            display_name="Has secrets",
            runtime="python",
            source=('x = context.secrets["API_TOKEN"]\ny = context.secrets["OTHER_KEY"]\n'),
            auth_type="oauth",
            credential_scope="shared",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_token_url="https://idp.example.com/token",
            oauth_client_id=client_id,
            oauth_client_secret=client_secret,
        ),
    )
    await service_secrets.set_secret(actor, created.id, "API_TOKEN", secret_value)
    async with _client(_app(admin)) as client:
        exported = await client.get(f"{_SERVICES}/{created.id}/export")
    assert exported.status_code == 200
    members = _unzip(exported.content)
    everything = b"\n".join(members.values()).decode()
    for forbidden in (secret_value, client_secret, client_id):
        assert forbidden not in everything
    document = yaml.safe_load(members["definition.yaml"])
    # The names the service stores or its code reads - never a value.
    assert document["secrets"] == ["API_TOKEN", "OTHER_KEY"]
    assert document["auth_type"] == "oauth"
    for key in ("oauth_client_id", "oauth_client_secret", "enabled", "api_key"):
        assert key not in document


# --- definition imports: edge cases ---------------------------------


@pytest.mark.asyncio
async def test_the_fixtures_carry_apt_packages_so_a_lost_list_is_caught(db, admin):
    async with _client(_app(admin)) as client:
        for name, route in (("intranet_docs_py", _SERVICES), (WORKSPACE_FIXTURES[0], _ENVS)):
            created = await client.post(f"{_DEFS}/import", files=_upload(fixture_zip(name)))
            got = (await client.get(f"{route}/{created.json()['server_id']}")).json()
            assert got["packages"] == ["jq"]
            exported = await client.get(f"{route}/{got['id']}/export")
            assert yaml.safe_load(_unzip(exported.content)["definition.yaml"])["packages"] == ["jq"]


@pytest.mark.asyncio
async def test_odd_yaml_values_are_refusals_or_text_never_a_500(db, admin):
    base = fixture_files(WORKSPACE_FIXTURES[0])["definition.yaml"].decode()
    huge = base + "max_instances: " + "9" * 5000 + "\n"
    dates = base.replace("description: Counts", "description: 2020-13-45 Counts")
    async with _client(_app(admin)) as client:
        refused = await client.post(f"{_DEFS}/preview", files=_upload(huge.encode()))
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == "yaml_invalid"
        assert "99999" not in refused.text
        ok = await client.post(f"{_DEFS}/preview", files=_upload(dates.encode()))
        assert ok.status_code == 200
        assert ok.json()["description"].startswith("2020-13-45")
        bare_date = base.replace("description: Counts words and", "description: 2020-01-02 #")
        assert (
            await client.post(f"{_DEFS}/preview", files=_upload(bare_date.encode()))
        ).status_code == 200


@pytest.mark.asyncio
async def test_an_export_names_the_secrets_of_the_exported_code(db, admin):
    actor = make_actor(admin)
    created = await svc.create_service(
        actor,
        ServiceCreate(
            display_name="Two codes", runtime="python", source='x = context.secrets["DRAFT_ONLY"]\n'
        ),
    )
    published = await finish_revision(
        db, created.id, source='x = context.secrets["PUBLISHED_ONE"]\n',
        image_hash=created.image_hash, tools=[SEARCH_TOOL], minutes=1, publish=True,
    )  # fmt: skip
    async with _client(_app(admin)) as client:

        async def names(**params) -> list[str]:
            response = await client.get(f"{_SERVICES}/{created.id}/export", params=params)
            assert response.status_code == 200, response.text
            return yaml.safe_load(_unzip(response.content)["definition.yaml"])["secrets"]

        assert await names() == ["PUBLISHED_ONE"]  # the published code, not the draft's
        assert await names(revision_id=str(published.id)) == ["PUBLISHED_ONE"]
        latest = (await svc.get_service(created.id)).latest_revision
        assert await names(revision_id=str(latest.id)) == ["DRAFT_ONLY"]


@pytest.mark.asyncio
async def test_a_service_that_cannot_be_written_as_a_definition_is_a_422_not_a_500(db, admin):
    reads = "\n".join(f'v{i} = context.secrets["SECRET_{i:03d}"]' for i in range(51))
    created = await svc.create_service(
        make_actor(admin), ServiceCreate(display_name="Many", runtime="python", source=reads)
    )
    async with _client(_app(admin)) as client:
        response = await client.get(f"{_SERVICES}/{created.id}/export")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert (detail["code"], detail["field"]) == ("export_invalid", "secrets")


_OAUTH_DEFINITION = dict(
    auth_type="oauth",
    credential_scope="shared",
    oauth_authorize_url="https://idp.example.com/authorize",
    oauth_token_url="https://idp.example.com/token",
    pip_packages=[],
)


async def _import_oauth(client, **changes) -> str:
    imported = await client.post(
        f"{_DEFS}/import",
        files=_upload(_service_zip(_service_yaml(**{**_OAUTH_DEFINITION, **changes}))),
    )
    assert imported.status_code == 201, imported.text
    return imported.json()["server_id"]


@pytest.mark.asyncio
async def test_an_imported_oauth_service_can_be_edited_but_not_enabled_or_published(db, admin):
    async with _client(_app(admin)) as client:
        server_id = await _import_oauth(client)
        url = f"{_SERVICES}/{server_id}"
        edited = await client.patch(
            url,
            json={
                "source": "print(2)\n",
                "network_allowlist": ["a.example.com"],
                "memory_mib": 2048,
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["enabled"] is False and edited.json()["oauth_client_id"] is None

        for body in ({"enabled": True}, {"enabled": True, "oauth_scopes": ["x"]}):
            refused = await client.patch(url, json=body)
            assert refused.status_code == 422, body
            detail = refused.json()["detail"]
            assert detail["code"] == "oauth_client_id_required"
            if body == {"enabled": True}:
                assert detail["field"] == "enabled" and "Auth tab" in detail["message"]
        # A save that touches auth keeps the full rules (the client is required).
        for body in ({"oauth_scopes": ["x"]}, {"auth_type": "oauth"}, {"credential_header": "X-A"}):
            touched = await client.patch(url, json=body)
            assert touched.status_code == 422, body
            assert touched.json()["detail"]["code"] == "oauth_client_id_required", body

        revision = await finish_revision(
            db, uuid.UUID(server_id), source="print(2)\n",
            image_hash=edited.json()["image_hash"], tools=[SEARCH_TOOL], minutes=3,
        )  # fmt: skip
        publish = await client.post(f"{_SERVICES}/{server_id}/revisions/{revision.id}/publish")
        assert publish.status_code == 422
        assert publish.json()["detail"]["code"] == "oauth_client_id_required"

        both = await client.patch(
            url,
            json={"enabled": True, "oauth_client_id": "cid", "oauth_client_secret": "csecret"},
        )
        assert both.status_code == 200, both.text
        assert both.json()["enabled"] is True and both.json()["oauth_client_id"] == "cid"
        published = await client.post(f"{_SERVICES}/{server_id}/revisions/{revision.id}/publish")
        assert published.status_code == 200, published.text


@pytest.mark.asyncio
async def test_the_https_rule_applies_to_an_oauth_import_in_production(db, admin, monkeypatch):
    monkeypatch.setattr("backend.oauth.discovery.is_production", lambda: True)
    data = _service_zip(
        _service_yaml(**{**_OAUTH_DEFINITION, "oauth_token_url": "http://idp.example.com/token"})
    )
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            response = await client.post(f"{_DEFS}/{route}", files=_upload(data))
            assert response.status_code == 422, route
            detail = response.json()["detail"]
            assert (detail["code"], detail["field"]) == ("oauth_url_invalid", "oauth_token_url")
        # https is fine.
        ok = await client.post(
            f"{_DEFS}/preview", files=_upload(_service_zip(_service_yaml(**_OAUTH_DEFINITION)))
        )
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_an_oversize_upload_is_never_parsed_as_a_form(db, admin, monkeypatch):
    """The cap is enforced on the bytes, before any multipart parsing (and so spooling)."""
    parsed: list[int] = []

    class Spy:
        def __init__(self, *args, **kwargs):
            parsed.append(1)
            raise AssertionError("an oversize body must not reach the multipart parser")

    monkeypatch.setattr("backend.api.admin.uploads.MultiPartParser", Spy)
    big = b"x" * (DEFINITION_UPLOAD_MAX_BYTES + 100_000)
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            declared = await client.post(f"{_DEFS}/{route}", files=_upload(big))
            assert declared.status_code == 413, route
            assert declared.json()["detail"]["code"] == "file_too_large"

        sent = 0
        total_chunks = 400

        async def chunks():
            nonlocal sent
            for _ in range(total_chunks):
                sent += 1
                yield b"y" * 16_384  # a chunked body: no Content-Length at all

        chunked = await client.post(
            f"{_DEFS}/preview",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=b"},
        )
        assert chunked.status_code == 413
        assert chunked.json()["detail"]["code"] == "file_too_large"
        # Cut off at the cap, not read to the end (6.5 MB would be 400 chunks).
        assert sent < total_chunks // 2
    assert parsed == []


@pytest.mark.asyncio
async def test_a_chunked_body_within_the_cap_is_read_and_parsed(db, admin):
    (name,) = WORKSPACE_FIXTURES
    body = fixture_files(name)["definition.yaml"]
    boundary = "xBOUNDARYx"
    payload = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="d.yaml"\r\n'
            f"Content-Type: application/yaml\r\n\r\n"
        ).encode()
        + body
        + f"\r\n--{boundary}--\r\n".encode()
    )

    async def chunks():
        for at in range(0, len(payload), 500):
            yield payload[at : at + 500]

    async with _client(_app(admin)) as client:
        response = await client.post(
            f"{_DEFS}/preview",
            content=chunks(),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "workspace"


@pytest.mark.asyncio
async def test_a_missing_file_part_is_file_missing_and_a_non_admin_is_refused_first(db, admin):
    async with _client(_app(admin)) as client:
        no_file = await client.post(f"{_DEFS}/preview", data={"display_name": "x"})
        assert no_file.status_code == 422
        assert no_file.json()["detail"]["code"] == "file_missing"
        not_multipart = await client.post(f"{_DEFS}/preview", content=b"{}")
        assert not_multipart.status_code == 422
    user = await make_user(db)
    big = b"x" * (DEFINITION_UPLOAD_MAX_BYTES + 100_000)
    async with _client(_app(user, admin=False)) as client:
        # Authorisation comes before any look at the body: 403, not 413.
        assert (await client.post(f"{_DEFS}/preview", files=_upload(big))).status_code == 403
        assert (await client.post(f"{_DEFS}/import", files=_upload(big))).status_code == 403
    near = None
    async with _client(_app(admin)) as client:
        # Just under the cap still reaches the reader (and is refused as a file, a 422).
        near = await client.post(
            f"{_DEFS}/preview", files=_upload(b"x" * (DEFINITION_UPLOAD_MAX_BYTES - 10))
        )
    assert near.status_code == 422


@pytest.mark.asyncio
async def test_the_preview_says_whose_credential_a_sign_in_uses(db, admin):
    async with _client(_app(admin)) as client:
        for scope in ("per_user", "shared"):
            document = _service_yaml(auth_type="static_api_key", credential_scope=scope)
            if scope == "shared":
                continue  # a shared static credential is refused for now (below)
            shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
            assert shown.json()["needs"]["credential_scope"] == scope
        oauth = await client.post(
            f"{_DEFS}/preview",
            files=_upload(_service_zip(_service_yaml(**_OAUTH_DEFINITION))),
        )
        assert oauth.json()["needs"]["credential_scope"] == "shared"
        none = await client.post(
            f"{_DEFS}/preview",
            files=_upload(_service_zip(_service_yaml(auth_type="none", credential_scope="shared"))),
        )
        assert none.json()["needs"]["credential_scope"] == "shared"


@pytest.mark.asyncio
async def test_the_generic_enable_refuses_an_oauth_service_with_no_client(db, admin):
    async with _client(_app(admin)) as client:
        server_id = await _import_oauth(client)
        refused = await client.post(f"/api/admin/tools/mcp-servers/{server_id}/enable")
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "oauth_client_id_required"
        assert "Auth tab" in detail["message"]
        assert (await client.get(f"{_SERVICES}/{server_id}")).json()["enabled"] is False
        # With a client entered it enables.
        await client.patch(
            f"{_SERVICES}/{server_id}",
            json={"oauth_client_id": "cid", "oauth_client_secret": "csecret"},
        )
        assert (
            await client.post(f"/api/admin/tools/mcp-servers/{server_id}/enable")
        ).status_code == 200


@pytest.mark.asyncio
async def test_the_assistant_enable_tool_refuses_an_oauth_service_with_no_client(db, admin):
    from backend.admin_agent.tools.registry import get_admin_tool
    from backend.admin_agent.tools.wrapper import AdminToolAuditCtx
    from backend.services import definitions as definitions_service
    from backend.tests.integration.test_mcp_servers_admin_tools import _run_and_drain

    created = await definitions_service.import_definition(
        make_actor(admin), _service_zip(_service_yaml(**_OAUTH_DEFINITION))
    )
    result = await _run_and_drain(
        get_admin_tool("enable_mcp_server"),
        {"server_id": str(created.server_id)},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    assert result.status == "error"
    assert "no OAuth client" in result.error and "Auth tab" in result.error
    assert (await svc.get_service(created.server_id)).enabled is False
