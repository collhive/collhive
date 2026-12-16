"""A service's pinned build-time files over the API and definitions: ``files`` in a service
definition (absent: none), the refusals the environments' rules give, what an import stores and
the preview shows, the context API a definition needs (3), the export rule, the image hash and the
build a save queues, the revision freezing the draft's files, and a files-only draft change being
a new publishable revision. The database and the services are real; the runner is the in-memory
``ServiceRunner``."""

from __future__ import annotations

import io
import os
import uuid
import zipfile
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.services import Service, ServiceRevision
from backend.environments.image import image_hash
from backend.schemas.execution_environments import EnvironmentFile
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import definitions
from backend.services import service_containers as containers
from backend.services import service_revisions as revisions
from backend.services import tool_services as svc
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    ServiceRunner,
    make_service_world,
    use_service_runner,
)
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

ARCHIVE = {
    "url": "https://example.com/searxng-1.0.tar.gz",
    "sha256": "a" * 64,
    "path": "/opt/searxng",
    "unpack": True,
    "strip_components": 1,
}
MODEL = {
    "url": "https://example.com/model.bin",
    "sha256": "b" * 64,
    "path": "/usr/local/share/models/model.bin",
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


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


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
        context_api = 3 if "files" in changes else 1
    document["requires"] = {**document["requires"], "context_api": context_api}
    return document


def _exported(content: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def _stored(db, server_id: str) -> Service:
    return await db.get(Service, uuid.UUID(server_id))


async def _rows(db: AsyncSession, service_id: uuid.UUID) -> list[ServiceRevision]:
    result = await db.execute(
        select(ServiceRevision)
        .where(ServiceRevision.service_id == service_id)
        .order_by(ServiceRevision.number)
    )
    return list(result.scalars().all())


# --- definitions: import, preview, refusals ------------------------------------------------------


@pytest.mark.asyncio
async def test_an_absent_key_is_no_files_and_a_stated_list_is_stored_previewed_and_hashed(
    db, admin
):
    async with _client(_app(admin)) as client:
        plain = await client.post(f"{_DEFS}/import", files=_upload(_service_zip(_document())))
        assert plain.status_code == 201, plain.text
        got = (await client.get(f"{_SERVICES}/{plain.json()['server_id']}")).json()
        assert got["files"] == []
        plain_service = await _stored(db, plain.json()["server_id"])
        assert plain_service.files == []

        document = _document(files=[ARCHIVE, MODEL])
        shown = await client.post(f"{_DEFS}/preview", files=_upload(_service_zip(document)))
        assert shown.status_code == 200, shown.text
        assert [f["path"] for f in shown.json()["needs"]["files"]] == [
            "/opt/searxng",
            "/usr/local/share/models/model.bin",
        ]
        imported = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(document)),
            data={"display_name": "Search"},
        )
        assert imported.status_code == 201, imported.text
        server_id = imported.json()["server_id"]
        got = (await client.get(f"{_SERVICES}/{server_id}")).json()
    assert [f["path"] for f in got["files"]] == [
        "/opt/searxng",
        "/usr/local/share/models/model.bin",
    ]
    service = await _stored(db, server_id)
    assert service.files == [
        {**ARCHIVE},
        {**MODEL, "unpack": False, "strip_components": 0},
    ]
    # The image hash carries them, and the build the import queued froze them.
    assert revisions.current_hashes(service)[1] == image_hash(
        service.base_image,
        service.packages,
        python_enabled=True,
        service_runtime_version=service.service_runtime_version,
        files=service.files,
    )
    assert revisions.current_hashes(service)[1] != revisions.current_hashes(plain_service)[1]
    build = (
        await db.execute(
            select(EnvironmentBuild).where(EnvironmentBuild.environment_id == service.id)
        )
    ).scalar_one()
    assert build.files == service.files
    (revision,) = await _rows(db, service.id)
    assert revision.files == service.files


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "code", "field"),
    [
        ({**ARCHIVE, "url": "http://example.com/a.tar.gz"}, "file_url_invalid", "files[0].url"),
        ({**ARCHIVE, "sha256": "nothex"}, "file_sha256_invalid", "files[0].sha256"),
        ({**ARCHIVE, "path": "/srv/x"}, "file_path_invalid", "files[0].path"),
        ({**ARCHIVE, "path": "/opt/collhive/x"}, "file_path_invalid", "files[0].path"),
        ({**ARCHIVE, "unpack": False}, "file_strip_invalid", "files[0].strip_components"),
        (
            {**ARCHIVE, "url": "https://example.com/a.bin"},
            "file_url_invalid",
            "files[0].url",
        ),
    ],
)
async def test_a_bad_file_is_refused_at_preview_and_import_with_the_environments_codes(
    db, admin, entry, code, field
):
    zipped = _service_zip(_document(files=[entry]))
    async with _client(_app(admin)) as client:
        for route in ("preview", "import"):
            refused = await client.post(f"{_DEFS}/{route}", files=_upload(zipped))
            assert refused.status_code == 422, (route, refused.text)
            detail = refused.json()["detail"]
            assert (detail["code"], detail["field"]) == (code, field)


