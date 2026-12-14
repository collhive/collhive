"""Environment builds and test runs against a REAL Docker daemon.

End to end, nothing faked: an environment row in Postgres, the real
orchestrator loop (`backend.orchestrator.run_once`), the real runner client
over an ASGI transport into the REAL runner app, whose `SandboxService`
holds a real Docker connection. Builds need network for apt (the pull of
the base image is skipped when it is already on the host).

Covered: a tiny environment (the base plus `jq`) builds to `ready`, its
image tagged `collhive-env/<id>:<hash>` and labelled `collhive.managed`; a base
image declaring a `VOLUME` (a throwaway image built here FROM the base) is
refused; the test button runs green on that environment (building it
inline), then red once a tool's program is broken (no rebuild: tools are
not in the image), and leaves no sandbox behind either way; a deleted
environment's images are removed by their labels, never another image.
Every image
this module creates is removed at the end (only `collhive-env/<test
environment>` tags and the throwaway base); every sandbox is removed by the
run itself, which the tests assert.

Skips cleanly — the whole module, one reason — when no Docker daemon is
reachable or the base image is absent and cannot be pulled.
"""

from __future__ import annotations

import asyncio
import io
import os
import tarfile
import uuid
from collections.abc import AsyncIterator

import aiodocker
import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.services.execution_environments as svc
from backend import orchestrator
from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_IMAGE_REPOSITORY,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_IMAGE_HASH,
    ENVIRONMENT_LABEL_MANAGED,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    EnvironmentBuildStatus,
)
from backend.db.models.environments import EnvironmentBuild, EnvironmentTest
from backend.environments.image import image_tag
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import SandboxRunnerClient
from backend.sandbox_runner.config import (
    resolve_docker_host,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
)
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_tests as tests_svc
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "jobs-docker-test-token"


async def _prepare() -> str | None:
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        docker = handle.client()
        try:
            await docker.images.inspect(DEFAULT_ENVIRONMENT_BASE_IMAGE)
        except DockerError:
            try:
                await docker.images.pull(DEFAULT_ENVIRONMENT_BASE_IMAGE)
            except DockerError as exc:
                return f"base image {DEFAULT_ENVIRONMENT_BASE_IMAGE} unavailable: {exc}"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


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
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def runner() -> AsyncIterator[SandboxRunnerClient]:
    """The real runner app on a real daemon, reached by the real client."""
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime=resolve_environment_runtime(),
        max_output_bytes=resolve_exec_max_output_bytes(),
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    app = create_runner_app(token=TOKEN, service=service)
    try:
        yield SandboxRunnerClient(
            "http://sandbox-runner:8100", TOKEN, transport=httpx2.ASGITransport(app=app)
        )
    finally:
        await service.aclose()


@pytest_asyncio.fixture
async def cleanup(docker) -> AsyncIterator[list[str]]:
    """Environment ids (and throwaway refs) whose images are removed at the end.
    Only `collhive-env/<id>:*` tags of those ids, and the refs listed."""
    owned: list[str] = []
    try:
        yield owned
    finally:
        for item in owned:
            refs = (
                [
                    tag
                    for image in await docker.images.list(
                        filters={"reference": [f"{ENVIRONMENT_IMAGE_REPOSITORY}/{item}"]}
                    )
                    for tag in image.get("RepoTags") or []
                ]
                if ":" not in item
                else [item]
            )
            for ref in refs:
                try:
                    await docker.images.delete(ref, force=True)
                except DockerError:
                    pass


async def _run_jobs(client: SandboxRunnerClient) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: client):
        ran += 1
    return ran


