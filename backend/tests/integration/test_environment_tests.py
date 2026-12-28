"""Environment test runs — the test button: the run
queue (``backend.services.environment_tests``), the orchestrator's test job
(``backend.orchestrator.run_test``) over a fake runner client — build if
needed, a throwaway sandbox, ``command -v`` per tool, the built-ins' smoke,
the sandbox ALWAYS deleted —, the badge and its staleness, the stale rule,
pruning, the REST routes and the Admin Assistant's
``test_environment``.

The runner client is the only fake; a real Docker daemon is covered by
``test_environment_jobs_docker.py``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.execution_environments as svc
from backend import orchestrator
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    ENVIRONMENT_TEST_SANDBOX_IDLE_TTL_SECONDS,
    ENVIRONMENT_TEST_SANDBOX_MAX_LIFETIME_SECONDS,
    ENVIRONMENT_TEST_SMOKE_FILE,
    ENVIRONMENT_TESTS_KEPT,
    ORCHESTRATOR_JOB_STALE_SECONDS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    EnvironmentBuildStatus,
    EnvironmentTestStatus,
)
from backend.db.models.environments import EnvironmentBuild, EnvironmentTest
from backend.db.models.governance import AdminAction
from backend.main import create_app
from backend.sandbox_runner.client import (
    SandboxEgressUnavailableClientError,
    SandboxImageMissingClientError,
    SandboxRunnerRequestError,
)
from backend.sandbox_runner.schemas import CreateSandboxRequest, ExecResponse, SandboxInfo
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_sessions
from backend.services import environment_tests as tests_svc
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_environment_builds import FakeRunner
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/environments"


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


class SandboxRunner(FakeRunner):
    """FakeRunner plus sandboxes: programs on the image's PATH, files in
    memory, and a record of every create / exec / delete."""

    def __init__(self, programs=("jq", "sh")) -> None:
        super().__init__()
        self.programs = set(programs)
        self.created: list[CreateSandboxRequest] = []
        self.execs: list[list[str]] = []
        self.deleted: list[str] = []
        self.files: dict[str, bytes] = {}
        self.create_error: Exception | None = None
        self.create_errors: list[Exception] = []  # raised once each, first
        self.exec_error: Exception | None = None
        self.read_corrupts = False

    async def create_sandbox(self, request: CreateSandboxRequest) -> SandboxInfo:
        self.created.append(request)
        if self.create_errors:
            raise self.create_errors.pop(0)
        if self.create_error is not None:
            raise self.create_error
        return SandboxInfo(
            sandbox_id="a" * 64,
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

    async def exec(self, sandbox_id: str, argv: list[str], timeout: float) -> ExecResponse:
        self.execs.append(argv)
        if self.exec_error is not None:
            raise self.exec_error
        if argv[:3] == ["/bin/sh", "-c", orchestrator._PROGRAM_CHECK]:
            found = argv[4] in self.programs
            return ExecResponse(
                outcome="completed",
                exit_code=0 if found else 1,
                stdout=f"/usr/bin/{argv[4]}\n" if found else "",
                stderr="",
            )
        if argv == ["/bin/sh", "-c", "true"]:
            return ExecResponse(outcome="completed", exit_code=0, stdout="", stderr="")
        raise AssertionError(f"unexpected exec {argv}")

    async def write_file(
        self, sandbox_id: str, path: str, data: bytes, mode: int | None = None
    ) -> None:
        self.files[path] = data

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        data = self.files[path]
        return data + b"x" if self.read_corrupts else data

    async def remove_sandbox(self, sandbox_id: str) -> bool:
        self.deleted.append(sandbox_id)
        return True


def _create(**overrides: Any) -> ExecutionEnvironmentCreate:
    values: dict[str, Any] = {
        "display_name": f"Env {uuid.uuid4().hex[:6]}",
        "packages": ["jq"],
        "tools": [EnvironmentToolSpec(name="jq_version", argv_template=["jq", "--version"])],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _drain(runner) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


async def _tests(db: AsyncSession, environment_id) -> list[EnvironmentTest]:
    result = await db.execute(
        select(EnvironmentTest)
        .where(EnvironmentTest.environment_id == environment_id)
        .order_by(EnvironmentTest.created_at)
    )
    rows = list(result.scalars().all())
    for row in rows:
        await db.refresh(row)
    return rows


async def _tested(db, admin, environment_id, runner) -> EnvironmentTest:
    await tests_svc.request_test(admin, environment_id)
    await _drain(runner)
    return (await _tests(db, environment_id))[-1]


# --- the run ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_green_run_builds_boots_checks_and_deletes_the_sandbox(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    run = await _tested(db, admin, created.id, runner)  # the save's build runs first

    assert run.status == EnvironmentTestStatus.PASSED, (run.error, run.results)
    assert run.error is None
    assert [(r["check"], r["name"], r["ok"]) for r in run.results] == [
        ("build", "image", True),
        ("sandbox", "sandbox", True),
        ("tool", "jq_version", True),
        ("files", "write_file/read_file", True),
    ]
    assert run.results[2]["detail"] == "/usr/bin/jq"
    assert run.image_hash == created.image_hash
    assert run.definition_fingerprint == created.definition_fingerprint
    assert run.build_id == created.latest_build.id
    [sandbox] = runner.created
    assert sandbox.definition_hash == created.image_hash
    # Labelled with this installation's id.
    install = await environment_sessions.install_id()
    assert sandbox.session_id == f"{install.hex}.test-{run.id}"
    assert (sandbox.idle_ttl, sandbox.max_lifetime) == (
        ENVIRONMENT_TEST_SANDBOX_IDLE_TTL_SECONDS,
        ENVIRONMENT_TEST_SANDBOX_MAX_LIFETIME_SECONDS,
    )
    assert runner.execs == [["/bin/sh", "-c", orchestrator._PROGRAM_CHECK, "sh", "jq"]]
    assert set(runner.files) == {ENVIRONMENT_TEST_SMOKE_FILE}
    assert runner.deleted == ["a" * 64]

    got = await svc.get_execution_environment(created.id)
    assert got.test_status == "passed"
    assert got.latest_test.id == run.id


@pytest.mark.asyncio
async def test_a_missing_program_fails_the_run_and_still_deletes_the_sandbox(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin,
        _create(
            tools=[
                EnvironmentToolSpec(name="jq_version", argv_template=["jq", "--version"]),
                EnvironmentToolSpec(name="broken", argv_template=["nosuchprogram", "-x"]),
            ]
        ),
    )
    runner = SandboxRunner()
    run = await _tested(db, admin, created.id, runner)

    assert run.status == EnvironmentTestStatus.FAILED
    by_name = {r["name"]: r for r in run.results}
    assert by_name["jq_version"]["ok"] is True
    assert by_name["broken"] == {
        "check": "tool",
        "name": "broken",
        "ok": False,
        "detail": "nosuchprogram: no executable file by that name in the image "
        "(a tool runs without a shell, so a shell builtin or keyword cannot run)",
    }
    assert run.error == "1 of 5 checks failed: broken"
    assert runner.deleted == ["a" * 64]
    assert (await svc.get_execution_environment(created.id)).test_status == "failed"


@pytest.mark.asyncio
async def test_exec_is_smoked_only_when_enabled(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(exec_tool_enabled=True))
    runner = SandboxRunner()
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.PASSED
    assert ("exec", "exec", True) in [(r["check"], r["name"], r["ok"]) for r in run.results]
    assert ["/bin/sh", "-c", "true"] in runner.execs


@pytest.mark.asyncio
async def test_a_file_round_trip_that_differs_fails(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    runner.read_corrupts = True
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.results[-1]["ok"] is False
    assert "other bytes" in run.results[-1]["detail"]


@pytest.mark.asyncio
async def test_the_sandbox_is_deleted_even_when_a_check_blows_up(db):
    """The always-delete guarantee: an unexpected error mid-checks."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    await _drain(runner)  # the build
    runner.exec_error = RuntimeError("bug in a check")
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.error == orchestrator.UNEXPECTED_ERROR
    assert len(runner.created) == 1
    assert runner.deleted == ["a" * 64]


