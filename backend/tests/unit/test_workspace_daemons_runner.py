"""A workspace's daemons in the sandbox runner, without Docker: the container body (and that a
sandbox without daemons is built exactly as before), the reaper's skip range, the wrapper a
daemon runs in, the supervisor's generations and its on-purpose restart, the manager's gates and
news, the runner's disconnect watcher, and - over the emulated daemon with scripted fakes for the
Docker execs - the sandbox's life: create, the first command waiting, a force-stop restarting the
daemons while a timeout leaves them, the admin restart, the adoption after a runner restart.
The real kernel behaviour is `test_workspace_daemons_docker.py`."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field, replace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import (
    ENVIRONMENT_CONTAINER_PIDS_LIMIT,
    ENVIRONMENT_LABEL_DAEMON_PREFIX,
    ENVIRONMENT_LABEL_DAEMON_STDIN,
    ENVIRONMENT_LABEL_DAEMON_UIDS,
    ENVIRONMENT_LABEL_DAEMONS,
    SERVICE_DAEMON_UID_MAX,
    SERVICE_DAEMON_UID_MIN,
    WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE,
    WORKSPACE_DAEMON_WORK_GID,
)
from backend.sandbox_runner.app import cancel_when_disconnected, create_runner_app
from backend.sandbox_runner.docker_backend import (
    ContainerSpec,
    DockerWorkspaceBackend,
    build_container_create_body,
)
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import ServiceDaemon
from backend.sandbox_runner.service_calls import (
    PORT_READY_SCRIPT,
    build_workspace_daemon_argv,
    build_workspace_ready_argv,
)
from backend.sandbox_runner.service_daemons import (
    EXHAUSTED,
    READY,
    STOPPED,
    DaemonManager,
    DaemonNotReadyError,
    DaemonTiming,
    DaemonUidsExhaustedError,
)
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the emulated daemon reads /proc"
)

FAST = DaemonTiming(
    ready_poll=0.01, ready_slow_poll=0.02, backoff_base=0.01, backoff_cap=0.02, stop_grace=0.01
)
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
TOKEN = "workspace-daemons-token"


def _daemon(name="browser", **fields) -> ServiceDaemon:
    return ServiceDaemon.model_validate({"name": name, "command": ["run", name], **fields})


def _spec(daemons: tuple[ServiceDaemon, ...] = (), **overrides) -> ContainerSpec:
    return ContainerSpec(
        image="collhive-env/x:abc",
        environment_id="e",
        session_id="s",
        definition_hash="h",
        runtime="runc",
        idle_ttl=900,
        max_lifetime=3600,
        created_at=1,
        daemon_defs=tuple(d.model_dump_json(exclude_none=True) for d in daemons),
        daemon_uids=tuple(SERVICE_DAEMON_UID_MIN + i for i in range(len(daemons))),
        **overrides,
    )


# --- the container ---------------------------------------------------------------------------


def test_a_sandbox_without_daemons_is_built_exactly_as_before():
    body = build_container_create_body(_spec())
    tmpfs = body["HostConfig"]["Tmpfs"][docker_backend.ENVIRONMENT_WORK_DIR]
    assert tmpfs.endswith("mode=0700") and "gid=65534" in tmpfs
    assert "GroupAdd" not in body["HostConfig"]
    assert not [k for k in body["Labels"] if k.startswith("collhive.daemon")]


def test_a_sandbox_with_daemons_shares_work_through_a_group_and_nothing_else_changes():
    plain = build_container_create_body(_spec())
    body = build_container_create_body(_spec((_daemon(), _daemon("sidecar"))))
    tmpfs = body["HostConfig"]["Tmpfs"][docker_backend.ENVIRONMENT_WORK_DIR]
    assert f"gid={WORKSPACE_DAEMON_WORK_GID}" in tmpfs and tmpfs.endswith("mode=2770")
    assert "uid=65534" in tmpfs  # still the sandbox user's
    assert body["HostConfig"]["GroupAdd"] == [str(WORKSPACE_DAEMON_WORK_GID)]
    # The daemons are counted INSIDE the sandbox's limits: not one of them grows.
    for key in ("Memory", "MemorySwap", "PidsLimit", "NanoCpus", "CapDrop", "SecurityOpt"):
        assert body["HostConfig"][key] == plain["HostConfig"][key]
    assert body["HostConfig"]["PidsLimit"] == ENVIRONMENT_CONTAINER_PIDS_LIMIT
    assert body["Labels"][ENVIRONMENT_LABEL_DAEMONS] == "2"
    assert body["Labels"][ENVIRONMENT_LABEL_DAEMON_UIDS] == (
        f"{SERVICE_DAEMON_UID_MIN},{SERVICE_DAEMON_UID_MIN + 1}"
    )
    stored = json.loads(body["Labels"][f"{ENVIRONMENT_LABEL_DAEMON_PREFIX}1"])
    assert ServiceDaemon.model_validate(stored).name == "sidecar"


def test_a_daemon_that_does_not_fit_its_label_or_a_services_daemons_are_refused():
    with pytest.raises(ValueError, match="too large"):
        build_container_create_body(
            ContainerSpec(**{**_spec().__dict__, "daemon_defs": ("x" * 4000,), "daemon_uids": (1,)})
        )
    with pytest.raises(ValueError, match="exactly one uid"):
        build_container_create_body(ContainerSpec(**{**_spec().__dict__, "daemon_defs": ("{}",)}))
    with pytest.raises(ValueError, match="own"):
        build_container_create_body(
            _spec((_daemon(),), service_max_concurrent_calls=2, service_memory_mib=1024)
        )


class _Container:
    id = "c" * 64

    def __init__(self) -> None:
        self.execs: list[dict] = []

    async def exec(self, cmd, **kwargs):
        self.execs.append({"cmd": cmd, **kwargs})
        raise RuntimeError("stop here")


@pytest.mark.asyncio
async def test_the_reaper_of_a_sandbox_with_daemons_skips_the_daemon_uids_only():
    backend = DockerWorkspaceBackend(None, max_output_bytes=1024, spec=_spec((_daemon(),)))  # type: ignore[arg-type]
    container = _Container()
    assert await backend._reap(container) is False
    env = container.execs[0]["environment"]
    assert env["COLLHIVE_REAP_SKIP_UIDS"] == f"{SERVICE_DAEMON_UID_MIN}-{SERVICE_DAEMON_UID_MAX}"


@pytest.mark.asyncio
async def test_the_reaper_of_a_sandbox_without_daemons_is_told_to_skip_nothing():
    backend = DockerWorkspaceBackend(None, max_output_bytes=1024, spec=_spec())  # type: ignore[arg-type]
    container = _Container()
    assert await backend._reap(container) is False
    assert "COLLHIVE_REAP_SKIP_UIDS" not in container.execs[0]["environment"]


# --- what a daemon runs ----------------------------------------------------------------------


def test_the_wrapper_sets_the_shells_own_limits_a_group_umask_and_a_private_tmpdir():
    argv = build_workspace_daemon_argv(
        ["chromium", "--x"], max_processes=70, memory_mib=300, uid=201000
    )
    assert argv[:2] == ["/bin/sh", "-c"] and argv[3] == "sh" and argv[4:] == ["chromium", "--x"]
    script = argv[2]
    assert script.startswith("{ ulimit -u 70 2>/dev/null || ulimit -p 70; } && ")
    assert f"ulimit -d {300 * 1024} && umask 002 && " in script
    assert 'mkdir -m 0700 -- "$TMPDIR" && exec "$@"' in script
    # No `prlimit`: an environment's image is any image.
    assert "prlimit" not in " ".join(argv)


def test_the_wrapper_really_applies_the_limits_and_runs_the_command():
    argv = build_workspace_daemon_argv(
        [
            "/bin/sh",
            "-c",
            'grep "Max processes" /proc/self/limits; ulimit -d; umask; echo "$TMPDIR"',
        ],
        max_processes=4096,
        memory_mib=512,
        uid=_TEST_UID,
    )
    done = subprocess.run(argv, capture_output=True, text=True, env={})
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0].split()[2:4] == ["4096", "4096"]  # soft and hard
    assert lines[1] == str(512 * 1024)
    assert lines[2] in ("0002", "002") and lines[3].startswith(f"/tmp/daemon-{_TEST_UID}-")
    shutil.rmtree(lines[3], ignore_errors=True)


_TEST_UID = 987654


def _tmpdir_of_a_start() -> str:
    argv = build_workspace_daemon_argv(
        ["/bin/sh", "-c", 'echo "$TMPDIR"; echo "$HOME"; test -d "$TMPDIR"'],
        max_processes=4096,
        memory_mib=512,
        uid=_TEST_UID,
    )
    done = subprocess.run(argv, capture_output=True, text=True, env={})
    assert done.returncode == 0, done.stderr
    tmpdir, home = done.stdout.splitlines()
    assert home == tmpdir
    return tmpdir


def test_a_daemons_tmpdir_is_new_at_every_start_and_a_squatted_name_cannot_block_it():
    """The model shares `/tmp` with the daemon: a directory or link it makes there, under the
    name an older start used (or any it can guess), must not stop the daemon from starting."""
    squat = f"/tmp/daemon-{_TEST_UID}-squatted"
    os.makedirs(squat, exist_ok=True)
    try:
        first, second = _tmpdir_of_a_start(), _tmpdir_of_a_start()
        assert first != second and first != squat and second != squat
        # The earlier starts' directories are the daemon's own and went at the next start.
        assert not os.path.exists(first) and not os.path.exists(squat)
        assert os.path.isdir(second)
    finally:
        shutil.rmtree(second, ignore_errors=True)
        shutil.rmtree(squat, ignore_errors=True)


def test_the_ready_check_is_the_port_script_or_a_command_under_the_daemons_limit():
    assert build_workspace_ready_argv(None, 9222, 64, uid=201000)[-3:] == ["sh", "9222", "201000"]
    assert PORT_READY_SCRIPT in build_workspace_ready_argv(None, 9222, 64, uid=201000)
    assert build_workspace_ready_argv(["curl", "-fs", "u"], None, 9, uid=1) == [
        "/bin/sh",
        "-c",
        '{ ulimit -u 9 2>/dev/null || ulimit -p 9; } && exec "$@"',
        "sh",
        "curl",
        "-fs",
        "u",
    ]
    with pytest.raises(ValueError):
        build_workspace_ready_argv(None, None, 1, uid=1)


# --- a fake host -----------------------------------------------------------------------------


@dataclass
class FakeHost:
    starts: list[int] = field(default_factory=list)
    stops: list[tuple[int, float]] = field(default_factory=list)
    kills: list[int] = field(default_factory=list)
    holds: dict[int, asyncio.Event] = field(default_factory=dict)
    crashing: set[int] = field(default_factory=set)
    unready: set[int] = field(default_factory=set)
    output: dict[int, bytes] = field(default_factory=dict)

    async def run_daemon(self, argv, *, uid, environment, on_output, on_started, stdin=None):
        self.starts.append(uid)
        on_started()
        if uid in self.output:
            on_output(self.output[uid])
        if uid in self.crashing:
            return 1
        gate = self.holds.setdefault(uid, asyncio.Event())
        await gate.wait()
        self.holds.pop(uid, None)
        return 137

    async def check_as(self, argv, *, uid, environment, timeout):
        return 1 if uid in self.unready else 0

    async def stop_daemon_uid(self, uid, grace):
        self.stops.append((uid, grace))
        gate = self.holds.pop(uid, None)
        if gate is not None:
            gate.set()  # the process dies: its exec ends

    async def kill_daemon_uid(self, uid):
        self.kills.append(uid)


async def _until(predicate, seconds: float = 3.0) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


def _manager() -> DaemonManager:
    return DaemonManager(timing=FAST)


def _started(manager: DaemonManager, host: FakeHost, *daemons: ServiceDaemon, sandbox="sb"):
    uids = manager.reserve(len(daemons))
    manager.start_workspace(sandbox, list(daemons), uids, host)
    return uids


# --- generations and the on-purpose restart --------------------------------------------------


@pytest.mark.asyncio
async def test_a_daemons_generation_counts_its_starts_and_a_crash_is_one_more():
    host = FakeHost()
    manager = _manager()
    (uid,) = _started(manager, host, _daemon())
    await _until(lambda: manager.status("sb")[0].state == READY)
    assert manager.status("sb")[0].generation == 1
    host.holds[uid].set()  # the daemon dies
    await _until(
        lambda: manager.status("sb")[0].generation == 2 and manager.status("sb")[0].state == READY
    )
    assert json.loads(manager.environment_json("sb")) == {
        "browser": {"generation": 2, "state": "ready"}
    }
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_a_forced_restart_stops_the_uid_starts_again_and_counts_as_no_failure():
    host = FakeHost()
    manager = _manager()
    (uid,) = _started(
        manager,
        host,
        _daemon(),
    )
    await _until(lambda: manager.status("sb")[0].state == READY)
    for expected in (2, 3, 4, 5, 6, 7):  # more than the failures that exhaust a daemon
        assert await manager.restart_all("sb") == ["browser"]
        await _until(
            lambda expected=expected: (
                manager.status("sb")[0].generation == expected
                and manager.status("sb")[0].state == READY
            )
        )
    assert manager.status("sb")[0].state == READY
    assert host.stops == [(uid, FAST.stop_grace)] * 6
    assert "restarted on purpose" in manager.status("sb")[0].log_tail
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_a_forced_restart_brings_back_an_exhausted_daemon_and_one_that_never_restarts():
    host = FakeHost()
    manager = _manager()
    (crashing, never) = _started(manager, host, _daemon("loop"), _daemon("once", restart="never"))
    host.crashing.add(crashing)
    await _until(lambda: manager.status("sb")[0].state == EXHAUSTED)
    host.holds[never].set()
    await _until(lambda: manager.status("sb")[1].state == STOPPED)
    host.crashing.discard(crashing)
    await manager.restart_all("sb")
    await _until(lambda: all(s.state == READY for s in manager.status("sb")))
    await manager.stop("sb")


# --- the manager: gates, news, uids -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_declared_tool_is_refused_by_a_daemon_that_will_not_run_again_and_exec_is_not():
    host = FakeHost()
    manager = _manager()
    (crashing, never) = _started(manager, host, _daemon("loop"), _daemon("once", restart="never"))
    host.crashing.add(crashing)
    await _until(lambda: manager.status("sb")[0].state == EXHAUSTED)
    host.holds[never].set()
    await _until(lambda: manager.status("sb")[1].state == STOPPED)
    with pytest.raises(DaemonNotReadyError) as raised:
        await manager.wait_ready("sb", 1.0, strict=True)
    assert raised.value.name == "loop"
    # exec and the file tools still run, so the model or an admin can look.
    assert await manager.wait_ready("sb", 1.0, lenient=True) >= 0
    # A daemon that exited and is not restarted refuses a declared tool even when it was ready.
    host.crashing.discard(crashing)
    await manager.restart_all("sb")
    await _until(lambda: manager.status("sb")[0].state == READY)
    host.holds[never].set()
    await _until(lambda: manager.status("sb")[1].state == STOPPED)
    with pytest.raises(DaemonNotReadyError, match="once"):
        await manager.wait_ready("sb", 1.0, strict=True)
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_every_command_waits_for_a_daemon_that_is_not_ready_yet_even_a_lenient_one():
    host = FakeHost()
    manager = _manager()
    (uid,) = _started(manager, host, _daemon(ready={"port": 9222, "timeout_seconds": 30}))
    host.unready.add(uid)
    waiting = asyncio.ensure_future(manager.wait_ready("sb", 5.0, lenient=True))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    host.unready.discard(uid)
    await waiting
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_the_news_of_a_restart_is_told_once_and_a_first_start_is_no_news():
    host = FakeHost()
    manager = _manager()
    _started(manager, host, _daemon(), _daemon("sidecar"))
    await _until(lambda: all(s.state == READY for s in manager.status("sb")))
    assert manager.claim_restarted("sb") == []  # the first start is no news
    await manager.restart_all("sb")
    await _until(lambda: all(s.state == READY and s.generation == 2 for s in manager.status("sb")))
    assert manager.claim_restarted("sb") == ["browser", "sidecar"]
    assert manager.claim_restarted("sb") == []  # told once
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_an_adopted_sandbox_is_told_at_its_first_command():
    host = FakeHost()
    manager = _manager()
    uids = manager.reserve(1)
    manager.start_workspace(
        "sb", [_daemon()], uids, host, generation_base=1_800_000_000, told=False
    )
    await _until(lambda: manager.status("sb")[0].state == READY)
    assert manager.status("sb")[0].generation == 1_800_000_001
    assert manager.claim_restarted("sb") == ["browser"]
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_a_starting_daemon_reads_restarting_to_a_command():
    host = FakeHost()
    manager = _manager()
    (uid,) = _started(manager, host, _daemon(ready={"port": 1, "timeout_seconds": 30}))
    host.unready.add(uid)
    await _until(lambda: host.starts)
    state = json.loads(manager.environment_json("sb"))["browser"]["state"]
    assert state == "restarting"
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_the_uids_come_from_the_runners_pool_and_a_full_pool_takes_none():
    manager = _manager()
    first = manager.reserve(2)
    assert len(set(first)) == 2
    assert all(SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX for uid in first)
    pool = SERVICE_DAEMON_UID_MAX - SERVICE_DAEMON_UID_MIN + 1
    with pytest.raises(DaemonUidsExhaustedError):
        manager.reserve(pool)
    # Nothing was kept by the failure: every other uid is still free.
    rest = manager.reserve(pool - 2)
    assert set(rest).isdisjoint(first)
    with pytest.raises(DaemonUidsExhaustedError):
        manager.reserve(1)
    manager.unreserve(first)
    assert set(manager.reserve(2)) == set(first)


# --- the runner's disconnect watcher ---------------------------------------------------------


@pytest.mark.asyncio
async def test_work_is_cancelled_when_the_caller_goes_away_and_kept_when_it_stays():
    import uvicorn

    app = FastAPI()
    seen: list[str] = []

    @app.post("/slow")
    async def slow(http: Request):
        async def work():
            try:
                await asyncio.sleep(1.5)
                seen.append("done")
                return {"ok": True}
            except asyncio.CancelledError:
                seen.append("cancelled")
                raise

        return await cancel_when_disconnected(http, work())

    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical"))
    serving = asyncio.ensure_future(server.serve())
    await _until(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            stayed = await client.post("/slow", json={})
            assert stayed.json() == {"ok": True} and seen == ["done"]
            leaving = asyncio.ensure_future(client.post("/slow", json={}))
            await asyncio.sleep(0.4)
            leaving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leaving
        await _until(lambda: "cancelled" in seen)
    finally:
        server.should_exit = True
        await serving


# --- the sandbox, over the emulated daemon ---------------------------------------------------


class Script:
    def __init__(self) -> None:
        self.starts: list[int] = []
        self.stops: list[int] = []
        self.kills: list[int] = []
        self.alive: dict[int, asyncio.Event] = {}
        self.ready: dict[int, bool] = {}
        self.environments: list[dict[str, str]] = []


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1_760_000_000.0)
    script = Script()

    async def run_daemon(self, argv, *, uid, environment, on_output, on_started, stdin=None):
        script.starts.append(uid)
        script.environments.append(dict(environment))
        on_started()
        gate = script.alive.setdefault(uid, asyncio.Event())
        await gate.wait()
        script.alive.pop(uid, None)
        return 137

    async def check_as(self, argv, *, uid, environment, timeout):
        return 0 if script.ready.get(uid, True) else 1

    async def stop_daemon_uid(self, uid, grace):
        script.stops.append(uid)
        gate = script.alive.pop(uid, None)
        if gate is not None:
            gate.set()

    async def kill_daemon_uid(self, uid):
        script.kills.append(uid)

    monkeypatch.setattr(DockerWorkspaceBackend, "run_daemon", run_daemon)
    monkeypatch.setattr(DockerWorkspaceBackend, "check_as", check_as)
    monkeypatch.setattr(DockerWorkspaceBackend, "stop_daemon_uid", stop_daemon_uid)
    monkeypatch.setattr(DockerWorkspaceBackend, "kill_daemon_uid", kill_daemon_uid)

    def make_service(**extra) -> SandboxService:
        return SandboxService(
            EmulatedHandle(docker),
            runtime="runc",
            max_output_bytes=64 * 1024,
            daemon_timing=FAST,
            **extra,
        )

    service = make_service()
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:

        async def create(daemons=None, daemon_stdin=None, session_id="ws-1", daemon_env=None):
            body = {
                "environment_id": ENV_ID,
                "definition_hash": HASH,
                "session_id": session_id,
                "idle_ttl": 900,
                "max_lifetime": 3600,
            }
            if daemons is not None:
                body["daemons"] = daemons
            if daemon_stdin is not None:
                body["daemon_stdin"] = daemon_stdin
            if daemon_env is not None:
                body["daemon_env"] = daemon_env
            response = await http.post("/sandboxes", json=body)
            assert response.status_code == 201, response.text
            return response.json()["sandbox_id"]

        async def run(sandbox_id, command, timeout=10, **fields):
            return await http.post(
                f"/sandboxes/{sandbox_id}/exec",
                json={"argv": ["/bin/sh", "-c", command], "timeout": timeout, **fields},
            )

        yield type(
            "World",
            (),
            {
                "http": http,
                "service": service,
                "script": script,
                "docker": docker,
                "create": create,
                "run": run,
                "make_service": staticmethod(make_service),
            },
        )
        await service.daemons.stop_all()
    await docker.close()


def _daemons(*names: str) -> list[dict]:
    return [{"name": n, "command": ["/srv/run", n]} for n in names]


def _states(world, sandbox_id) -> dict[str, tuple[str, int]]:
    return {d.name: (d.state, d.generation) for d in world.service.daemons.status(sandbox_id)}


@pytest.mark.asyncio
async def test_create_starts_the_daemons_as_their_own_uids_and_labels_the_container(world):
    sandbox_id = await world.create(_daemons("browser", "sidecar"))
    await _until(lambda: len(world.script.starts) == 2)
    assert sorted(world.script.starts) == [SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN + 1]
    config = world.docker.by_id[sandbox_id].config
    assert config["Labels"][ENVIRONMENT_LABEL_DAEMONS] == "2"
    assert config["HostConfig"]["GroupAdd"] == [str(WORKSPACE_DAEMON_WORK_GID)]
    assert config["HostConfig"]["PidsLimit"] == ENVIRONMENT_CONTAINER_PIDS_LIMIT


@pytest.mark.asyncio
async def test_a_sandbox_without_daemons_has_no_daemon_state_and_its_commands_no_variable(world):
    sandbox_id = await world.create(None)
    response = await world.run(sandbox_id, 'printf "%s" "${COLLHIVE_DAEMONS-unset}"')
    assert response.json()["stdout"] == "unset"
    assert response.json()["daemons_restarted"] is None
    assert not world.service.daemons.has(sandbox_id)
    assert world.script.starts == []
    config = world.docker.by_id[sandbox_id].config
    assert "GroupAdd" not in config["HostConfig"]


@pytest.mark.asyncio
async def test_every_command_sees_the_daemons_generation_and_state(world):
    sandbox_id = await world.create(_daemons("browser"))
    answer = await world.run(sandbox_id, 'printf "%s" "$COLLHIVE_DAEMONS"')
    assert answer.status_code == 200, answer.text
    assert json.loads(answer.json()["stdout"]) == {"browser": {"generation": 1, "state": "ready"}}
    assert answer.json()["daemons_restarted"] is None


@pytest.mark.asyncio
async def test_the_first_command_waits_for_the_daemon_and_a_late_one_is_a_409_naming_it(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    sandbox_id = await world.create(
        [{"name": "browser", "command": ["x"], "ready": {"port": 9222, "timeout_seconds": 1}}]
    )
    waiting = asyncio.ensure_future(world.run(sandbox_id, "echo hi", timeout=20))
    await asyncio.sleep(0.15)
    assert not waiting.done()
    world.script.ready[SERVICE_DAEMON_UID_MIN] = True
    assert (await waiting).json()["stdout"] == "hi\n"
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    await world.http.post(f"/sandboxes/{sandbox_id}/daemons/restart")
    refused = await world.run(sandbox_id, "echo hi", timeout=0.3)
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "daemon_not_ready" and detail["daemon"] == "browser"


@pytest.mark.asyncio
async def test_the_first_command_keeps_its_whole_time_after_waiting_for_the_daemon(world):
    """The first command's wait is the session's start: it is not taken from the command's own
    time. (A later command waiting for a restart does spend its own time on it.)"""
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    sandbox_id = await world.create(
        [{"name": "browser", "command": ["x"], "ready": {"port": 9222, "timeout_seconds": 600}}]
    )
    first = asyncio.ensure_future(world.run(sandbox_id, "sleep 1.4; echo done", timeout=2))
    await asyncio.sleep(1.6)  # longer than the command's whole time: it is still waiting
    assert not first.done()
    world.script.ready[SERVICE_DAEMON_UID_MIN] = True
    answer = (await first).json()
    assert (answer["outcome"], answer["stdout"]) == ("completed", "done\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["admin", "stop"])
async def test_the_command_after_a_restart_has_the_first_commands_allowance(world, how):
    """As at the session's start: it waits for the daemons outside its own time, then has its
    whole time."""
    sandbox_id = await world.create(
        [{"name": "browser", "command": ["x"], "ready": {"port": 9222, "timeout_seconds": 600}}]
    )
    (await world.run(sandbox_id, "true")).raise_for_status()  # the start's allowance is used
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    if how == "admin":
        await world.http.post(f"/sandboxes/{sandbox_id}/daemons/restart")
    else:
        call_id = _call_id()
        running = await _running(world, sandbox_id, call_id)
        await world.http.post(f"/sandboxes/{sandbox_id}/exec/{call_id}/cancel")
        with pytest.raises(asyncio.CancelledError):
            await running
    nxt = asyncio.ensure_future(world.run(sandbox_id, "sleep 1.4; echo done", timeout=2))
    await asyncio.sleep(1.6)  # longer than the command's whole time: still waiting
    assert not nxt.done()
    world.script.ready[SERVICE_DAEMON_UID_MIN] = True
    answer = (await nxt).json()
    assert (answer["outcome"], answer["stdout"]) == ("completed", "done\n")


@pytest.mark.asyncio
async def test_a_stop_that_overtakes_its_command_still_cancels_it_and_restarts_the_daemons(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    call_id = _call_id()
    answer = await world.http.post(f"/sandboxes/{sandbox_id}/exec/{call_id}/cancel")
    assert answer.json() == {"stopped": True, "daemons_restarted": True}
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 2)})
    # The command arrives afterwards: it never runs.
    with pytest.raises(asyncio.CancelledError):
        await world.service.exec(sandbox_id, ["/bin/sh", "-c", "touch ran"], 10, call_id=call_id)
    assert (await world.run(sandbox_id, "ls ran 2>&1; true")).json()["stdout"].startswith("ls:")
    # And a second stop for it, or a stop for a command that ended, does nothing more.
    done_id = _call_id()
    await world.service.exec(sandbox_id, ["/bin/true"], 10, call_id=done_id)
    again = await world.http.post(f"/sandboxes/{sandbox_id}/exec/{done_id}/cancel")
    assert again.json() == {"stopped": False, "daemons_restarted": False}


@pytest.mark.asyncio
async def test_the_ready_check_gets_a_home_and_tmpdir_that_exist(world):
    seen: list[dict] = []
    original = DockerWorkspaceBackend.check_as

    async def check_as(self, argv, *, uid, environment, timeout):
        seen.append(dict(environment))
        return 0

    DockerWorkspaceBackend.check_as = check_as
    try:
        await world.create(
            [{"name": "browser", "command": ["x"], "ready": {"port": 9222, "timeout_seconds": 5}}]
        )
        await _until(lambda: bool(seen))
    finally:
        DockerWorkspaceBackend.check_as = original
    assert seen[0]["TMPDIR"] == "/tmp" and seen[0]["HOME"] == "/tmp"


@pytest.mark.asyncio
async def test_a_timeout_leaves_the_daemons_running_with_the_same_generation(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    timed_out = await world.run(sandbox_id, "sleep 30", timeout=0.3)
    assert timed_out.json()["outcome"] == "timeout"
    assert timed_out.json()["daemons_restarted"] is None
    await world.service.settle()
    assert world.script.stops == [] and world.script.starts == [SERVICE_DAEMON_UID_MIN]
    assert _states(world, sandbox_id) == {"browser": ("ready", 1)}
    # The reaper ran for the command and was told what to spare: the daemons' uids by range.
    assert world.docker.by_id[sandbox_id].reaps


@pytest.mark.asyncio
async def test_an_output_overrun_leaves_the_daemons_running_too(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    flood = await world.run(sandbox_id, "yes | head -c 5000000", timeout=10)
    assert flood.json()["outcome"] == "output_limit"
    await world.service.settle()
    assert world.script.stops == []
    assert _states(world, sandbox_id) == {"browser": ("ready", 1)}


def _call_id() -> str:
    return uuid.uuid4().hex


async def _running(world, sandbox_id, call_id=None, command="sleep 30"):
    task = asyncio.ensure_future(
        world.service.exec(sandbox_id, ["/bin/sh", "-c", command], 60, call_id=call_id)
    )
    await asyncio.sleep(0.2)
    return task


@pytest.mark.asyncio
async def test_a_command_that_is_only_cancelled_is_reaped_but_restarts_no_daemon(world):
    """A disconnect (a crash, a drain, a proxy's timeout) stops the command; only the explicit
    stop restarts the daemons."""
    sandbox_id = await world.create(_daemons("browser", "sidecar"))
    await _until(lambda: all(s == ("ready", 1) for s in _states(world, sandbox_id).values()))
    running = await _running(world, sandbox_id, _call_id())
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await world.service.settle()
    assert world.script.stops == []
    assert all(s == ("ready", 1) for s in _states(world, sandbox_id).values())
    assert world.docker.by_id[sandbox_id].reaps
    assert (await world.run(sandbox_id, "true")).json()["daemons_restarted"] is None


@pytest.mark.asyncio
async def test_the_explicit_stop_stops_the_command_and_restarts_the_daemons(world):
    sandbox_id = await world.create(_daemons("browser", "sidecar"))
    await _until(lambda: all(s == ("ready", 1) for s in _states(world, sandbox_id).values()))
    call_id = _call_id()
    running = await _running(world, sandbox_id, call_id)
    answer = await world.http.post(f"/sandboxes/{sandbox_id}/exec/{call_id}/cancel")
    assert answer.json() == {"stopped": True, "daemons_restarted": True}
    with pytest.raises(asyncio.CancelledError):
        await running
    await _until(lambda: all(s == ("ready", 2) for s in _states(world, sandbox_id).values()))
    assert sorted(world.script.stops) == [SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN + 1]
    told = await world.run(sandbox_id, 'printf "%s" "$COLLHIVE_DAEMONS"')
    assert told.json()["daemons_restarted"] == ["browser", "sidecar"]
    assert json.loads(told.json()["stdout"])["browser"]["generation"] == 2
    assert (await world.run(sandbox_id, "true")).json()["daemons_restarted"] is None


@pytest.mark.asyncio
async def test_the_explicit_stop_of_a_command_waiting_for_a_daemon_restarts_them_and_says_so(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    sandbox_id = await world.create(
        [{"name": "browser", "command": ["x"], "ready": {"port": 9222, "timeout_seconds": 600}}]
    )
    call_id = _call_id()
    waiting = await _running(world, sandbox_id, call_id, "echo never")
    assert not waiting.done()  # still in the daemon gate
    answer = await world.http.post(f"/sandboxes/{sandbox_id}/exec/{call_id}/cancel")
    assert answer.json() == {"stopped": True, "daemons_restarted": True}
    with pytest.raises(asyncio.CancelledError):
        await waiting


@pytest.mark.asyncio
async def test_the_explicit_stop_of_a_command_that_is_over_restarts_nothing(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    call_id = _call_id()
    done = await world.service.exec(sandbox_id, ["/bin/sh", "-c", "true"], 10, call_id=call_id)
    assert done.outcome == "completed"
    answer = await world.http.post(f"/sandboxes/{sandbox_id}/exec/{call_id}/cancel")
    assert answer.json() == {"stopped": False, "daemons_restarted": False}
    assert world.script.stops == []


@pytest.mark.asyncio
async def test_the_explicit_stop_in_a_sandbox_without_daemons_stops_but_restarts_nothing(world):
    sandbox_id = await world.create(None)
    call_id = _call_id()
    running = await _running(world, sandbox_id, call_id)
    answer = await world.http.post(f"/sandboxes/{sandbox_id}/exec/{call_id}/cancel")
    assert answer.json() == {"stopped": True, "daemons_restarted": False}
    with pytest.raises(asyncio.CancelledError):
        await running
    assert world.script.stops == []


@pytest.fixture
def served(world):
    """The runner app over a real socket, so that a client can really go away."""
    import uvicorn

    app = create_runner_app(token=TOKEN, service=world.service)
    return app, uvicorn


@pytest.mark.asyncio
async def test_over_a_real_connection_a_disconnect_cancels_and_the_explicit_stop_restarts(
    world, served
):
    """Through the runner's own routes: dropping the connection reaps the command and leaves the
    daemons alone; the explicit stop restarts them. (Without the disconnect watcher the first
    command would run on to its timeout.)"""
    app, uvicorn = served
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical"))
    serving = asyncio.ensure_future(server.serve())
    await _until(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]
    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = {"argv": ["/bin/sh", "-c", "sleep 30"], "timeout": 60}
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers=headers, timeout=30
        ) as client:
            gone = _call_id()
            leaving = asyncio.ensure_future(
                client.post(f"/sandboxes/{sandbox_id}/exec", json={**body, "call_id": gone})
            )
            await _until(lambda: (sandbox_id, gone) in world.service._execs)
            leaving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leaving
            await _until(lambda: (sandbox_id, gone) not in world.service._execs)
            await world.service.settle()
            assert world.script.stops == []
            assert world.docker.by_id[sandbox_id].reaps

            stopped = _call_id()
            running = asyncio.ensure_future(
                client.post(f"/sandboxes/{sandbox_id}/exec", json={**body, "call_id": stopped})
            )
            await _until(lambda: (sandbox_id, stopped) in world.service._execs)
            answer = await client.post(f"/sandboxes/{sandbox_id}/exec/{stopped}/cancel")
            assert answer.json() == {"stopped": True, "daemons_restarted": True}
            assert (await running).status_code == 499
            await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 2)})
    finally:
        server.should_exit = True
        await serving


@pytest.mark.asyncio
async def test_the_admin_restart_keeps_the_sandbox_and_its_files_and_reports_the_daemons(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    (await world.run(sandbox_id, "echo kept > kept.txt")).raise_for_status()
    answer = await world.http.post(f"/sandboxes/{sandbox_id}/daemons/restart")
    assert answer.status_code == 200, answer.text
    assert [d["name"] for d in answer.json()["daemons"]] == ["browser"]
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 2)})
    assert not world.docker.by_id[sandbox_id].removed
    assert (await world.run(sandbox_id, "cat kept.txt")).json()["stdout"] == "kept\n"
    listed = (await world.http.get(f"/sandboxes/{sandbox_id}/daemons")).json()["daemons"]
    assert listed[0]["generation"] == 2 and listed[0]["restart_count"] == 1


@pytest.mark.asyncio
async def test_the_admin_restart_of_a_sandbox_without_daemons_is_a_409(world):
    sandbox_id = await world.create(None)
    assert (await world.http.post(f"/sandboxes/{sandbox_id}/daemons/restart")).status_code == 409


@pytest.mark.asyncio
async def test_the_file_tools_wait_for_a_restarting_daemon_and_leave_the_news_to_the_next_command(
    world,
):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: _states(world, sandbox_id) == {"browser": ("ready", 1)})
    await world.http.post(f"/sandboxes/{sandbox_id}/daemons/restart")
    written = await world.http.put(
        f"/sandboxes/{sandbox_id}/files", params={"path": "a.txt"}, content=b"hi"
    )
    assert written.status_code == 204
    answer = await world.run(sandbox_id, "true")
    assert answer.json()["daemons_restarted"] == ["browser"]


@pytest.mark.asyncio
async def test_a_runner_restart_adopts_the_sandbox_kills_the_leftovers_and_tells_the_next_command(
    world,
):
    sandbox_id = await world.create(_daemons("browser", "sidecar"))
    await _until(lambda: len(world.script.starts) == 2)
    (await world.run(sandbox_id, "echo kept > kept.txt")).raise_for_status()
    fresh = world.make_service()
    await fresh.adopt_service_sandboxes()
    assert not world.docker.by_id[sandbox_id].removed
    assert fresh.daemons.has(sandbox_id)
    assert sorted(world.script.kills) == [SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN + 1]
    assert fresh._adopted is True  # noqa: SLF001
    await _until(lambda: all(s.state == READY for s in fresh.daemons.status(sandbox_id)))
    # A new count above what a session's daemons reach, and small.
    first_generations = [s.generation for s in fresh.daemons.status(sandbox_id)]
    assert all(
        WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE < g < WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE + 60
        for g in first_generations
    )
    first = await fresh.exec(sandbox_id, ["/bin/sh", "-c", "cat kept.txt"], 10)
    assert first.stdout == "kept\n"
    assert first.daemons_restarted == ["browser", "sidecar"]
    assert (await fresh.exec(sandbox_id, ["/bin/true"], 10)).daemons_restarted is None
    # Their uids are taken again: a new sandbox's daemons get others.
    taken = {r.uid for r in fresh.daemons._by_sandbox[sandbox_id]}  # noqa: SLF001
    assert fresh.daemons.reserve(1)[0] not in taken
    await fresh.daemons.stop_all()
    # A second runner restart, later: its generation is above the first's, whatever the first was.
    later = world.make_service(clock=lambda: time.time() + 500)
    await later.adopt_service_sandboxes()
    await _until(lambda: all(s.state == READY for s in later.daemons.status(sandbox_id)))
    assert all(
        s.generation >= max(first_generations) + 400 for s in later.daemons.status(sandbox_id)
    )
    await later.daemons.stop_all()


def test_a_sandbox_with_daemon_stdin_carries_a_marker_and_never_the_value():
    plain = build_container_create_body(_spec((_daemon(),)))
    assert ENVIRONMENT_LABEL_DAEMON_STDIN not in plain["Labels"]
    marked = build_container_create_body(replace(_spec((_daemon(),)), daemon_stdin=True))
    assert marked["Labels"][ENVIRONMENT_LABEL_DAEMON_STDIN] == "1"
    assert all(len(str(v)) < 100 for k, v in marked["Labels"].items() if k.endswith("stdin"))


@pytest.mark.asyncio
async def test_daemons_given_stdin_end_their_sandbox_at_adoption_instead_of_restarting_without_it(
    world,
):
    secret = "adoption-secret-value-3391"
    stdin = base64.b64encode(json.dumps({"secrets": {"K": secret}}).encode()).decode()
    with_stdin = await world.create(_daemons("browser"), daemon_stdin=stdin)
    without = await world.create(_daemons("sidecar"), session_id="ws-2")
    await _until(lambda: len(world.script.starts) == 2)
    labels = world.docker.by_id[with_stdin].config["Labels"]
    assert labels[ENVIRONMENT_LABEL_DAEMON_STDIN] == "1"
    assert secret not in json.dumps(labels)
    fresh = world.make_service()
    await fresh.adopt_service_sandboxes()
    # The one that needed its secrets is gone, so the backend's next call starts a fresh session
    # (a call to a removed sandbox is the 410 restart path); the other is adopted as before.
    assert world.docker.by_id[with_stdin].removed
    assert not fresh.daemons.has(with_stdin)
    assert not world.docker.by_id[without].removed and fresh.daemons.has(without)
    assert fresh._adopted is True  # noqa: SLF001
    await fresh.daemons.stop_all()


@pytest.mark.asyncio
async def test_a_sandbox_whose_labels_cannot_be_read_is_removed_at_adoption(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: world.script.starts)
    world.docker.by_id[sandbox_id].config["Labels"].pop(f"{ENVIRONMENT_LABEL_DAEMON_PREFIX}0")
    fresh = world.make_service()
    await fresh.adopt_service_sandboxes()
    assert world.docker.by_id[sandbox_id].removed
    assert not fresh.daemons.has(sandbox_id)


@pytest.mark.asyncio
async def test_removing_the_sandbox_stops_its_daemons_and_hands_the_uids_back(world):
    sandbox_id = await world.create(_daemons("browser"))
    await _until(lambda: world.script.starts)
    assert (await world.http.delete(f"/sandboxes/{sandbox_id}")).status_code in (200, 204)
    assert world.script.stops == [SERVICE_DAEMON_UID_MIN]
    assert not world.service.daemons.has(sandbox_id)
    again = await world.create(_daemons("browser"))
    await _until(lambda: len(world.script.starts) == 2)
    assert again != sandbox_id and world.service.daemons.has(again)


# --- a call during a restart waits; restarts do not pile up ------------------------------------


@dataclass
class SlowStopHost(FakeHost):
    async def stop_daemon_uid(self, uid, grace):
        await asyncio.sleep(0.3)
        await super().stop_daemon_uid(uid, grace)


@pytest.mark.asyncio
async def test_a_call_arriving_during_a_restart_waits_for_the_new_run_instead_of_failing():
    """The old run's ready window was long past: it must not refuse the call at once."""
    host = SlowStopHost()
    manager = _manager()
    _started(manager, host, _daemon(ready={"port": 9222, "timeout_seconds": 1}))
    await _until(lambda: manager.status("sb")[0].state == READY)
    await asyncio.sleep(1.2)  # up longer than its ready window
    restart = asyncio.ensure_future(manager.restart_all("sb"))
    await asyncio.sleep(0.05)
    assert manager.status("sb")[0].state != READY
    waited = await manager.wait_ready("sb", 10.0, lenient=True)
    assert waited > 0.1
    await restart
    assert manager.status("sb")[0].state == READY
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_two_restarts_at_once_are_one_restart():
    host = SlowStopHost()
    manager = _manager()
    _started(manager, host, _daemon())
    await _until(lambda: manager.status("sb")[0].state == READY)
    first = asyncio.ensure_future(manager.restart_all("sb"))
    await asyncio.sleep(0.05)
    second = asyncio.ensure_future(manager.restart_all("sb"))
    assert await asyncio.gather(first, second) == [["browser"], ["browser"]]
    await _until(lambda: manager.status("sb")[0].state == READY)
    status = manager.status("sb")[0]
    assert (status.generation, status.restart_count) == (2, 1)
    assert len(host.starts) == 2
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_daemon_settings_reach_the_daemon_from_memory_never_the_label_and_end_at_adoption(
    world,
):
    long_value = "v" * 30_000  # far beyond what one label could carry
    sandbox_id = await world.create(
        _daemons("browser"), daemon_env={"COLLHIVE_SETTING_NOTE": long_value}
    )
    await _until(lambda: world.script.environments)
    assert world.script.environments[0]["COLLHIVE_SETTING_NOTE"] == long_value
    labels = world.docker.by_id[sandbox_id].config["Labels"]
    assert labels[ENVIRONMENT_LABEL_DAEMON_STDIN] == "1"
    assert "vvvvvvvv" not in json.dumps(labels)
    fresh = world.make_service()
    await fresh.adopt_service_sandboxes()
    assert world.docker.by_id[sandbox_id].removed
    assert not fresh.daemons.has(sandbox_id)
    await fresh.daemons.stop_all()