def _create(**overrides) -> ExecutionEnvironmentCreate:
    values = {
        "display_name": f"Real daemon {uuid.uuid4().hex[:6]}",
        "packages": ["jq"],
        "tools": [EnvironmentToolSpec(name="jq_version", argv_template=["jq", "--version"])],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


@pytest.mark.asyncio
async def test_a_tiny_environment_builds_to_ready(db, runner, docker, cleanup):
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_execution_environment(admin, _create())
    cleanup.append(str(created.id))

    assert await _run_jobs(runner) == 1
    got = await svc.get_execution_environment(created.id)
    build = (
        await db.execute(
            select(EnvironmentBuild).where(EnvironmentBuild.environment_id == created.id)
        )
    ).scalar_one()
    await db.refresh(build)
    assert got.image_status == "ready", (build.error, build.log_tail)
    assert build.status == EnvironmentBuildStatus.SUCCEEDED
    assert "jq" in build.log_tail

    image = await docker.images.inspect(image_tag(str(created.id), created.image_hash))
    assert image["Id"] == build.image_id
    labels = image["Config"]["Labels"]
    assert labels[ENVIRONMENT_LABEL_MANAGED] == "true"
    assert labels[ENVIRONMENT_LABEL_IMAGE_HASH] == created.image_hash
    assert not image["Config"].get("Volumes")


@pytest.mark.asyncio
async def test_a_base_image_with_a_volume_is_refused(db, runner, docker, cleanup):
    """A throwaway base FROM the default base plus a VOLUME line."""
    volume_base = f"collhive-test-volume:{uuid.uuid4().hex[:12]}"
    cleanup.append(volume_base)
    context = io.BytesIO()
    dockerfile = f"FROM {DEFAULT_ENVIRONMENT_BASE_IMAGE}\nVOLUME /data\n".encode()
    with tarfile.open(fileobj=context, mode="w") as archive:
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(dockerfile)
        archive.addfile(info, io.BytesIO(dockerfile))
    context.seek(0)
    await docker.images.build(fileobj=context, encoding="identity", tag=volume_base)

    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_execution_environment(
        admin, _create(base_image=volume_base, packages=[])
    )
    cleanup.append(str(created.id))
    await _run_jobs(runner)

    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "failed"
    build = (
        await db.execute(
            select(EnvironmentBuild).where(EnvironmentBuild.environment_id == created.id)
        )
    ).scalar_one()
    await db.refresh(build)
    assert "declares VOLUME /data: refused" in build.error
    with pytest.raises(DockerError) as missing:
        await docker.images.inspect(image_tag(str(created.id), created.image_hash))
    assert missing.value.status == 404  # nothing was built or tagged


async def _sandboxes_of(docker: aiodocker.Docker, environment_id) -> list:
    return await docker.containers.list(
        all=True,
        filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={environment_id}"]},
    )


async def _latest_run(db: AsyncSession, environment_id) -> EnvironmentTest:
    run = (
        await db.execute(
            select(EnvironmentTest)
            .where(EnvironmentTest.environment_id == environment_id)
            .order_by(EnvironmentTest.created_at.desc())
            .limit(1)
        )
    ).scalar_one()
    await db.refresh(run)
    return run


@pytest.mark.asyncio
async def test_the_test_button_runs_green_then_red_on_a_broken_tool(db, runner, docker, cleanup):
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_execution_environment(admin, _create(exec_tool_enabled=True))
    cleanup.append(str(created.id))
    # Drop the save's queued build so the run has to build the image itself.
    await db.execute(
        EnvironmentBuild.__table__.delete().where(EnvironmentBuild.environment_id == created.id)
    )

    await tests_svc.request_test(admin, created.id)
    assert await _run_jobs(runner) == 1
    green = await _latest_run(db, created.id)
    assert green.status == "passed", (green.error, green.results)
    assert [(r["check"], r["name"], r["ok"]) for r in green.results] == [
        ("build", "image", True),
        ("sandbox", "sandbox", True),
        ("tool", "jq_version", True),
        ("exec", "exec", True),
        ("files", "write_file/read_file", True),
    ]
    assert green.results[2]["detail"] == "/usr/bin/jq"
    assert await _sandboxes_of(docker, created.id) == []
    got = await svc.get_execution_environment(created.id)
    assert (got.image_status, got.test_status) == ("ready", "passed")

    broken = await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(
            tools=[EnvironmentToolSpec(name="jq_version", argv_template=["jqq", "--version"])]
        ),
    )
    assert (broken.image_status, broken.test_status) == ("ready", "stale")

    await tests_svc.request_test(admin, created.id)
    assert await _run_jobs(runner) == 1  # the test only: no rebuild
    red = await _latest_run(db, created.id)
    assert red.status == "failed"
    assert red.error == "1 of 5 checks failed: jq_version"
    tool = next(r for r in red.results if r["name"] == "jq_version")
    assert tool == {
        "check": "tool",
        "name": "jq_version",
        "ok": False,
        "detail": "jqq: no executable file by that name in the image "
        "(a tool runs without a shell, so a shell builtin or keyword cannot run)",
    }
    assert await _sandboxes_of(docker, created.id) == []
    assert (await svc.get_execution_environment(created.id)).test_status == "failed"


