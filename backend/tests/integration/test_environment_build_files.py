"""Pinned build-time files of an environment: the 422s, the stored list, the hash
and the build it queues, what the runner is sent, the frozen copy and the sizes a finished
build records, the failure message, the fallback image and the Admin Assistant's tools.

The runner client is the only fake; the database, the services and the orchestrator loop are
real. A real image build needs a Docker daemon (``test_environment_build_files_docker.py``).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.execution_environments as svc
from backend import orchestrator
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.governance import AdminAction
from backend.environments.image import image_hash
from backend.sandbox_runner.schemas import BuildImageRequest, BuildImageResponse
from backend.schemas.execution_environments import (
    EnvironmentFile,
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_builds as builds
from backend.services.errors import ValidationError
from backend.tests.fixtures.environment_sessions import SessionRunner
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
BASE_IMAGE = "debian:trixie-slim"
SHA_A = "a" * 64
SHA_B = "b" * 64


def _file(**over: Any) -> dict[str, Any]:
    return {
        "url": "https://download.blender.org/release/Blender4.5/blender-4.5.0-linux-x64.tar.xz",
        "sha256": SHA_A,
        "path": "/opt/blender",
        "unpack": True,
        "strip_components": 0,
        **over,
    }


def _font(**over: Any) -> dict[str, Any]:
    return {
        "url": "https://fonts.example.com/Inter.ttf",
        "sha256": SHA_B,
        "path": "/usr/local/share/fonts/Inter.ttf",
        "unpack": False,
        "strip_components": 0,
        **over,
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
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Runner(SessionRunner):
    """The session fixtures' fake runner; a build can be made to fail with a message."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_with: str | None = None

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        if self.fail_with is not None:
            self.builds.append(request)
            return BuildImageResponse(
                outcome="failed", image="x", log_tail="ERROR: x\n", error=self.fail_with
            )
        return await super().build_image(request)


