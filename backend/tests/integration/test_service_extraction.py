"""Service tool extraction: the orchestrator's job
(``backend.orchestrator.run_extraction``) over a fake runner client - claim,
heartbeat and the stale rule, superseded revisions, the sandbox (no network, a
short lease, the source written, list mode run, ALWAYS deleted), the parse and
validation failures, the active revision switching, the manifest, the
reconcile, the re-extract and build-read routes.

The database and the services are real; the runner client is the only fake. A
real Docker daemon is covered by ``test_service_extraction_docker.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend import orchestrator
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    ORCHESTRATOR_JOB_STALE_SECONDS,
    SERVICE_REVISION_ERROR_MAX_CHARS,
    SERVICE_REVISIONS_KEPT,
    SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS,
    SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS,
    SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.services import Service, ServiceRevision
from backend.main import create_app
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.sandbox_runner.client import SandboxRunnerRequestError
from backend.sandbox_runner.schemas import (
    CreateSandboxRequest,
    EnvironmentImagesRemoved,
    ExecResponse,
    SandboxInfo,
)
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import environment_builds as builds
from backend.services import environment_sessions, service_revisions
from backend.services import tool_services as svc
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_environment_builds import FakeRunner
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/services"

_PY_SOURCE = (
    "from collhive import tool\n\n"
    "@tool(read_only=True)\ndef search(context, q: str):\n    '''S.'''\n"
)
_NODE_SOURCE = (
    "import { tool } from 'collhive';\n"
    "export const search = tool({description: 'S'}, async () => 1);\n"
)


def _schema(**properties: Any) -> dict[str, Any]:
    props = properties or {"q": {"type": "string"}}
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


def _tool(name: str = "search", **overrides: Any) -> dict[str, Any]:
    tool = {
        "name": name,
        "description": f"Run {name}.",
        "input_schema": _schema(),
        "read_only": False,
        "destructive": False,
    }
    tool.update(overrides)
    return tool


def _listing(
    tools: list[dict[str, Any]], runtime: str = "python", hooks: list[str] | None = None
) -> ExecResponse:
    document: dict[str, Any] = {"runtime": runtime, "context_api": 1, "tools": tools}
    if hooks is not None:
        document["hooks"] = hooks
    return ExecResponse(
        outcome="completed", exit_code=0, stdout=json.dumps(document) + "\n", stderr=""
    )


class ExtractionRunner(FakeRunner):
    """FakeRunner plus a sandbox that answers list mode with `listing`."""

    def __init__(self, tools: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.tools = (
            tools
            if tools is not None
            else [_tool("find", read_only=True), _tool("drop", destructive=True)]
        )
        self.listing: ExecResponse | None = None
        # The hooks list mode reports (None: a shim from before hooks, no `hooks` key).
        self.hooks: list[str] | None = None
        self.created: list[CreateSandboxRequest] = []
        self.execs: list[tuple[list[str], float]] = []
        self.files: dict[str, bytes] = {}
        self.modes: dict[str, int | None] = {}
        self.deleted: list[str] = []
        self.create_error: Exception | None = None
        self.write_error: Exception | None = None
        self.exec_error: Exception | None = None
        self.exec_gate: asyncio.Event | None = None

    async def create_sandbox(self, request: CreateSandboxRequest) -> SandboxInfo:
        self.created.append(request)
        if self.create_error is not None:
            raise self.create_error
        return SandboxInfo(
            sandbox_id="b" * 64,
            environment_id=request.environment_id,
            session_id=request.session_id,
            definition_hash=request.definition_hash,
            image="x",
            running=True,
            created_at=0,
            last_used_at=0,
            expires_at=1,
            deadline=1,
        )

    async def write_file(
        self, sandbox_id: str, path: str, data: bytes, mode: int | None = None
    ) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.files[path] = data
        self.modes[path] = mode

    async def exec(self, sandbox_id: str, argv: list[str], timeout: float) -> ExecResponse:
        self.execs.append((argv, timeout))
        if self.exec_gate is not None:
            await self.exec_gate.wait()
        if self.exec_error is not None:
            raise self.exec_error
        if self.listing is not None:
            return self.listing
        runtime = "python" if argv[0].endswith("python3") else "node"
        return _listing(self.tools, runtime, self.hooks)

    async def remove_sandbox(self, sandbox_id: str) -> bool:
        self.deleted.append(sandbox_id)
        return True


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


def _create(**overrides: Any) -> ServiceCreate:
    values: dict[str, Any] = {
        "display_name": f"Files {uuid.uuid4().hex[:6]}",
        "runtime": "python",
        "source": _PY_SOURCE,
    }
    values.update(overrides)
    return ServiceCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _drain(runner) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


async def _revisions(db: AsyncSession, service_id: uuid.UUID) -> list[ServiceRevision]:
    result = await db.execute(
        select(ServiceRevision)
        .where(ServiceRevision.service_id == service_id)
        .order_by(ServiceRevision.created_at, ServiceRevision.id)
    )
    rows = list(result.scalars().all())
    for row in rows:
        await db.refresh(row)
    return rows


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def rows(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [SimpleNamespace(**c) for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit(monkeypatch) -> _Audit:
    recorder = _Audit()
    monkeypatch.setattr(svc, "write_admin_action", recorder)
    monkeypatch.setattr(builds, "write_admin_action", recorder)
    return recorder


# --- the happy path ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_queued_revision_builds_lists_and_becomes_the_draft_not_the_published(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    assert created.tools == [] and created.draft_revision is None
    assert created.published_revision is None and created.has_unpublished_changes
    runner = ExtractionRunner()

    assert await _drain(runner) == 2  # the build, then the extraction
    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded" and revision.error is None
    assert [t["name"] for t in revision.tools] == ["find", "drop"]
    assert revision.started_at and revision.finished_at and revision.heartbeat_at

    # The sandbox: no network, a short lease, the extract- session id, deleted.
    (request,) = runner.created
    assert request.internet_access is False and request.egress is None
    assert request.idle_ttl == SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS
    assert request.max_lifetime == SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS
    install = await environment_sessions.install_id()
    assert request.session_id == environment_sessions.sandbox_label(
        install, f"extract-{revision.id}"
    )
    assert (
        request.environment_id == str(created.id) and request.definition_hash == created.image_hash
    )
    assert runner.deleted == ["b" * 64]
    # The frozen source went in through the file route; list mode ran as the venv python.
    assert runner.files == {"/work/service.py": _PY_SOURCE.encode()}
    [(argv, timeout)] = runner.execs
    assert argv == [
        "/opt/collhive/python/bin/python3",
        "-I",
        "-m",
        "collhive._list",
        "/work/service.py",
    ]
    assert timeout == SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS

    # The admin's draft shows them; employees (and the manifest personas attach from)
    # get nothing until an admin publishes.
    fresh = await svc.get_service(created.id)
    assert [t.name for t in fresh.tools] == ["find", "drop"]
    assert fresh.draft_revision.id == revision.id and fresh.using_previous_revision is False
    assert fresh.published_revision is None and fresh.manifest_tool_names == []
    assert (fresh.tools[0].read_only, fresh.tools[1].destructive) == (True, True)
    server = await db.get(McpServer, created.id)
    assert (await resolve_server_manifest(db, server))["tools"] == []

    published = await svc.publish_revision(admin, created.id, revision.id)
    assert published.published_revision.id == revision.id
    assert published.published_by == admin.id and published.published_at is not None
    assert published.has_unpublished_changes is False
    assert published.manifest_tool_names == ["find", "drop"]
    manifest = await resolve_server_manifest(db, server)
    assert [t["name"] for t in manifest["tools"]] == ["find", "drop"]
    assert manifest["tools"][0]["annotations"]["readOnlyHint"] is True
    assert manifest["tools"][1]["annotations"]["destructiveHint"] is True


@pytest.mark.asyncio
async def test_the_hooks_list_mode_reports_are_stored_on_the_version_and_shown(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.hooks = ["forget_user"]
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.hooks == ["forget_user"]
    # A draft's hook does not count until it is published: employees' version decides.
    assert (await svc.get_service(created.id)).forget_user_hook is False
    await svc.publish_revision(admin, created.id, revision.id)
    assert (await svc.get_service(created.id)).forget_user_hook is True

    # A new version without it: the published one still counts until that is published.
    await svc.update_service(
        admin, created.id, ServicePatch(source=_PY_SOURCE + "# no hook any more\n")
    )
    runner.hooks = []
    await _drain(runner)
    assert (await svc.get_service(created.id)).forget_user_hook is True


@pytest.mark.asyncio
async def test_a_node_service_is_listed_with_the_node_shim(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create(runtime="node", source=_NODE_SOURCE))
    runner = ExtractionRunner([_tool("search_files")])
    await _drain(runner)
    assert runner.files == {"/work/service.mjs": _NODE_SOURCE.encode()}
    [(argv, _)] = runner.execs
    # An absolute node, so an npm package named `node` cannot replace it.
    assert argv == ["/usr/bin/node", "/opt/collhive/runtime/node/list.mjs", "/work/service.mjs"]
    assert [t.name for t in (await svc.get_service(created.id)).tools] == ["search_files"]


@pytest.mark.asyncio
async def test_a_new_succeeded_revision_is_the_draft_and_employees_keep_the_published_one(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner([_tool("old_tool")])
    await _drain(runner)
    first_id = (await _revisions(db, created.id))[0].id
    await svc.publish_revision(admin, created.id, first_id)
    runner.tools = [_tool("new_tool")]
    await svc.update_service(admin, created.id, ServicePatch(source=_PY_SOURCE + "# v2\n"))
    await _drain(runner)

    server = await db.get(McpServer, created.id)
    fresh = await svc.get_service(created.id)
    first, second = await _revisions(db, created.id)
    # The draft is the new version; the published one (what employees call, and the
    # manifest) is still the first.
    assert [t.name for t in fresh.tools] == ["new_tool"] and not fresh.using_previous_revision
    assert fresh.draft_revision.id == second.id and fresh.draft_revision.number == 2
    assert fresh.published_revision.id == first.id and fresh.published_revision.number == 1
    assert fresh.has_unpublished_changes and fresh.manifest_tool_names == ["old_tool"]
    assert [t["name"] for t in (await resolve_server_manifest(db, server))["tools"]] == ["old_tool"]
    # No rebuild for a source edit: one build, two sandboxes.
    assert len(runner.builds) == 1 and len(runner.created) == 2

    # Publishing the new version moves every new call to it ...
    forward = await svc.publish_revision(admin, created.id, second.id)
    assert forward.manifest_tool_names == ["new_tool"] and not forward.has_unpublished_changes
    # ... and a rollback is publishing the older one.
    back = await svc.publish_revision(admin, created.id, first.id)
    assert back.published_revision.id == first.id and back.manifest_tool_names == ["old_tool"]
    assert back.has_unpublished_changes  # the draft is still the newer source
    assert [t.name for t in back.tools] == ["new_tool"]


@pytest.mark.asyncio
async def test_a_broken_save_fails_its_revision_and_the_published_one_keeps_serving(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner([_tool("good_tool")])
    await _drain(runner)
    good = (await _revisions(db, created.id))[0]
    await svc.publish_revision(admin, created.id, good.id)

    runner.listing = ExecResponse(
        outcome="completed",
        exit_code=1,
        stdout=json.dumps(
            {"runtime": "python", "context_api": 1, "error": "SyntaxError (line 2): invalid syntax"}
        ),
        stderr="",
    )
    await svc.update_service(admin, created.id, ServicePatch(source="def (:\n"))
    await _drain(runner)

    fresh = await svc.get_service(created.id)
    assert fresh.latest_revision.status == "failed"
    assert fresh.latest_revision.error == "SyntaxError (line 2): invalid syntax"
    assert fresh.using_previous_revision is True
    assert [t.name for t in fresh.tools] == ["good_tool"]
    assert fresh.published_revision.id == good.id
    server = await db.get(McpServer, created.id)
    assert [t["name"] for t in (await resolve_server_manifest(db, server))["tools"]] == [
        "good_tool"
    ]
    assert runner.deleted == ["b" * 64, "b" * 64]
    # The failed version cannot be published.
    with pytest.raises(ValidationError) as refused:
        await svc.publish_revision(admin, created.id, fresh.latest_revision.id)
    assert refused.value.detail["code"] == "revision_not_succeeded"


@pytest.mark.asyncio
async def test_an_image_only_change_extracts_again_on_the_new_image(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner([_tool("one")])
    await _drain(runner)
    await svc.update_service(admin, created.id, ServicePatch(packages=["jq"]))
    runner.tools = [_tool("two")]
    await _drain(runner)
    assert len(runner.builds) == 2
    first, second = await _revisions(db, created.id)
    assert first.image_hash != second.image_hash and first.source_hash == second.source_hash
    assert [t.name for t in (await svc.get_service(created.id)).tools] == ["two"]


# --- failures ---------------------------------------------------------------------------------


async def _failed_extraction(db, runner) -> ServiceRevision:
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed" and revision.tools is None
    assert revision.finished_at is not None
    assert "\n" not in revision.error and len(revision.error) <= SERVICE_REVISION_ERROR_MAX_CHARS
    assert runner.deleted == ["b" * 64], "the sandbox is deleted on every outcome"
    return revision


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "fragment"),
    [
        (
            ExecResponse(
                outcome="timeout", exit_code=None, stdout="", stderr="starting\nstill importing"
            ),
            f"took longer than {SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS} seconds",
        ),
        (
            ExecResponse(outcome="output_limit", exit_code=None, stdout="", stderr=""),
            "more output than the limit",
        ),
        (
            ExecResponse(outcome="sandbox_destroyed", exit_code=None, stdout="", stderr=""),
            "sandbox was destroyed",
        ),
        (
            ExecResponse(outcome="completed", exit_code=0, stdout="not json", stderr="warn: x"),
            "not a JSON document. (stderr: warn: x)",
        ),
        (
            ExecResponse(outcome="completed", exit_code=137, stdout="", stderr="Killed"),
            "exited with code 137 and no error report. (stderr: Killed)",
        ),
        (
            ExecResponse(outcome="completed", exit_code=0, stdout="x" * (600 * 1024), stderr=""),
            "larger than",
        ),
    ],
)
async def test_unusable_runs_fail_the_revision_with_a_clear_line(db, response, fragment):
    runner = ExtractionRunner()
    runner.listing = response
    revision = await _failed_extraction(db, runner)
    assert fragment in revision.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tools", "fragment"),
    [
        ([], "defines no tools"),
        ([_tool("Bad Name")], "tool 'Bad Name': name:"),
        ([_tool("exec")], "built-in tool name"),
        ([_tool("a"), _tool("a")], "tool 'a': name: is used by another tool"),
        ([_tool("a", description="")], "tool 'a': description: must not be empty"),
        ([_tool("a", read_only=True, destructive=True)], "tool 'a': read_only:"),
        (
            [_tool("a", input_schema=_schema(q={"type": "array"}))],
            "tool 'a': input_schema.properties.q:",
        ),
        ([_tool(f"t{i}") for i in range(51)], "at most 50"),
    ],
)
async def test_a_tool_that_breaks_a_rule_fails_the_revision_naming_it(db, tools, fragment):
    runner = ExtractionRunner(tools)
    revision = await _failed_extraction(db, runner)
    assert fragment in revision.error


@pytest.mark.asyncio
async def test_author_text_in_an_error_is_clipped_to_one_line(db):
    runner = ExtractionRunner()
    runner.listing = ExecResponse(
        outcome="completed",
        exit_code=1,
        stdout=json.dumps({"runtime": "python", "context_api": 1, "error": "bad\n" + "y" * 5000}),
        stderr="",
    )
    revision = await _failed_extraction(db, runner)
    assert revision.error.startswith("bad yyy") and revision.error.endswith("…")


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["write", "exec", "create"])
async def test_a_runner_failure_fails_the_revision_and_still_deletes_the_sandbox(db, step):
    runner = ExtractionRunner()
    boom = SandboxRunnerRequestError(500, "the runner broke")
    if step == "write":
        runner.write_error = boom
    elif step == "exec":
        runner.exec_error = boom
    else:
        runner.create_error = boom
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed" and "runner broke" in revision.error
    assert runner.deleted == ([] if step == "create" else ["b" * 64])


@pytest.mark.asyncio
async def test_a_failed_image_build_fails_the_revision_without_a_sandbox(db):
    runner = ExtractionRunner()
    runner.outcome = "failed"
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed" and revision.error.startswith("The image build failed")
    assert runner.created == []
    assert (await svc.get_service(created.id)).image_status == "failed"
    # The build that failed AFTER the revision was queued answers it; the
    # image is not built a second time inline, and the error names that build.
    assert len(runner.builds) == 1
    [build] = await svc.list_builds(created.id)
    assert f"(build {build.id})" in revision.error


@pytest.mark.asyncio
async def test_a_build_that_failed_before_the_revision_was_queued_is_rebuilt_once(db):
    """m6's other half: a failure from BEFORE the revision (an admin fixed the
    cause since) is not an answer to it; the extraction rebuilds once."""
    runner = ExtractionRunner()
    runner.outcome = "failed"
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await _drain(runner)
    assert len(runner.builds) == 1
    runner.outcome = "succeeded"
    await svc.request_revision(admin, created.id)
    await _drain(runner)
    revisions = await _revisions(db, created.id)
    assert [r.status for r in revisions] == ["failed", "succeeded"]
    assert len(runner.builds) == 2


@pytest.mark.asyncio
async def test_a_missing_image_is_rebuilt_once_through_start_sandbox(db):
    from backend.sandbox_runner.client import SandboxImageMissingClientError

    runner = ExtractionRunner()
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    real_create = runner.create_sandbox
    calls = 0

    async def flaky(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SandboxImageMissingClientError("image_missing")
        return await real_create(request)

    runner.create_sandbox = flaky
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded" and len(runner.builds) == 2


@pytest.mark.asyncio
async def test_a_cancelled_worker_records_its_revision_failed_and_deletes_the_sandbox(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    await orchestrator.run_once(lambda *_: runner)  # the build
    runner.exec_gate = asyncio.Event()  # list mode never returns
    claimed = await service_revisions.claim_next_revision()
    assert claimed is not None
    task = asyncio.create_task(orchestrator.run_extraction(claimed, lambda *_: runner))
    while not runner.execs:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [revision] = await _revisions(db, created.id)
    assert revision.status == "failed" and revision.error == orchestrator.STOPPED_ERROR
    assert runner.deleted == ["b" * 64]


# --- claim, heartbeat, stale, superseded ----------------------------------------------------------


@pytest.mark.asyncio
async def test_claiming_takes_the_oldest_queued_revision_once(db):
    admin = await _admin(db)
    a = await svc.create_service(admin, _create())
    b = await svc.create_service(admin, _create())
    first = await service_revisions.claim_next_revision()
    second = await service_revisions.claim_next_revision()
    assert {first.service_id, second.service_id} == {a.id, b.id}
    assert first.service_id == a.id  # oldest first
    assert await service_revisions.claim_next_revision() is None
    assert first.environment_id == a.id and first.image_hash == a.image_hash
    assert first.source == _PY_SOURCE and first.runtime == "python"
    for row in await _revisions(db, a.id):
        assert row.status == "running" and row.heartbeat_at is not None


@pytest.mark.asyncio
async def test_two_orchestrators_never_claim_the_same_revision(session_factory, monkeypatch):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    created = await svc.create_service(actor, _create())
    try:
        results = await asyncio.gather(*(service_revisions.claim_next_revision() for _ in range(4)))
        assert len([r for r in results if r is not None]) == 1
    finally:
        await svc.delete_service(actor, created.id)


@pytest.mark.asyncio
async def test_the_heartbeat_is_stamped_while_running(db):
    admin = await _admin(db)
    await svc.create_service(admin, _create())
    claimed = await service_revisions.claim_next_revision()
    row = (await _revisions(db, claimed.service_id))[0]
    before = row.heartbeat_at
    await asyncio.sleep(0.02)
    await service_revisions.heartbeat_revision(claimed.id)
    await db.refresh(row)
    assert row.heartbeat_at > before


@pytest.mark.asyncio
async def test_a_running_revision_whose_heartbeat_stopped_is_failed_not_requeued(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await orchestrator.run_once(lambda *_: ExtractionRunner())  # the build only
    claimed = await service_revisions.claim_next_revision()
    await db.execute(
        text(
            "UPDATE service_revisions "
            "SET heartbeat_at = clock_timestamp() - make_interval(secs => :s)"
        ),
        {"s": ORCHESTRATOR_JOB_STALE_SECONDS + 1},
    )
    assert await orchestrator.run_once(lambda *_: ExtractionRunner()) is False
    [row] = await _revisions(db, created.id)
    assert row.status == "failed" and row.error == service_revisions.STALE_ERROR
    assert row.finished_at is not None
    # The worker that was still running it cannot overwrite the failure.
    assert await service_revisions.finish_revision(claimed.id, tools=[_tool()], error=None) is False
    await db.refresh(row)
    assert row.status == "failed" and row.tools is None
    # A fresh heartbeat is left alone.
    await svc.update_service(admin, created.id, ServicePatch(source="# x\n"))
    live = await service_revisions.claim_next_revision()
    assert await service_revisions.fail_stale_revisions() == []
    assert live is not None


@pytest.mark.asyncio
async def test_a_revision_of_a_replaced_definition_is_failed_as_superseded_when_claimed(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await svc.update_service(admin, created.id, ServicePatch(source="# two\n"))
    await svc.update_service(admin, created.id, ServicePatch(packages=["jq"]))
    current = await svc.get_service(created.id)

    claimed = await service_revisions.claim_next_revision()
    assert claimed.source_hash == current.source_hash and claimed.image_hash == current.image_hash
    old = [r for r in await _revisions(db, created.id) if r.id != claimed.id]
    assert len(old) == 2
    assert all(r.status == "failed" and r.error == service_revisions.SUPERSEDED_ERROR for r in old)
    assert all(r.finished_at is not None for r in old)


@pytest.mark.asyncio
async def test_finishing_prunes_to_the_kept_revisions(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    await _drain(runner)
    for i in range(SERVICE_REVISIONS_KEPT + 3):
        await svc.update_service(admin, created.id, ServicePatch(source=f"# {i}\n"))
        await _drain(runner)
    rows = await _revisions(db, created.id)
    assert len(rows) <= SERVICE_REVISIONS_KEPT + 1
    assert (await svc.get_service(created.id)).tools


# --- reconcile --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_queues_a_revision_for_a_service_that_has_none(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await db.execute(text("DELETE FROM service_revisions"))
    assert await service_revisions.reconcile_revisions() == [
        (await _revisions(db, created.id))[0].id
    ]
    [row] = await _revisions(db, created.id)
    assert row.status == "queued" and row.requested_by is None
    assert (row.source_hash, row.image_hash) == (created.source_hash, created.image_hash)
    # Idempotent: the open revision counts.
    assert await service_revisions.reconcile_revisions() == []
    assert len(await _revisions(db, created.id)) == 1


@pytest.mark.asyncio
async def test_reconcile_heals_an_image_hash_only_change(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner([_tool("kept")])
    await _drain(runner)
    # A shim bump changes the image hash and nothing in the definition: simulate
    # it by freezing the existing revision at an older image hash.
    await db.execute(text("UPDATE service_revisions SET image_hash = :h"), {"h": "c" * 64})
    assert (await svc.get_service(created.id)).using_previous_revision is True
    [queued] = await service_revisions.reconcile_revisions()
    await _drain(runner)
    fresh = await svc.get_service(created.id)
    assert fresh.using_previous_revision is False and fresh.draft_revision.id == queued
    assert [t.name for t in fresh.tools] == ["kept"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "succeeded", "running", "queued"])
async def test_reconcile_never_queues_again_when_a_revision_of_any_status_exists(db, status):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    now = datetime.now(UTC)
    await db.execute(
        text(
            "UPDATE service_revisions SET status = :s, error = :e, tools = :t, "
            "started_at = :n, heartbeat_at = :n, finished_at = :f"
        ),
        {
            "s": status,
            "e": "boom" if status == "failed" else None,
            "t": json.dumps([_tool()]) if status == "succeeded" else None,
            "n": now,
            "f": now if status in ("failed", "succeeded") else None,
        },
    )
    assert await service_revisions.reconcile_revisions() == []
    assert len(await _revisions(db, created.id)) == 1


@pytest.mark.asyncio
async def test_reconcile_skips_a_service_being_saved_so_a_save_never_gets_a_duplicate(
    session_factory, monkeypatch
):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    created = await svc.create_service(actor, _create())
    try:
        async with session_factory() as s:
            await s.execute(
                text("DELETE FROM service_revisions WHERE service_id = :i"), {"i": created.id}
            )
            await s.commit()
        # A save holds the service row; the reconcile passes it by.
        async with session_factory() as holder:
            await holder.execute(select(Service).where(Service.id == created.id).with_for_update())
            assert await service_revisions.reconcile_revisions() == []
            await holder.rollback()
        assert len(await service_revisions.reconcile_revisions()) == 1
        # Two concurrent passes queue the one revision, not two.
        async with session_factory() as s:
            await s.execute(
                text("DELETE FROM service_revisions WHERE service_id = :i"), {"i": created.id}
            )
            await s.commit()
        await asyncio.gather(
            service_revisions.reconcile_revisions(), service_revisions.reconcile_revisions()
        )
        async with session_factory() as s:
            count = await s.scalar(
                select(func.count())
                .select_from(ServiceRevision)
                .where(ServiceRevision.service_id == created.id)
            )
        assert count == 1
    finally:
        await svc.delete_service(actor, created.id)


@pytest.mark.asyncio
async def test_the_loop_reconciles_revisions_at_start_and_runs_them(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner([_tool("from_loop")])
    await _drain(runner)
    await db.execute(text("DELETE FROM service_revisions"))
    loop_task = asyncio.create_task(
        orchestrator.run_orchestrator_loop(
            poll_interval=0.01,
            reconcile_interval=3600,
            session_reconcile_interval=3600,
            revision_reconcile_interval=3600,
            client_factory=lambda *_: runner,
        )
    )
    try:
        for _ in range(200):
            await asyncio.sleep(0.02)
            rows = await _revisions(db, created.id)
            if rows and rows[0].status == "succeeded":
                break
        assert len(rows) == 1 and rows[0].status == "succeeded"
        assert rows[0].requested_by is None
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task


# --- re-extract and the build read routes -------------------------------------------------------


@pytest.mark.asyncio
async def test_re_extract_queues_a_fresh_revision_dedupes_and_is_audited(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner()
    runner.listing = ExecResponse(outcome="timeout", exit_code=None, stdout="", stderr="")
    await _drain(runner)
    assert (await svc.get_service(created.id)).latest_revision.status == "failed"

    first = await svc.request_revision(admin, created.id)
    assert first.status == "queued" and first.requested_by == admin.id
    assert (first.source_hash, first.image_hash) == (created.source_hash, created.image_hash)
    again = await svc.request_revision(admin, created.id)
    assert again.id == first.id  # the open one
    assert len(await _revisions(db, created.id)) == 2

    runner.listing = None
    await _drain(runner)
    assert (await svc.get_service(created.id)).tools

    rows = audit.rows(AdminActionType.SERVICE_REVISION_REQUESTED)
    assert len(rows) == 2 and rows[0].admin_user_id == admin.id
    assert rows[0].confirmed_payload == {
        "service_id": str(created.id),
        "revision_id": str(first.id),
        "source_hash": created.source_hash,
        "image_hash": created.image_hash,
    }
    assert rows[0].tables_written == ["service_revisions"]
    with pytest.raises(NotFoundError):
        await svc.request_revision(admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_re_extract_of_a_succeeded_pair_runs_again(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = ExtractionRunner([_tool("a_tool")])
    await _drain(runner)
    await svc.request_revision(admin, created.id)
    await _drain(runner)
    rows = await _revisions(db, created.id)
    assert [r.status for r in rows] == ["succeeded", "succeeded"] and len(runner.created) == 2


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


@pytest.mark.asyncio
async def test_the_routes_re_extract_and_read_builds(db, monkeypatch):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    admin_user = await make_user(db, is_admin=True)
    plain = await make_user(db)
    async with _client(_app(admin_user)) as client:
        created = (
            await client.post(_BASE, json={"display_name": "Docs", "runtime": "python"})
        ).json()
        sid = created["id"]
        other = (await client.post(_BASE, json={"display_name": "Other", "runtime": "node"})).json()
        runner = ExtractionRunner()
        runner.outcome = "failed"
        await _drain(runner)

        builds_list = await client.get(f"{_BASE}/{sid}/builds")
        assert builds_list.status_code == 200
        # The one failed build job answers the revision queued before it.
        assert len(builds_list.json()) == 1
        summary = builds_list.json()[0]  # newest first
        assert summary["service_id"] == sid and summary["status"] == "failed"
        assert "log_tail" not in summary and summary["finished_at"] and summary["started_at"]
        one = await client.get(f"{_BASE}/{sid}/builds/{summary['id']}")
        assert one.status_code == 200
        body = one.json()
        assert body["log_tail"] == "E: no such package\n" and body["error"] == "Docker: x"
        assert body["image"].startswith(f"collhive-env/{sid}:") and body["service_id"] == sid
        assert body["created_at"] and body["finished_at"]
        # Another service's build, an unknown build and an unknown service are 404s.
        other_build = (await client.get(f"{_BASE}/{other['id']}/builds")).json()[0]["id"]
        assert (await client.get(f"{_BASE}/{sid}/builds/{other_build}")).status_code == 404
        assert (await client.get(f"{_BASE}/{sid}/builds/{uuid.uuid4()}")).status_code == 404
        assert (await client.get(f"{_BASE}/{uuid.uuid4()}/builds")).status_code == 404
        assert (
            await client.get(f"{_BASE}/{uuid.uuid4()}/builds/{uuid.uuid4()}")
        ).status_code == 404

        # Re-extract: 202, the open revision again, 404 for an unknown service.
        accepted = await client.post(f"{_BASE}/{sid}/revisions")
        assert accepted.status_code == 202
        assert accepted.json()["status"] == "queued" and accepted.json()["service_id"] == sid
        assert accepted.json()["requested_by"] == str(admin_user.id)
        again = await client.post(f"{_BASE}/{sid}/revisions")
        assert again.json()["id"] == accepted.json()["id"]
        assert (await client.post(f"{_BASE}/{uuid.uuid4()}/revisions")).status_code == 404

    async with _client(_app(plain, admin=False)) as client:
        assert (await client.post(f"{_BASE}/{sid}/revisions")).status_code == 403
        assert (await client.get(f"{_BASE}/{sid}/builds")).status_code == 403
        assert (await client.get(f"{_BASE}/{sid}/builds/{uuid.uuid4()}")).status_code == 403

    # The environments API does not see a service's builds (and vice versa).
    async with _client(_app(admin_user)) as client:
        assert (
            await client.get(f"/api/admin/tools/environments/{sid}/builds/{summary['id']}")
        ).status_code == 404


@pytest.mark.asyncio
async def test_a_build_stopped_by_a_worker_shutdown_does_not_fail_the_waiting_revision(db):
    """m6-a: a build the worker's shutdown stopped says nothing about the
    image; the queued revision builds it again and succeeds."""
    runner = ExtractionRunner()
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    claimed = await builds.claim_next_build()
    assert claimed is not None
    await builds.finish_build(
        claimed.id,
        succeeded=False,
        log_tail=None,
        error=orchestrator.STOPPED_ERROR,
        interrupted=True,
    )
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded", revision.error
    assert len(runner.builds) == 1


@pytest.mark.asyncio
async def test_a_stale_build_does_not_fail_the_waiting_revision(db):
    runner = ExtractionRunner()
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    claimed = await builds.claim_next_build()
    assert claimed is not None
    await db.execute(
        text("UPDATE environment_builds SET heartbeat_at = now() - interval '1 day' WHERE id = :i"),
        {"i": claimed.id},
    )
    await db.commit()
    assert await builds.fail_stale_builds() == [claimed.id]
    await _drain(runner)
    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded", revision.error


@pytest.mark.asyncio
async def test_extraction_writes_the_frozen_helper_files_with_their_modes(db):
    admin = await _admin(db)
    created = await svc.create_service(
        admin,
        _create(
            helper_files=[
                {"path": "lib/util.py", "content": "X = 1\n", "executable": False},
                {"path": "bin/run.sh", "content": "echo hi\n", "executable": True},
            ]
        ),
    )
    runner = ExtractionRunner()
    await _drain(runner)

    [revision] = await _revisions(db, created.id)
    assert revision.status == "succeeded"
    assert runner.files["/work/lib/util.py"] == b"X = 1\n"
    assert runner.files["/work/bin/run.sh"] == b"echo hi\n"
    # Read-only for the code that lists the tools: 0o444, or 0o555 when executable.
    assert runner.modes["/work/lib/util.py"] == 0o444
    assert runner.modes["/work/bin/run.sh"] == 0o555
    # After the entry file, never before it.
    assert list(runner.files)[0] == "/work/service.py"