async def _throwaway_base(docker: aiodocker.Docker, dockerfile: str, cleanup: list[str]) -> str:
    ref = f"collhive-test-base:{uuid.uuid4().hex[:12]}"
    cleanup.append(ref)
    context = io.BytesIO()
    data = dockerfile.encode()
    with tarfile.open(fileobj=context, mode="w") as archive:
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    context.seek(0)
    await docker.images.build(fileobj=context, encoding="identity", tag=ref)
    return ref


async def _stoppable_build(docker, cleanup, dockerfile_tail: str):
    from backend.environments.image import image_hash
    from backend.sandbox_runner.schemas import BuildImageRequest

    slow = await _throwaway_base(
        docker, f"FROM {DEFAULT_ENVIRONMENT_BASE_IMAGE}\n{dockerfile_tail}\n", cleanup
    )
    environment_id = f"m1-{uuid.uuid4().hex[:8]}"
    cleanup.append(environment_id)
    return BuildImageRequest(
        environment_id=environment_id,
        image_hash=image_hash(slow, []),
        base_image=slow,
        packages=[],
    )


async def _step_containers(docker, marker: str) -> list:
    """This build's own step containers — the ones whose command carries
    *marker* — never every container on the host: other agents' sandboxes
    on a shared daemon come and go meanwhile."""
    return [
        c
        for c in await docker.containers.list(all=True)
        if marker in str(c._container.get("Command", ""))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["timeout", "cancel"])
async def test_a_stopped_build_is_stopped_on_the_daemon(docker, cleanup, stop):
    """And, since the step-container backstop was removed the step-container
    backstop, THE guard of the only stop mechanism: closing the build's
    response. A timed-out or cancelled build leaves no step container
    running and tags nothing once the step would have finished.

    The step container is found by a marker unique to this run in its RUN
    line (a positive control checks the marker is seen while the step
    runs), so a foreign container started meanwhile cannot fail the test."""
    from backend.sandbox_runner.images import build_image

    marker = f"collhive-stop-{uuid.uuid4().hex}"
    request = await _stoppable_build(docker, cleanup, f"ONBUILD RUN sleep 12 && echo {marker}")
    seen_running: list[int] = []

    async def watch() -> None:
        for _ in range(40):
            await asyncio.sleep(0.1)
            if await _step_containers(docker, marker):
                seen_running.append(1)
                return

    watcher = asyncio.create_task(watch())
    if stop == "timeout":
        result = await build_image(docker, request, timeout=3)
        assert result.outcome == "failed" and "stopped" in result.error
    else:
        task = asyncio.create_task(build_image(docker, request))
        await asyncio.sleep(3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await watcher
    assert seen_running, "the marker never matched the running step: the check would be vacuous"

    await asyncio.sleep(2)
    assert await _step_containers(docker, marker) == [], "the build's step container is still there"
    await asyncio.sleep(14)  # past the step's own end
    assert await _step_containers(docker, marker) == []
    with pytest.raises(DockerError) as missing:
        await docker.images.inspect(image_tag(request.environment_id, request.image_hash))
    assert missing.value.status == 404, "the stopped build still tagged its image"


@pytest.mark.asyncio
async def test_a_build_log_naming_another_container_never_removes_it(docker, cleanup):
    """A build step prints a fake `---> Running in <id>`
    naming an unrelated container; stopping the build must leave it alone."""
    from backend.sandbox_runner.images import build_image

    victim = await docker.containers.create_or_replace(
        name=f"collhive-test-victim-{uuid.uuid4().hex[:8]}",
        config={"Image": DEFAULT_ENVIRONMENT_BASE_IMAGE, "Cmd": ["sleep", "120"]},
    )
    try:
        await victim.start()
        request = await _stoppable_build(
            docker,
            cleanup,
            f"ONBUILD RUN echo ' ---> Running in {victim.id[:12]}' && sleep 12",
        )
        result = await build_image(docker, request, timeout=3)
        assert result.outcome == "failed"
        state = (await docker.containers.container(victim.id).show())["State"]
        assert state["Running"] is True
    finally:
        await victim.delete(force=True)


@pytest.mark.asyncio
async def test_a_pruned_image_is_rebuilt_by_the_next_test(db, runner, docker, cleanup):
    """On the real daemon: the image of a `ready` environment
    disappears from the host (as the runner's unused-image prune does). The
    reconcile pass makes image_status truthful; a test run marks it gone,
    rebuilds, and passes. Also: a tool whose program is a shell builtin
    fails its check on the real `sh`."""
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_execution_environment(admin, _create())
    cleanup.append(str(created.id))
    tag = image_tag(str(created.id), created.image_hash)
    assert await _run_jobs(runner) == 1
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"

    # Gone without the test run noticing first: the reconcile pass sees it.
    await docker.images.delete(tag, force=True)
    assert await orchestrator.reconcile_images(lambda *_: runner, runner_ids=[None]) == [
        created.latest_build.id
    ]
    assert (await svc.get_execution_environment(created.id)).image_status == "none"
    await tests_svc.request_test(admin, created.id)
    await _run_jobs(runner)
    assert (await _latest_run(db, created.id)).status == "passed"
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"

    # Gone again, and this time the test run is the first to find out.
    await docker.images.delete(tag, force=True)
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"  # stale
    await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(
            tools=[
                EnvironmentToolSpec(name="jq_version", argv_template=["jq", "--version"]),
                EnvironmentToolSpec(name="go_home", argv_template=["cd", "/work"]),
            ]
        ),
    )
    await tests_svc.request_test(admin, created.id)
    assert await _run_jobs(runner) == 1  # the test, which rebuilt inline
    run = await _latest_run(db, created.id)
    by_name = {r["name"]: r for r in run.results}
    assert by_name["image"]["ok"] and by_name["jq_version"]["ok"], run.error
    assert by_name["go_home"]["ok"] is False
    assert "shell builtin or keyword" in by_name["go_home"]["detail"]
    assert run.error == "1 of 5 checks failed: go_home"
    await docker.images.inspect(tag)  # rebuilt
    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "ready"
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
    assert [b.image_removed_at is not None for b in builds] == [True, True, False]
    assert await _sandboxes_of(docker, created.id) == []