@pytest.mark.asyncio
async def test_a_sandbox_that_cannot_start_fails_the_run(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    runner.create_error = SandboxRunnerRequestError(409, "No such image")
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.error.startswith("The sandbox could not start:")
    assert "No such image" in run.error
    assert runner.deleted == []  # nothing was created


@pytest.mark.asyncio
@pytest.mark.parametrize("internet_access", [False, True])
async def test_the_test_sandbox_gets_the_environments_internet_access(db, internet_access):
    """`start_sandbox` passes the environment row's
    flag on the sandbox-create request."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin, _create(internet_access=internet_access)
    )
    runner = SandboxRunner()
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.PASSED, (run.error, run.results)
    [sandbox] = runner.created
    assert sandbox.internet_access is internet_access


@pytest.mark.asyncio
async def test_internet_access_without_an_egress_proxy_fails_the_run_clearly(db):
    """The runner's typed refusal reaches the admin as the run's error,
    word for word; nothing was started, so nothing is deleted."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(internet_access=True))
    runner = SandboxRunner()
    message = (
        "Internet access needs the egress proxy: none is configured on this sandbox runner "
        "(set EGRESS_PROXY_CONTAINER and run the egress-proxy service)."
    )
    runner.create_error = SandboxEgressUnavailableClientError(message)
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.error == f"The sandbox could not start: {message}"
    assert runner.deleted == []


@pytest.mark.asyncio
async def test_the_run_builds_the_image_when_it_is_not_ready(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    failing = SandboxRunner()
    failing.outcome = "failed"
    await _drain(failing)  # the save's build fails
    assert (await svc.get_execution_environment(created.id)).image_status == "failed"

    runner = SandboxRunner()
    run = await _tested(db, admin, created.id, runner)  # builds again, inline
    assert run.status == EnvironmentTestStatus.PASSED, run.error
    assert len(runner.builds) == 1
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"
    builds = (
        (
            await db.execute(
                select(EnvironmentBuild).where(EnvironmentBuild.environment_id == created.id)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(b.status for b in builds) == [
        EnvironmentBuildStatus.FAILED,
        EnvironmentBuildStatus.SUCCEEDED,
    ]
    assert run.build_id in {b.id for b in builds if b.status == EnvironmentBuildStatus.SUCCEEDED}


@pytest.mark.asyncio
async def test_a_build_that_fails_inside_the_run_fails_it(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    runner.outcome = "failed"
    await _drain(runner)  # the save's build fails
    run = await _tested(db, admin, created.id, runner)  # tries once more, fails
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.error == "The image build failed: Docker: x"
    assert [r["check"] for r in run.results] == []
    assert runner.created == []


# --- the badge ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_badge_goes_stale_when_the_definition_changes(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    assert created.test_status == "untested"
    runner = SandboxRunner()
    await _tested(db, admin, created.id, runner)
    assert (await svc.get_execution_environment(created.id)).test_status == "passed"

    # Settings the run does not exercise leave it fresh.
    same = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(max_instances=7, display_name="Renamed")
    )
    assert same.test_status == "passed"

    # A tool change (no rebuild: tools are not in the image) makes it stale.
    tool_changed = await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(
            tools=[EnvironmentToolSpec(name="jq_version", argv_template=["jq", "-V"])]
        ),
    )
    assert tool_changed.image_status == "ready"
    assert tool_changed.test_status == "stale"

    await _tested(db, admin, created.id, runner)
    assert (await svc.get_execution_environment(created.id)).test_status == "passed"

    for patch in (
        ExecutionEnvironmentPatch(exec_tool_enabled=True),
        ExecutionEnvironmentPatch(packages=["jq", "curl"]),
    ):
        changed = await svc.update_execution_environment(admin, created.id, patch)
        assert changed.test_status == "stale", patch
        await _tested(db, admin, created.id, runner)
        assert (await svc.get_execution_environment(created.id)).test_status == "passed"


@pytest.mark.asyncio
async def test_one_active_run_per_environment(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    first = await tests_svc.request_test(admin, created.id)
    second = await tests_svc.request_test(admin, created.id)
    assert first.id == second.id and first.status == "queued"
    got = await svc.get_execution_environment(created.id)
    assert got.latest_test.id == first.id and got.test_status == "untested"


# --- the stale rule and pruning ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_running_test_whose_heartbeat_stopped_is_failed(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    await _drain(SandboxRunner())
    now = datetime.now(UTC)
    stale = EnvironmentTest(
        environment_id=created.id,
        status=EnvironmentTestStatus.RUNNING,
        started_at=now,
        heartbeat_at=now - timedelta(seconds=ORCHESTRATOR_JOB_STALE_SECONDS + 1),
    )
    db.add(stale)
    await db.flush()
    assert await orchestrator.run_once(lambda *_: SandboxRunner()) is False
    await db.refresh(stale)
    assert stale.status == EnvironmentTestStatus.FAILED
    assert stale.error == tests_svc.STALE_ERROR
    assert await tests_svc.finish_test(stale.id, checks=[], error=None, build_id=None) is False


@pytest.mark.asyncio
async def test_the_log_keeps_the_last_runs(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    for _ in range(ENVIRONMENT_TESTS_KEPT + 2):
        await _tested(db, admin, created.id, runner)
    rows = await _tests(db, created.id)
    assert len(rows) == ENVIRONMENT_TESTS_KEPT
    listed = await tests_svc.list_tests(created.id)
    assert [t.id for t in listed] == [r.id for r in reversed(rows)]


# --- REST routes, the Admin Assistant and audit ---------------------------------------------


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
async def test_test_routes(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        env = (await client.post(_BASE, json={"display_name": "Test me"})).json()
        eid = env["id"]
        assert env["test_status"] == "untested" and env["latest_test"] is None

        queued = await client.post(f"{_BASE}/{eid}/test")
        assert queued.status_code == 202, queued.text
        run_id = queued.json()["id"]
        assert queued.json()["status"] == "queued" and queued.json()["results"] == []

        await _drain(SandboxRunner())

        listed = await client.get(f"{_BASE}/{eid}/tests")
        assert listed.status_code == 200
        assert [t["id"] for t in listed.json()] == [run_id]
        assert "results" not in listed.json()[0]
        one = await client.get(f"{_BASE}/{eid}/tests/{run_id}")
        assert one.status_code == 200
        assert one.json()["status"] == "passed"
        assert [c["check"] for c in one.json()["results"]] == ["build", "sandbox", "files"]

        env = (await client.get(f"{_BASE}/{eid}")).json()
        assert env["test_status"] == "passed" and env["latest_test"]["id"] == run_id

        other = (await client.post(_BASE, json={"display_name": "Other"})).json()["id"]
        assert (await client.get(f"{_BASE}/{other}/tests/{run_id}")).status_code == 404
        missing = uuid.uuid4()
        assert (await client.post(f"{_BASE}/{missing}/test")).status_code == 404
        assert (await client.get(f"{_BASE}/{missing}/tests")).status_code == 404


@pytest.mark.asyncio
async def test_test_routes_are_admin_only(db):
    user = await make_user(db)
    eid, tid = uuid.uuid4(), uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        for call in (
            client.post(f"{_BASE}/{eid}/test"),
            client.get(f"{_BASE}/{eid}/tests"),
            client.get(f"{_BASE}/{eid}/tests/{tid}"),
        ):
            assert (await call).status_code == 403


@pytest.mark.asyncio
async def test_admin_tool_test_is_confirm_gated_and_audited(session_factory):
    tool = get_admin_tool("test_environment")
    assert tool is not None and tool.mutating is True

    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    created = await svc.create_execution_environment(actor, _create())
    try:
        ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

        async def _decline(_tool, _args):
            return False

        declined = await run_admin_tool(
            tool,
            {"environment_id": str(created.id)},
            actor=actor,
            audit_ctx=ctx,
            confirm_cb=_decline,
        )
        assert declined.status == "declined"
        async with session_factory() as s:
            none = await s.execute(
                select(EnvironmentTest).where(EnvironmentTest.environment_id == created.id)
            )
            assert none.scalars().all() == []

        result = await run_admin_tool(
            tool, {"environment_id": str(created.id)}, actor=actor, audit_ctx=ctx, confirmed=True
        )
        assert result.status == "success", result.error
        assert result.payload.status == "queued"
        await asyncio.gather(*(asyncio.all_tasks() - before))

        async with session_factory() as s:
            [row] = (
                (
                    await s.execute(
                        select(AdminAction).where(
                            AdminAction.admin_user_id == user.id,
                            AdminAction.action_type
                            == AdminActionType.EXECUTION_ENVIRONMENT_TEST_REQUESTED.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert row.confirmed_payload == {
            "environment_id": str(created.id),
            "test_id": str(result.payload.id),
        }
    finally:
        await svc.delete_execution_environment(actor, created.id)
        await asyncio.gather(*(asyncio.all_tasks() - before))


# --- pruned images, shell builtins, program check -------------------------------------------


@pytest.mark.asyncio
async def test_a_pruned_image_is_marked_gone_and_rebuilt_once(db):
    """The runner's prune removed a `ready` image; the run marks it gone,
    rebuilds and passes, and image_status is truthful throughout."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    await _drain(runner)
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"

    runner.create_errors = [SandboxImageMissingClientError("image is not on the Docker host")]
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.PASSED, run.error
    assert len(runner.builds) == 2 and len(runner.created) == 2
    builds = (
        (
            await db.execute(
                select(EnvironmentBuild)
                .where(EnvironmentBuild.environment_id == created.id)
                .order_by(EnvironmentBuild.created_at)
            )
        )
        .scalars()
        .all()
    )
    for row in builds:
        await db.refresh(row)
    assert [b.image_removed_at is not None for b in builds] == [True, False]
    assert run.build_id == builds[1].id
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"


@pytest.mark.asyncio
async def test_an_image_missing_again_after_the_rebuild_fails_the_run(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    await _drain(runner)
    runner.create_error = SandboxImageMissingClientError("gone")
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.error.startswith("The sandbox could not start:")
    assert len(runner.created) == 2  # one rebuild, not a loop


@pytest.mark.asyncio
async def test_a_tool_whose_program_is_a_shell_builtin_fails(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin,
        _create(tools=[EnvironmentToolSpec(name="go_home", argv_template=["cd", "/work"])]),
    )
    run = await _tested(db, admin, created.id, SandboxRunner())
    assert run.status == EnvironmentTestStatus.FAILED
    tool = next(r for r in run.results if r["name"] == "go_home")
    assert tool["ok"] is False and "shell builtin or keyword" in tool["detail"]


@pytest.mark.asyncio
async def test_the_program_check_reads_the_first_token_of_a_template_with_groups(db):
    """argv_template is JSONB items now (tokens and "only
    when" groups); the test job still checks the literal first token, and
    never a group's tokens."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(
        admin,
        _create(
            tools=[
                EnvironmentToolSpec(
                    name="jq_filter",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "raw": {"type": "boolean"},
                            "expr": {"type": "string"},
                        },
                    },
                    argv_template=[
                        "jq",
                        {"when": "raw", "tokens": ["-r"]},
                        {"when": "expr", "tokens": ["sh", "{expr}"]},
                    ],
                )
            ]
        ),
    )
    runner = SandboxRunner(programs=("jq",))
    run = await _tested(db, admin, created.id, runner)
    assert run.status == EnvironmentTestStatus.PASSED, (run.error, run.results)
    assert runner.execs == [["/bin/sh", "-c", orchestrator._PROGRAM_CHECK, "sh", "jq"]]
    tool = next(r for r in run.results if r["name"] == "jq_filter")
    assert tool == {"check": "tool", "name": "jq_filter", "ok": True, "detail": "/usr/bin/jq"}


@pytest.mark.asyncio
async def test_a_cancelled_test_records_itself_failed_and_deletes_its_sandbox(db):
    """The always-delete guarantee under cancellation."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = SandboxRunner()
    await _drain(runner)
    hang = asyncio.Event()

    async def hanging_exec(sandbox_id, argv, timeout):
        await hang.wait()

    runner.exec = hanging_exec
    await tests_svc.request_test(admin, created.id)
    claimed = await tests_svc.claim_next_test()
    task = asyncio.create_task(orchestrator.run_test(claimed, lambda *_: runner))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [run] = await _tests(db, created.id)
    assert run.status == EnvironmentTestStatus.FAILED
    assert run.error == orchestrator.STOPPED_ERROR
    assert runner.deleted == ["a" * 64]