@pytest.mark.asyncio
async def test_a_duplicate_and_an_unknown_key_are_refused(db, admin):
    async with _client(_app(admin)) as client:
        duplicate = await client.post(
            f"{_DEFS}/import",
            files=_upload(
                _service_zip(_document(files=[ARCHIVE, {**MODEL, "url": ARCHIVE["url"]}]))
            ),
        )
        assert duplicate.status_code == 422, duplicate.text
        assert duplicate.json()["detail"]["code"] == "file_url_duplicate"
        unknown = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(_document(files=[{**ARCHIVE, "mode": "0777"}]))),
        )
        assert unknown.status_code == 422, unknown.text


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [1, 2])
async def test_files_with_an_older_context_api_are_refused(db, admin, declared):
    zipped = _service_zip(_document(context_api=declared, files=[ARCHIVE]))
    async with _client(_app(admin)) as client:
        refused = await client.post(f"{_DEFS}/import", files=_upload(zipped))
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["field"] == "requires.context_api"


@pytest.mark.asyncio
async def test_context_api_3_with_files_is_accepted(db, admin):
    async with _client(_app(admin)) as client:
        accepted = await client.post(
            f"{_DEFS}/import",
            files=_upload(_service_zip(_document(context_api=3, files=[ARCHIVE]))),
        )
    assert accepted.status_code == 201, accepted.text


@pytest.mark.asyncio
async def test_export_declares_3_with_files_and_omits_the_key_without(db, admin):
    async with _client(_app(admin)) as client:
        for label, changes, expected in (
            ("files", {"files": [ARCHIVE]}, 3),
            ("plain", {}, 1),
        ):
            imported = await client.post(
                f"{_DEFS}/import",
                files=_upload(_service_zip(_document(context_api=3, **changes))),
                data={"display_name": f"Svc {label}"},
            )
            assert imported.status_code == 201, imported.text
            exported = await client.get(f"{_SERVICES}/{imported.json()['server_id']}/export")
            document = yaml.safe_load(_unzip(exported.content)["definition.yaml"])
            assert document["requires"]["context_api"] == expected, label
            if changes:
                assert document["files"] == [ARCHIVE]
            else:
                assert "files" not in document
            again = await client.post(
                f"{_DEFS}/import",
                files=_upload(exported.content),
                data={"display_name": f"Svc {label} copy"},
            )
            assert again.status_code == 201, again.text
            copy = (await client.get(f"{_SERVICES}/{again.json()['server_id']}")).json()
            assert [f["path"] for f in copy["files"]] == [
                f["path"] for f in changes.get("files", [])
            ]