@pytest.mark.asyncio
async def test_the_program_check_on_the_real_shell(db, runner, docker, cleanup):
    """A program with a real binary passes even when the
    shell also has it as a builtin (dash's `command -v` printed the bare
    name for those); a builtin or keyword with no binary fails, a file given
    by path must be executable, and an executable given by path passes."""
    expected = {
        "printf": True,
        "echo": True,
        "true": True,
        "test": True,
        "[": True,
        "pwd": True,
        "/bin/sh": True,
        "cd": False,
        "if": False,
        "export": False,
        "/etc/passwd": False,
        "/nonexistent/x": False,
    }
    tools = [
        EnvironmentToolSpec(name=f"t{index}", argv_template=[program])
        for index, program in enumerate(expected)
    ]
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_execution_environment(admin, _create(packages=[], tools=tools))
    cleanup.append(str(created.id))
    await tests_svc.request_test(admin, created.id)
    await _run_jobs(runner)
    run = await _latest_run(db, created.id)
    got = {
        program: next(r for r in run.results if r["name"] == f"t{index}")["ok"]
        for index, program in enumerate(expected)
    }
    assert got == expected, run.results
    printf = next(r for r in run.results if r["name"] == "t0")
    assert printf["detail"].endswith("/printf")
    assert await _sandboxes_of(docker, created.id) == []


# --- a deleted environment's images ------------------------------------


async def _labelled_image(
    docker: aiodocker.Docker,
    cleanup: list[str],
    tag: str,
    environment_id: str | None,
    *,
    managed: bool = True,
) -> str:
    """A tiny image (the base plus labels, no RUN: no network) tagged *tag*,
    labelled as *environment_id*'s (unlabelled when None; without
    `collhive.managed` when not *managed*). A nonce label keeps every image
    distinct. Returns its id."""
    labels = {"collhive.test-nonce": uuid.uuid4().hex}
    if environment_id is not None:
        labels[ENVIRONMENT_LABEL_ENVIRONMENT_ID] = environment_id
        if managed:
            labels[ENVIRONMENT_LABEL_MANAGED] = "true"
    cleanup.append(tag)
    label_line = " ".join(f'{key}="{value}"' for key, value in labels.items())
    data = f"FROM {DEFAULT_ENVIRONMENT_BASE_IMAGE}\nLABEL {label_line}\n".encode()
    context = io.BytesIO()
    with tarfile.open(fileobj=context, mode="w") as archive:
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    context.seek(0)
    await docker.images.build(fileobj=context, encoding="identity", tag=tag)
    return (await docker.images.inspect(tag))["Id"]