def _create(**overrides: Any) -> ExecutionEnvironmentCreate:
    values: dict[str, Any] = {
        "display_name": f"Env {uuid.uuid4().hex[:6]}",
        "exec_tool_enabled": True,
        "tools": [EnvironmentToolSpec(name="ver", argv_template=["blender", "--version"])],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _drain(runner: SessionRunner) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as caught:
        await coro
    return caught.value.detail


# --- create -----------------------------------------------------------------------------


async def test_create_stores_the_files_and_hashes_them(db):
    admin = await _admin(db)
    files = [_file(), _font()]
    created = await svc.create_execution_environment(admin, _create(files=files))
    assert [f.model_dump() for f in created.files] == files
    assert created.image_hash == image_hash(BASE_IMAGE, [], files=files)
    plain = await svc.create_execution_environment(admin, _create())
    assert plain.files == []
    assert plain.image_hash == image_hash(BASE_IMAGE, [])
    assert created.image_hash != plain.image_hash
    assert created.latest_build is not None and created.latest_build.status == "queued"
    got = await svc.get_execution_environment(created.id)
    assert [f.model_dump() for f in got.files] == files


async def test_unpack_defaults_to_off(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin,
        _create(
            files=[
                EnvironmentFile(url="https://example.com/a.bin", sha256=SHA_A, path="/opt/a.bin")
            ]
        ),
    )
    assert created.files[0].unpack is False


@pytest.mark.parametrize(
    ("files", "code", "field"),
    [
        ([_file(url="http://example.com/a.tar.gz")], "file_url_invalid", "files[0].url"),
        (
            [_file(), _file(path="/opt/b", url="https://user:pw@example.com/a.tar.gz")],
            "file_url_invalid",
            "files[1].url",
        ),
        ([_file(url="https://10.0.0.5/a.tar.gz")], "file_url_invalid", "files[0].url"),
        ([_file(url="https://127.0.0.1/a.tar.gz")], "file_url_invalid", "files[0].url"),
        ([_file(url="https://example.com/a.bin")], "file_url_invalid", "files[0].url"),
        ([_file(sha256="A" * 64)], "file_sha256_invalid", "files[0].sha256"),
        ([_file(sha256="abc")], "file_sha256_invalid", "files[0].sha256"),
        ([_font(), _file(sha256="")], "file_sha256_invalid", "files[1].sha256"),
        ([_file(path="/etc/cron.d/x")], "file_path_invalid", "files[0].path"),
        ([_file(path="/opt/collhive/python")], "file_path_invalid", "files[0].path"),
        ([_file(path="/opt/../etc")], "file_path_invalid", "files[0].path"),
        ([_file(path="/opt/blender/")], "file_path_invalid", "files[0].path"),
        ([_file(path="relative")], "file_path_invalid", "files[0].path"),
        ([_file(), _file(url="https://e.com/b.tar.gz")], "file_path_duplicate", "files[1].path"),
        (
            [_font(), _font(path="/usr/local/share/fonts/Inter.ttf/x", url="https://e.com/x")],
            "file_path_duplicate",
            "files[1].path",
        ),
        (
            [_file(path="/opt/blender/ext", url="https://e.com/e.zip"), _file()],
            "file_path_duplicate",
            "files[1].path",
        ),
        ([_file(), _file(path="/opt/other")], "file_url_duplicate", "files[1].url"),
        (
            [_file(), _file(path="/opt/other", url="https://e.com/o.tar.gz")],
            "file_url_duplicate",
            "files[1].url",
        ),
        ([_file(strip_components=4)], "file_strip_invalid", "files[0].strip_components"),
        (
            [_file(url="https://e.com/a.bin", unpack=False, strip_components=1)],
            "file_strip_invalid",
            "files[0].strip_components",
        ),
        (
            [_file(path=f"/opt/f{i}", unpack=False, url="https://e.com/x") for i in range(33)],
            "too_many_files",
            "files",
        ),
    ],
)
async def test_the_422_names_the_entry_and_the_field(db, files, code, field):
    admin = await _admin(db)
    detail = await _refusal(svc.create_execution_environment(admin, _create(files=files)))
    assert (detail["code"], detail["field"]) == (code, field)


async def test_a_refused_create_writes_nothing(db):
    admin = await _admin(db)
    await _refusal(svc.create_execution_environment(admin, _create(files=[_file(sha256="x")])))
    assert (await db.execute(select(EnvironmentBuild))).first() is None


# --- patch ------------------------------------------------------------------------------


async def test_patch_replaces_the_list_clears_it_and_leaves_it_when_not_sent(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(files=[_file()]))

    # not sent: unchanged, and no rebuild
    same = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(max_instances=2)
    )
    assert [f.model_dump() for f in same.files] == [_file()]
    assert same.image_hash == created.image_hash

    # the same list again: nothing to rebuild
    again = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(files=[EnvironmentFile(**_file())])
    )
    assert again.image_hash == created.image_hash

    # a new hash: a new build
    bumped = await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(files=[EnvironmentFile(**_file(sha256=SHA_B))]),
    )
    assert bumped.image_hash != created.image_hash
    assert bumped.latest_build.status == "queued"
    assert bumped.files[0].sha256 == SHA_B

    # cleared: the image is the plain one again
    cleared = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(files=[])
    )
    assert cleared.files == []
    assert cleared.image_hash == image_hash(BASE_IMAGE, [])


async def test_a_refused_patch_changes_nothing(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(files=[_file()]))
    detail = await _refusal(
        svc.update_execution_environment(
            admin,
            created.id,
            ExecutionEnvironmentPatch(
                files=[
                    EnvironmentFile(**_file()),
                    EnvironmentFile(**_file(url="https://e.com/other.tar.gz")),
                ]
            ),
        )
    )
    assert detail["code"] == "file_path_duplicate"
    got = await svc.get_execution_environment(created.id)
    assert [f.model_dump() for f in got.files] == [_file()]


# --- the build --------------------------------------------------------------------------