# --- the admin API, the build, the revision ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_api_validates_stores_and_clears_files(db, admin):
    async with _client(_app(admin)) as client:
        bad = await client.post(
            _SERVICES,
            json={"display_name": "B", "runtime": "python", "files": [{**ARCHIVE, "sha256": "x"}]},
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "file_sha256_invalid"
        stdio = await client.post(
            _SERVICES,
            json={
                "display_name": "Stdio",
                "runtime": "stdio_mcp",
                "source": 'package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n',
                "files": [ARCHIVE],
            },
        )
        assert stdio.status_code == 422
        assert stdio.json()["detail"]["code"] == "files_need_code_service"
        created = await client.post(
            _SERVICES, json={"display_name": "G", "runtime": "python", "files": [ARCHIVE]}
        )
        assert created.status_code == 201, created.text
        url = f"{_SERVICES}/{created.json()['id']}"
        # Unrelated patches and an unset field leave them; an empty list clears them.
        other = await client.patch(url, json={"call_timeout_seconds": 90})
        assert [f["path"] for f in other.json()["files"]] == ["/opt/searxng"]
        refused = await client.patch(url, json={"files": [{**ARCHIVE, "path": "/etc/x"}]})
        assert refused.status_code == 422
        assert refused.json()["detail"]["field"] == "files[0].path"
        cleared = await client.patch(url, json={"files": []})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["files"] == []
        assert (await _stored(db, created.json()["id"])).files == []


@pytest.mark.asyncio
async def test_a_files_only_draft_change_is_a_new_publishable_revision_and_freezes_the_files(
    db, runner
):
    world = await make_service_world(db, runner)
    sid = world.service.id
    published = world.revision
    before = await svc.get_service(sid)
    assert before.has_unpublished_changes is False
    before_hash = published.image_hash

    updated = await svc.update_service(
        world.admin, sid, ServicePatch(files=[EnvironmentFile(**ARCHIVE)])
    )
    assert updated.has_unpublished_changes is True
    new_hash = revisions.current_hashes(await db.get(Service, sid))[1]
    assert new_hash != before_hash
    new = [r for r in await _rows(db, sid) if r.files]
    assert len(new) == 1
    (new,) = new
    # Same code, other image: the revision froze the files and carries the new image hash.
    assert (new.source, new.source_hash) == (published.source, published.source_hash)
    assert new.image_hash == new_hash != published.image_hash
    assert new.files == [ARCHIVE]
    assert published.files == []
    # The build the save queued froze the very same list.
    build = (
        await db.execute(
            select(EnvironmentBuild).where(
                EnvironmentBuild.environment_id == sid,
                EnvironmentBuild.image_hash == new_hash,
            )
        )
    ).scalar_one()
    assert build.files == [ARCHIVE]

    # The claim carries them to the runner (the build and the extraction).
    claimed = await revisions.claim_next_revision()
    while claimed is not None and claimed.id != new.id:
        await revisions.finish_revision(claimed.id, tools=None, error="superseded")
        claimed = await revisions.claim_next_revision()
    assert claimed is not None and list(claimed.files) == [ARCHIVE]
    assert await revisions.finish_revision(claimed.id, tools=[SEARCH_TOOL], error=None)
    after = await svc.publish_revision(world.admin, sid, new.id)
    assert after.published_revision.id == new.id
    assert after.has_unpublished_changes is False

    # A container of the published revision starts on the image built from the frozen files.
    info = await containers.load_call_info(sid)
    assert info.revision_id == new.id
    definition = await containers.image_definition(sid, new.image_hash)
    assert definition is not None and list(definition.files) == [ARCHIVE]

    # Editing the draft's files afterwards does not touch the published revision's.
    await svc.update_service(world.admin, sid, ServicePatch(files=[]))
    row = await db.get(ServiceRevision, new.id)
    assert row.files == [ARCHIVE]


@pytest.mark.asyncio
async def test_the_same_files_again_queue_no_new_revision(db, runner):
    world = await make_service_world(db, runner)
    patch_ = ServicePatch(files=[EnvironmentFile(**ARCHIVE)])
    await svc.update_service(world.admin, world.service.id, patch_)
    await svc.update_service(world.admin, world.service.id, patch_)
    assert len([r for r in await _rows(db, world.service.id) if r.files]) == 1


@pytest.mark.asyncio
async def test_export_writes_the_chosen_versions_files_and_the_context_api_follows(db, runner):
    world = await make_service_world(db, runner)
    sid = world.service.id
    await svc.update_service(world.admin, sid, ServicePatch(files=[EnvironmentFile(**ARCHIVE)]))
    # The published version has none: the export has none and declares 1; the draft's files
    # are not exported while a version is published.
    published_doc = _exported((await definitions.export_service(sid)).content)
    assert "files" not in published_doc and published_doc["requires"]["context_api"] == 1
    (new,) = [r for r in await _rows(db, sid) if r.files]
    chosen = _exported((await definitions.export_service(sid, revision_id=new.id)).content)
    assert chosen["files"] == [ARCHIVE] and chosen["requires"]["context_api"] == 3


@pytest.mark.asyncio
async def test_export_of_an_unpublished_service_writes_the_drafts_files(db, runner):
    world = await make_service_world(db, runner)
    created = await svc.create_service(
        world.admin,
        ServiceCreate(
            display_name=f"Draft {uuid.uuid4().hex[:6]}",
            runtime="python",
            source="def tools(): return []\n",
            files=[EnvironmentFile(**ARCHIVE)],
        ),
    )
    document = _exported((await definitions.export_service(created.id)).content)
    assert document["files"] == [ARCHIVE] and document["requires"]["context_api"] == 3


# --- the published version's files survive a rebuild and a runner move ----------------------------

SECOND = {**MODEL, "unpack": False, "strip_components": 0}
TWO = [ARCHIVE, SECOND]


@pytest.fixture
def shim_bump(monkeypatch):
    """Call it to ship a new shim version: every service image hash changes, nothing else."""
    from backend.constants import SERVICE_RUNTIME_VERSION

    def bump() -> None:
        for module in ("backend.db.models.services", "backend.services.service_revisions"):
            monkeypatch.setattr(f"{module}.SERVICE_RUNTIME_VERSION", SERVICE_RUNTIME_VERSION + 100)

    return bump


async def _build_of(db, service_id, image_hash) -> EnvironmentBuild:
    return (
        await db.execute(
            select(EnvironmentBuild).where(
                EnvironmentBuild.environment_id == service_id,
                EnvironmentBuild.image_hash == image_hash,
            )
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_a_shim_bump_rebuilds_a_published_version_with_files_and_publishes_it_itself(
    db, runner, shim_bump
):
    world = await make_service_world(db, runner, files=[EnvironmentFile(**f) for f in TWO])
    sid = world.service.id
    assert world.revision.files == TWO

    shim_bump()
    queued = await revisions.reconcile_revisions()
    assert len(queued) == 1
    rebuild = await db.get(ServiceRevision, queued[0], populate_existing=True)
    # The rebuild carries the published version's files (revision, build row and the claim).
    assert rebuild.rebuild_of == world.revision.id
    assert rebuild.files == TWO
    assert rebuild.image_hash != world.revision.image_hash
    build = await _build_of(db, sid, rebuild.image_hash)
    assert build.files == TWO
    assert rebuild.image_hash == image_hash(
        build.base_image,
        build.packages,
        python_enabled=True,
        service_runtime_version=build.service_runtime_version,
        files=TWO,
    )
    claimed = await revisions.claim_next_revision()
    assert claimed is not None and claimed.id == rebuild.id
    assert [dict(f) for f in claimed.files] == TWO

    # Finishing it publishes it by itself: the frozen definitions (two files) compare equal.
    assert await revisions.finish_revision(claimed.id, tools=[SEARCH_TOOL], error=None)
    current = await svc.get_service(sid)
    assert current.published_revision.id == rebuild.id
    assert current.published_by is None
    # The export of the published version still carries the files, under context API 3.
    document = _exported((await definitions.export_service(sid)).content)
    assert document["files"] == TWO and document["requires"]["context_api"] == 3


@pytest.mark.asyncio
async def test_a_published_image_queued_after_a_runner_move_is_built_with_its_own_files(db, runner):
    world = await make_service_world(db, runner, files=[EnvironmentFile(**f) for f in TWO])
    sid = world.service.id
    published_image = world.revision.image_hash
    # The draft moves on (other files), so the published image is not the current definition's.
    await svc.update_service(world.admin, sid, ServicePatch(files=[EnvironmentFile(**ARCHIVE)]))
    service = await db.get(Service, sid, populate_existing=True)
    assert revisions.current_hashes(service)[1] != published_image

    build_id = await revisions.queue_published_image(db, service)
    assert build_id is not None
    queued = await db.get(EnvironmentBuild, build_id)
    # It is the published image's own build: the same hash, from the frozen two files.
    assert queued.image_hash == published_image
    assert queued.files == TWO