async def _exists(docker: aiodocker.Docker, ref: str) -> bool:
    try:
        await docker.images.inspect(ref)
    except DockerError as exc:
        if exc.status == 404:
            return False
        raise
    return True


@pytest.mark.asyncio
async def test_removing_a_deleted_environments_images_on_the_real_daemon(runner, docker, cleanup):
    env_a, env_b = str(uuid.uuid4()), str(uuid.uuid4())
    cleanup.extend([env_a, env_b])
    repo_a = f"{ENVIRONMENT_IMAGE_REPOSITORY}/{env_a}"
    repo_b = f"{ENVIRONMENT_IMAGE_REPOSITORY}/{env_b}"
    unused = await _labelled_image(docker, cleanup, f"{repo_a}:1111", env_a)
    held_tag = f"{repo_a}:2222"
    held = await _labelled_image(docker, cleanup, held_tag, env_a)
    kept = {
        "env B's": f"{repo_b}:1111",
        "env A's tag without the labels": f"{repo_a}:3333",
        "env A's tag labelled as env B's": f"{repo_a}:4444",
        "env A's tag without collhive.managed": f"{repo_a}:5555",
        "env A's labels under another name": f"collhive-test-base:{uuid.uuid4().hex[:12]}",
    }
    await _labelled_image(docker, cleanup, kept["env B's"], env_b)
    await _labelled_image(docker, cleanup, kept["env A's tag without the labels"], None)
    await _labelled_image(docker, cleanup, kept["env A's tag labelled as env B's"], env_b)
    await _labelled_image(
        docker, cleanup, kept["env A's tag without collhive.managed"], env_a, managed=False
    )
    # An image of env A that another name also holds: untagged, not removed.
    shared_tag = f"{repo_a}:6666"
    shared = await _labelled_image(docker, cleanup, shared_tag, env_a)
    other_name = f"collhive-test-base:{uuid.uuid4().hex[:12]}"
    cleanup.append(other_name)
    await docker.images.tag(shared, other_name.split(":")[0], tag=other_name.split(":")[1])
    await _labelled_image(docker, cleanup, kept["env A's labels under another name"], env_a)
    container = await docker.containers.create(
        config={"Image": held_tag, "Cmd": ["true"], "Labels": {"collhive.test": "813"}}
    )
    try:
        first = await runner.remove_environment_images(uuid.UUID(env_a))
        assert (first.removed, first.in_use) == (1, 1)
        assert not await _exists(docker, unused)
        assert not await _exists(docker, shared_tag)
        assert (await docker.images.inspect(other_name))["Id"] == shared
        assert await _exists(docker, held)  # a container uses it: left for the prune
        for what, ref in kept.items():
            assert await _exists(docker, ref), what
    finally:
        await container.delete(force=True)

    second = await runner.remove_environment_images(uuid.UUID(env_a))
    assert (second.removed, second.in_use) == (1, 0)
    assert not await _exists(docker, held)
    third = await runner.remove_environment_images(uuid.UUID(env_a))
    assert (third.removed, third.in_use) == (0, 0)
    for what, ref in kept.items():
        assert await _exists(docker, ref), what


@pytest.mark.asyncio
async def test_deleting_an_environment_removes_its_images(db, runner, docker, cleanup, monkeypatch):
    """End to end: the service's delete, the real client, the real runner app
    and a real daemon — the environment's image is gone once the delete
    returns."""
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_execution_environment(admin, _create(packages=[]))
    cleanup.append(str(created.id))
    tag = image_tag(str(created.id), created.image_hash)
    await _labelled_image(docker, cleanup, tag, str(created.id))
    use_fake_runner_monkeypatch(monkeypatch, runner)
    await svc.delete_execution_environment(admin, created.id)

    assert not await _exists(docker, tag)