async def test_the_runner_is_sent_the_files_and_the_sizes_are_recorded(db):
    admin = await _admin(db)
    files = [_file(), _font()]
    created = await svc.create_execution_environment(admin, _create(files=files))
    runner = Runner()
    runner.installed = {"pip": [], "npm": [], "files": [[0, 345_000_000], [1, 310_000]]}
    await _drain(runner)
    # other tests of this module leave committed builds in the database: pick this one's
    [request] = [b for b in runner.builds if b.image_hash == created.image_hash]
    assert [f.model_dump() for f in request.files] == files
    assert request.image_hash == created.image_hash

    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "ready"
    build = await builds.get_build(created.id, got.latest_build.id)
    assert [(f.path, f.size, f.unpack) for f in build.files] == [
        ("/opt/blender", 345_000_000, True),
        ("/usr/local/share/fonts/Inter.ttf", 310_000, False),
    ]
    row = (await db.execute(select(EnvironmentBuild))).scalars().one()
    assert row.files == files
    assert row.installed["files"] == [[0, 345_000_000], [1, 310_000]]


async def test_the_build_freezes_the_files_it_was_queued_with(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(files=[_file()]))
    # the definition moves on before the queued build runs
    await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(files=[EnvironmentFile(**_file(sha256=SHA_B))]),
    )
    rows = (
        (await db.execute(select(EnvironmentBuild).order_by(EnvironmentBuild.created_at)))
        .scalars()
        .all()
    )
    assert [r.files[0]["sha256"] for r in rows] == [SHA_A, SHA_B]
    assert [r.image_hash for r in rows] == [
        image_hash(BASE_IMAGE, [], files=[_file()]),
        image_hash(BASE_IMAGE, [], files=[_file(sha256=SHA_B)]),
    ]


async def test_a_failed_file_stores_the_message_and_keeps_the_old_image(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(files=[_file()]))
    runner = Runner()
    await _drain(runner)

    await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(
            files=[EnvironmentFile(**_file()), EnvironmentFile(**_font(sha256="c" * 64))]
        ),
    )
    message = "files[1]: the download's sha256 is " + "9" * 64 + ", expected " + "c" * 64
    runner.fail_with = message
    await _drain(runner)

    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "failed"
    assert got.latest_build.error == message
    # new sessions keep using the first build: its frozen files, not the failed definition's
    db.expire_all()
    env = await db.get(
        __import__(
            "backend.db.models.environments", fromlist=["ExecutionEnvironment"]
        ).ExecutionEnvironment,
        created.id,
    )
    image = await builds.session_image(db, env)
    assert image.using_previous_build is True
    assert [f["sha256"] for f in image.files] == [SHA_A]
    assert image.image_hash == created.image_hash


async def test_an_environment_without_files_sends_none(db):
    admin = await _admin(db)
    await svc.create_execution_environment(admin, _create())
    runner = Runner()
    await _drain(runner)
    assert runner.builds and all(
        b.files == [] for b in runner.builds if b.image_hash == image_hash(BASE_IMAGE, [])
    )


# --- the Admin Assistant ----------------------------------------------------------------


async def test_the_admin_tools_take_files_through_the_confirm_gate_and_audit_them(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    tool = get_admin_tool("create_environment")
    assert tool is not None and tool.mutating is True
    args = {"display_name": f"Assistant {uuid.uuid4().hex[:6]}", "files": [_file(), _font()]}

    cards = []

    async def _decline(t, a):
        cards.append(await t.confirm_details(t.input_model(**a), actor=actor))
        return False

    declined = await run_admin_tool(tool, args, actor=actor, audit_ctx=ctx, confirm_cb=_decline)
    assert declined.status == "declined"
    [card] = cards
    [files_row] = [r for r in card.rows if r[0] == "Files"]
    assert files_row[1] == (
        "blender-4.5.0-linux-x64.tar.xz · download.blender.org · /opt/blender · aaaaaaaaaaaa; "
        "Inter.ttf · fonts.example.com · /usr/local/share/fonts/Inter.ttf · bbbbbbbbbbbb"
    )

    refused = await run_admin_tool(
        tool,
        {**args, "files": [_file(url="http://x.example/a.tar.gz")]},
        actor=actor,
        audit_ctx=ctx,
        confirmed=True,
    )
    assert refused.status == "error"
    assert "files[0].url" in refused.error or "https" in refused.error

    done = await run_admin_tool(tool, args, actor=actor, audit_ctx=ctx, confirmed=True)
    assert done.status == "success", done.error
    created = done.payload
    assert [f.path for f in created.files] == ["/opt/blender", "/usr/local/share/fonts/Inter.ttf"]

    update = get_admin_tool("update_environment")
    update_cards = []

    async def _look(t, a):
        update_cards.append(await t.confirm_details(t.input_model(**a), actor=actor))
        return True

    patched = await run_admin_tool(
        update,
        {"environment_id": str(created.id), "files": [_font()]},
        actor=actor,
        audit_ctx=ctx,
        confirm_cb=_look,
    )
    assert patched.status == "success", patched.error
    assert [f.path for f in patched.payload.files] == ["/usr/local/share/fonts/Inter.ttf"]
    [update_card] = update_cards
    [change] = [r for r in update_card.rows if r[0] == "files"]
    assert "blender-4.5.0-linux-x64.tar.xz · download.blender.org · /opt/blender" in change[1]
    assert change[2] == (
        "Inter.ttf · fonts.example.com · /usr/local/share/fonts/Inter.ttf · bbbbbbbbbbbb"
    )

    pending = asyncio.all_tasks() - before - {asyncio.current_task()}
    await asyncio.gather(*pending)
    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == user.id,
                        AdminAction.action_type.in_(
                            [
                                AdminActionType.EXECUTION_ENVIRONMENT_CREATED.value,
                                AdminActionType.EXECUTION_ENVIRONMENT_UPDATED.value,
                            ]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        by_type = {r.action_type: r.confirmed_payload for r in rows}
    assert by_type[AdminActionType.EXECUTION_ENVIRONMENT_CREATED.value]["files"] == [
        _file(),
        _font(),
    ]
    assert by_type[AdminActionType.EXECUTION_ENVIRONMENT_UPDATED.value]["files"] == [_font()]


async def test_a_later_file_nests_into_an_earlier_archive_and_strip_is_kept(db):
    admin = await _admin(db)
    release = _file(strip_components=1)
    ext = _file(
        url="https://extensions.blender.org/download/sha256:" + "f" * 64 + "/add-on-x-v1.zip",
        sha256=SHA_B,
        path="/opt/blender/5.2/extensions/system/x",
    )
    created = await svc.create_execution_environment(admin, _create(files=[release, ext]))
    assert [f.model_dump() for f in created.files] == [release, ext]
    assert created.image_hash == image_hash(BASE_IMAGE, [], files=[release, ext])
    # the other order is another image (and is refused at save when nested the wrong way)
    assert created.image_hash != image_hash(BASE_IMAGE, [], files=[ext, release])
    detail = await _refusal(
        svc.update_execution_environment(
            admin,
            created.id,
            ExecutionEnvironmentPatch(files=[EnvironmentFile(**f) for f in (ext, release)]),
        )
    )
    assert (detail["code"], detail["field"]) == ("file_path_duplicate", "files[1].path")
    runner = Runner()
    await _drain(runner)
    [request] = [b for b in runner.builds if b.image_hash == created.image_hash]
    assert [f.model_dump() for f in request.files] == [release, ext]


async def test_a_runner_that_refuses_the_hash_of_a_files_build_is_named(db):
    from backend.sandbox_runner.client import SandboxRunnerRequestError

    class Refusing(Runner):
        async def build_image(self, request):
            raise SandboxRunnerRequestError(
                422, "Value error, image_hash is not the hash of this definition"
            )

    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(files=[_file()]))
    await _drain(Refusing())
    got = await svc.get_execution_environment(created.id)
    assert got.latest_build.status == "failed"
    assert "runs a different CollHive version" in got.latest_build.error
    assert "(its build-time files code differs); update it." in got.latest_build.error
