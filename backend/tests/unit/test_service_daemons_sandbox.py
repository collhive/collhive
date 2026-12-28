"""A service's daemons through the runner's API, over the emulated daemon with scripted fakes
for the Docker execs (`run_daemon`, `check_as`, `stop_daemon_uid`, `run_call`): the create body,
what each daemon is started with, the call that waits for readiness and the error it gets when a
daemon is not ready, the status endpoint, the lease, the stop, the adoption after a runner
restart, and that a sandbox WITHOUT daemons runs no extra exec and carries no daemon state."""

from __future__ import annotations

import asyncio
import sys

import httpx
import httpx2
import pytest
import pytest_asyncio

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import (
    ENVIRONMENT_LABEL_SERVICE_DAEMONS,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
    SERVICE_DAEMON_UID_MIN,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
)
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import (
    SandboxDaemonNotReadyClientError,
    SandboxGoneClientError,
    SandboxRunnerClient,
)
from backend.sandbox_runner.docker_backend import CallRun, DockerWorkspaceBackend
from backend.sandbox_runner.lease import Lease
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CallRequest
from backend.sandbox_runner.service_daemons import DaemonTiming
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "daemons-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
CREATE = {
    "environment_id": ENV_ID,
    "definition_hash": HASH,
    "session_id": "svc-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
}
LEASE = Lease(idle_ttl=900, max_lifetime=3600, created_at=0)
CALL = {"payload": {"credential": "hunter2-secret"}, "timeout_seconds": 5, "runtime": "python"}
FAST = DaemonTiming(ready_poll=0.01, ready_slow_poll=0.02, backoff_base=0.01, backoff_cap=0.02)


class Clock:
    def __init__(self) -> None:
        self.now = 1_760_000_000.0

    def __call__(self) -> float:
        return self.now


class Script:
    """What the faked Docker execs do, and what they saw."""

    def __init__(self) -> None:
        self.starts: list[dict] = []
        self.checks: list[dict] = []
        self.stops: list[int] = []
        self.kills: list[int] = []
        self.calls: list[dict] = []
        self.cleanups: list[int] = []
        self.alive: dict[int, asyncio.Event] = {}  # uid -> set to make the daemon exit
        self.exit_codes: dict[int, int] = {}
        self.output: dict[int, bytes] = {}
        self.fail_to_run: set[int] = set()  # these daemons exit at once, every time
        self.ready: dict[int, bool] = {}  # uid -> the ready check passes
        self.events: list[str] = []


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    script = Script()

    async def run_daemon(self, argv, *, uid, environment, on_output, on_started):
        script.starts.append({"argv": argv, "uid": uid, "environment": dict(environment)})
        on_started()
        if uid in script.output:
            on_output(script.output[uid])
        if uid in script.fail_to_run:
            return script.exit_codes.get(uid, 1)
        gate = script.alive.setdefault(uid, asyncio.Event())
        await gate.wait()
        script.alive.pop(uid, None)
        return script.exit_codes.get(uid, 1)

    async def check_as(self, argv, *, uid, environment, timeout):
        script.checks.append({"argv": argv, "uid": uid})
        return 0 if script.ready.get(uid, True) else 1

    async def stop_daemon_uid(self, uid, grace):
        script.stops.append(uid)
        script.events.append(f"stop {uid}")

    async def kill_daemon_uid(self, uid):
        script.kills.append(uid)

    async def run_call(
        self, argv, *, uid, payload, timeout, max_output, data_dir=False, data_readonly=False
    ):
        script.calls.append({"argv": argv, "uid": uid, "timeout": timeout})
        return CallRun(outcome="completed", exit_code=0, stdout='{"ok":true}', stderr="")

    async def cleanup_uid(self, uid):
        script.cleanups.append(uid)
        return True

    monkeypatch.setattr(DockerWorkspaceBackend, "run_daemon", run_daemon)
    monkeypatch.setattr(DockerWorkspaceBackend, "check_as", check_as)
    monkeypatch.setattr(DockerWorkspaceBackend, "stop_daemon_uid", stop_daemon_uid)
    monkeypatch.setattr(DockerWorkspaceBackend, "kill_daemon_uid", kill_daemon_uid)
    monkeypatch.setattr(DockerWorkspaceBackend, "run_call", run_call)
    monkeypatch.setattr(DockerWorkspaceBackend, "cleanup_uid", cleanup_uid)

    def make_service() -> SandboxService:
        return SandboxService(
            EmulatedHandle(docker),
            runtime="runc",
            max_output_bytes=64 * 1024,
            clock=clock,
            daemon_timing=FAST,
        )

    service = make_service()
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:

        async def create(daemons=None, calls: int = 2, memory_mib: int = 1024, **service_fields):
            body = {"max_concurrent_calls": calls, "memory_mib": memory_mib, **service_fields}
            if daemons is not None:
                body["daemons"] = daemons
            response = await http.post("/sandboxes", json={**CREATE, "service": body})
            assert response.status_code == 201, response.text
            return response.json()["sandbox_id"]

        async def call(sandbox_id, **fields):
            return await http.post(f"/sandboxes/{sandbox_id}/calls", json={**CALL, **fields})

        yield type(
            "World",
            (),
            {
                "http": http,
                "service": service,
                "script": script,
                "docker": docker,
                "clock": clock,
                "create": create,
                "call": call,
                "make_service": staticmethod(make_service),
            },
        )
        await service.daemons.stop_all()
    await docker.close()


def _client_over(http: httpx.AsyncClient) -> SandboxRunnerClient:
    """The real client, its requests answered by the runner app behind *http*."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        answer = await http.request(
            request.method,
            request.url.path,
            content=request.content,
            headers={"content-type": "application/json"},
        )
        return httpx2.Response(
            answer.status_code,
            content=answer.content,
            headers={"content-type": "application/json"},
        )

    return SandboxRunnerClient(
        "http://sandbox-runner:8100", TOKEN, transport=httpx2.MockTransport(handler)
    )


def _daemon(name: str, **fields) -> dict:
    return {"name": name, "command": ["/srv/run", name], **fields}


async def _until(predicate, seconds: float = 3.0) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


# --- create --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_daemon_starts_in_the_new_sandbox_as_its_own_uid_through_the_call_wrapper(world):
    await world.create(
        [_daemon("a", max_processes=10, env={"K": "v"}), _daemon("b", memory_mib=300)],
    )
    await _until(lambda: len(world.script.starts) == 2)
    by_uid = {s["uid"]: s for s in world.script.starts}
    assert sorted(by_uid) == [SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN + 1]
    first = by_uid[SERVICE_DAEMON_UID_MIN]
    mem = 256 * 1024 * 1024  # the default daemon memory
    assert first["argv"][:4] == ["/usr/bin/prlimit", "--nproc=10:10", f"--data={mem}:{mem}", "--"]
    assert first["argv"][-2:] == ["/srv/run", "a"]
    assert first["environment"]["K"] == "v"
    # Nothing per user, and no proxychains in a sandbox with no network access.
    assert set(first["environment"]) == {"K", "HOME", "TMPDIR"}
    assert "/usr/bin/proxychains4" not in first["argv"]


@pytest.mark.asyncio
async def test_the_container_gets_the_daemons_memory_and_processes_on_top(world):
    sandbox_id = await world.create(
        [_daemon("a", memory_mib=300, max_processes=40), _daemon("b", memory_mib=200)],
        calls=3,
        memory_mib=1024,
    )
    config = world.docker.by_id[sandbox_id].config
    mib = 1024 * 1024
    assert config["HostConfig"]["Memory"] == (1024 + 500) * mib
    assert config["HostConfig"]["PidsLimit"] == 64 + 3 * 64 + 40 + 64
    assert config["Labels"][ENVIRONMENT_LABEL_SERVICE_DAEMONS] == "2"


@pytest.mark.asyncio
async def test_a_calls_memory_share_and_limits_are_the_same_with_and_without_daemons(world):
    plain = await world.create(None, calls=3)
    with_daemons = await world.create([_daemon("a", memory_mib=4096, max_processes=500)], calls=3)
    await world.call(plain)
    await world.call(with_daemons)
    plain_argv, daemon_argv = (c["argv"] for c in world.script.calls)
    assert plain_argv == daemon_argv
    slots = min(3, service_max_concurrent_calls_allowed(1024))
    assert f"--data={service_call_memory_bytes(slots, 1024)}:" in " ".join(plain_argv)


@pytest.mark.asyncio
async def test_a_sandbox_without_daemons_runs_no_extra_exec_and_has_no_daemon_state(world):
    sandbox_id = await world.create(None)
    response = await world.call(sandbox_id)
    assert response.status_code == 200
    body = response.json()
    assert body["daemons"] is None
    config = world.docker.by_id[sandbox_id].config
    assert ENVIRONMENT_LABEL_SERVICE_DAEMONS not in config["Labels"]
    assert world.script.starts == [] and world.script.checks == [] and world.script.stops == []
    assert not world.service.daemons.has(sandbox_id)
    listed = await world.http.get(f"/sandboxes/{sandbox_id}/daemons")
    assert listed.json() == {"daemons": []}
    assert (await world.http.delete(f"/sandboxes/{sandbox_id}")).status_code in (200, 204)
    assert world.script.stops == []  # no daemon: nothing to signal


# --- the call waits ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_waits_until_the_daemon_is_ready_and_then_runs_with_the_time_that_is_left(
    world,
):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    sandbox_id = await world.create([_daemon("web", ready={"port": 8888, "timeout_seconds": 30})])
    answer = asyncio.ensure_future(world.call(sandbox_id, timeout_seconds=20))
    await asyncio.sleep(0.15)
    assert not answer.done() and world.script.calls == []
    world.script.ready[SERVICE_DAEMON_UID_MIN] = True
    response = await answer
    assert response.status_code == 200
    (call,) = world.script.calls
    assert 0 < call["timeout"] < 20
    assert response.json()["daemons"] == [{"name": "web", "state": "ready", "generation": None}]
    assert world.script.checks[0]["argv"][-3:] == ["sh", "8888", str(SERVICE_DAEMON_UID_MIN)]


@pytest.mark.asyncio
async def test_a_daemon_that_is_not_ready_in_the_calls_time_is_a_409_naming_it_with_its_log(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    world.script.output[SERVICE_DAEMON_UID_MIN] = b"Traceback: cannot bind\n"
    sandbox_id = await world.create([_daemon("web", ready={"port": 8888, "timeout_seconds": 600})])
    await _until(lambda: world.script.starts)
    response = await world.call(sandbox_id, timeout_seconds=0.3)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "daemon_not_ready"
    assert detail["message"].startswith("daemon web not ready")
    assert detail["daemon"] == "web" and detail["state"] == "starting"
    assert "Traceback: cannot bind" in detail["log_tail"]
    assert detail["daemons"] == [{"name": "web", "state": "starting"}]
    assert world.script.calls == []  # nothing ran, and no uid was taken
    assert world.service.call_uids.in_use == frozenset()


@pytest.mark.asyncio
async def test_a_skipped_daemon_is_not_waited_for(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    sandbox_id = await world.create([_daemon("web", ready={"port": 1, "timeout_seconds": 600})])
    response = await world.call(sandbox_id, skip_daemons=["web"])
    assert response.status_code == 200 and len(world.script.calls) == 1


@pytest.mark.asyncio
async def test_an_exhausted_daemon_refuses_the_call_until_it_is_skipped(world):
    uid = SERVICE_DAEMON_UID_MIN
    world.script.fail_to_run.add(uid)
    world.script.output[uid] = b"crash\n"
    sandbox_id = await world.create([_daemon("web", ready={"port": 1, "timeout_seconds": 60})])
    await _until(lambda: _state(world, sandbox_id) == "exhausted")
    refused = await world.call(sandbox_id)
    assert refused.status_code == 409
    assert refused.json()["detail"]["state"] == "exhausted"
    assert "crash" in refused.json()["detail"]["log_tail"]
    served = await world.call(sandbox_id, skip_daemons=["web"])
    assert served.status_code == 200
    # The answer says it, so CollHive can replace the container.
    assert served.json()["daemons"] == [{"name": "web", "state": "exhausted", "generation": None}]


def _state(world, sandbox_id: str) -> str:
    (status,) = world.service.daemons.status(sandbox_id)
    return status.state


# --- the client ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_client_raises_a_typed_error_for_a_daemon_that_is_not_ready(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    sandbox_id = await world.create([_daemon("web", ready={"port": 1, "timeout_seconds": 600})])
    client = _client_over(world.http)
    request = CallRequest.model_validate({**CALL, "timeout_seconds": 0.3})
    with pytest.raises(SandboxDaemonNotReadyClientError) as raised:
        await client.call(sandbox_id, request)
    error = raised.value
    assert error.daemon == "web" and str(error).startswith("daemon web not ready")
    assert error.states == {"web": "starting"}
    # And the status endpoint through the client.
    (info,) = await client.list_daemons(sandbox_id)
    assert (info.name, info.state, info.restart_count) == ("web", "starting", 0)


# --- the status endpoint -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_status_endpoint_reports_state_restarts_exit_code_and_the_log_tail(world):
    uid = SERVICE_DAEMON_UID_MIN
    world.script.output[uid] = b"hello from the daemon\n"
    sandbox_id = await world.create([_daemon("web"), _daemon("idx", restart="never")])
    await _until(lambda: len(world.script.alive) == 2)
    # Kill web once: the runner restarts it, and says so in the log.
    world.script.exit_codes[uid] = 9
    world.script.alive[uid].set()
    await _until(lambda: world.service.daemons.status(sandbox_id)[0].restart_count == 1)
    body = (await world.http.get(f"/sandboxes/{sandbox_id}/daemons")).json()
    web, idx = body["daemons"]
    assert set(web) == {
        "name",
        "state",
        "restart_count",
        "last_exit_code",
        "log_tail",
        "generation",
    }
    assert (web["name"], web["restart_count"], web["last_exit_code"]) == ("web", 1, 9)
    assert web["state"] == "ready"
    assert "hello from the daemon" in web["log_tail"]
    assert "exited with code 9; restarting in" in web["log_tail"]
    assert (idx["name"], idx["state"], idx["restart_count"]) == ("idx", "ready", 0)
    assert (await world.http.get("/sandboxes/" + "f" * 64 + "/daemons")).status_code == 410


@pytest.mark.asyncio
async def test_a_daemon_that_exits_for_good_shows_stopped_and_its_exit_code(world):
    uid = SERVICE_DAEMON_UID_MIN
    sandbox_id = await world.create([_daemon("once", restart="never")])
    await _until(lambda: world.script.alive)
    world.script.exit_codes[uid] = 3
    world.script.alive[uid].set()
    await _until(lambda: _state(world, sandbox_id) == "stopped")
    (info,) = (await world.http.get(f"/sandboxes/{sandbox_id}/daemons")).json()["daemons"]
    assert (info["state"], info["last_exit_code"], info["restart_count"]) == ("stopped", 3, 0)


@pytest.mark.asyncio
async def test_a_daemon_runs_out_of_restarts_and_the_status_says_exhausted(world):
    uid = SERVICE_DAEMON_UID_MIN
    world.script.fail_to_run.add(uid)
    sandbox_id = await world.create([_daemon("web")])
    await _until(lambda: _state(world, sandbox_id) == "exhausted")
    (info,) = (await world.http.get(f"/sandboxes/{sandbox_id}/daemons")).json()["daemons"]
    assert info["restart_count"] == 4 and info["last_exit_code"] == 1
    assert len(world.script.starts) == 5


# --- the lease -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_activity_and_looking_at_them_never_renew_the_idle_lease(world):
    sandbox_id = await world.create([_daemon("web")])
    uid = SERVICE_DAEMON_UID_MIN
    await _until(lambda: uid in world.script.alive)
    created = world.service.book.last_used(sandbox_id, LEASE)
    world.clock.now += 600
    world.script.alive[uid].set()  # a restart
    await _until(lambda: world.script.alive.get(uid) is not None and len(world.script.starts) >= 2)
    await world.http.get(f"/sandboxes/{sandbox_id}/daemons")
    last = world.service.book.last_used(sandbox_id, LEASE)
    assert last == created
    # 900 idle seconds after the create, the sweep removes it, daemons running or not.
    world.clock.now += 400
    removed = await world.service.sweep()
    assert sandbox_id in removed


# --- stop ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_removing_the_sandbox_stops_its_daemons_first_and_no_restart_follows(world):
    sandbox_id = await world.create([_daemon("a"), _daemon("b")])
    await _until(lambda: len(world.script.starts) == 2)
    assert (await world.http.delete(f"/sandboxes/{sandbox_id}")).status_code in (200, 204)
    assert sorted(world.script.stops) == [SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN + 1]
    assert world.docker.by_id[sandbox_id].removed
    assert not world.service.daemons.has(sandbox_id)
    await asyncio.sleep(0.1)
    assert len(world.script.starts) == 2  # nothing restarted
    assert (await world.call(sandbox_id)).status_code == 410


@pytest.mark.asyncio
async def test_the_lease_sweep_stops_the_daemons_of_an_idle_sandbox(world):
    sandbox_id = await world.create([_daemon("a")])
    await _until(lambda: world.script.starts)
    world.clock.now += 1000  # past the 900 s idle window
    assert sandbox_id in await world.service.sweep()
    assert world.script.stops == [SERVICE_DAEMON_UID_MIN]


@pytest.mark.asyncio
async def test_a_sandbox_gone_under_the_supervision_ends_it_without_signalling(world):
    sandbox_id = await world.create([_daemon("a")])
    await _until(lambda: world.script.starts)
    world.docker.by_id[sandbox_id].removed = True
    await world.service.remove(sandbox_id)
    assert not world.service.daemons.has(sandbox_id)


# --- a runner restart ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_a_runner_restart_a_sandbox_with_daemons_is_removed_and_the_next_call_is_gone(
    world,
):
    with_daemons = await world.create([_daemon("web")])
    plain = await world.create(None)
    await _until(lambda: world.script.starts)
    # A new runner process: the supervision lived in the old one's memory.
    fresh = world.make_service()
    await fresh.adopt_service_sandboxes()
    assert world.docker.by_id[with_daemons].removed
    assert not world.docker.by_id[plain].removed  # a sandbox without daemons is untouched


@pytest.mark.asyncio
async def test_a_call_to_a_sandbox_whose_daemons_were_lost_removes_it_and_answers_gone(world):
    sandbox_id = await world.create([_daemon("web")])
    await _until(lambda: world.script.starts)
    fresh = world.make_service()
    app = create_runner_app(token=TOKEN, service=fresh)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        response = await http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        client = _client_over(http)
        with pytest.raises(SandboxGoneClientError):
            await client.call(sandbox_id, CallRequest.model_validate(CALL))
    assert response.status_code == 410
    assert world.docker.by_id[sandbox_id].removed


# --- the pool ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_calls_never_get_a_daemon_uid_from_the_pool(world):
    sandbox_id = await world.create([_daemon("web")])
    for _ in range(3):
        assert (await world.call(sandbox_id)).status_code == 200
    assert world.script.calls
    assert all(SERVICE_CALL_UID_MIN <= c["uid"] <= SERVICE_CALL_UID_MAX for c in world.script.calls)
    assert all(uid < SERVICE_DAEMON_UID_MIN for uid in world.script.cleanups)


# --- a call that waits for a daemon is busy, for the idle sweep --------------------------------


@pytest.mark.asyncio
async def test_the_idle_sweep_never_removes_a_sandbox_a_call_is_waiting_in(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    body = {
        "max_concurrent_calls": 2,
        "memory_mib": 1024,
        "daemons": [_daemon("web", ready={"port": 8888, "timeout_seconds": 300})],
    }
    created = await world.http.post("/sandboxes", json={**CREATE, "idle_ttl": 60, "service": body})
    assert created.status_code == 201, created.text
    sandbox_id = created.json()["sandbox_id"]
    answer = asyncio.ensure_future(world.call(sandbox_id, timeout_seconds=200))
    await asyncio.sleep(0.1)
    assert not answer.done()
    world.clock.now += 61  # the daemon is slower than the idle window; the call is still waiting
    assert sandbox_id not in await world.service.sweep()
    world.script.ready[SERVICE_DAEMON_UID_MIN] = True
    assert (await answer).status_code == 200
    # Once nobody waits, the sandbox is idle like any other.
    world.clock.now += 61
    assert sandbox_id in await world.service.sweep()


@pytest.mark.asyncio
async def test_a_call_that_gives_up_waiting_stops_counting_as_busy(world):
    world.script.ready[SERVICE_DAEMON_UID_MIN] = False
    body = {
        "max_concurrent_calls": 2,
        "memory_mib": 1024,
        "daemons": [_daemon("web", ready={"port": 8888, "timeout_seconds": 1})],
    }
    created = await world.http.post("/sandboxes", json={**CREATE, "idle_ttl": 60, "service": body})
    sandbox_id = created.json()["sandbox_id"]
    refused = await world.call(sandbox_id, timeout_seconds=20)
    assert refused.status_code == 409
    assert not world.service.calls.busy(sandbox_id)
    world.clock.now += 61
    assert sandbox_id in await world.service.sweep()


# --- the runner-wide daemon uid pool ------------------------------------------------------


@pytest.mark.asyncio
async def test_two_sandboxes_get_distinct_daemon_uids_and_removal_frees_them(world):
    first = await world.create([_daemon("web")])
    second = await world.create([_daemon("web")])
    await _until(lambda: len(world.script.starts) == 2)
    assert len({s["uid"] for s in world.script.starts}) == 2
    assert (await world.http.delete(f"/sandboxes/{first}")).status_code in (200, 204)
    assert len(world.service.daemons.uids.in_use) == 1
    assert second in world.service.daemons._by_sandbox  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_runner_out_of_daemon_uids_refuses_the_create_and_leaves_no_sandbox(world):
    from backend.sandbox_runner.service_calls import CallUidPool
    from backend.sandbox_runner.service_daemons import DaemonManager

    world.service.daemons = DaemonManager(
        timing=FAST, uid_pool=CallUidPool(SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN)
    )
    await world.create([_daemon("a")])
    response = await world.http.post(
        "/sandboxes",
        json={**CREATE, "service": {"max_concurrent_calls": 2, "daemons": [_daemon("b")]}},
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "daemon_uids_exhausted" and "no free uid" in detail["message"]
    assert len(await world.service.list()) == 1  # the refused one was removed


# --- uids are held until the container is gone, and until adoption has run -----------------


@pytest.mark.asyncio
async def test_a_container_that_cannot_be_removed_keeps_its_daemon_uids_taken(world, monkeypatch):
    from aiodocker.exceptions import DockerError

    from backend.tests.fixtures.subprocess_docker import EmulatedContainer

    sandbox_id = await world.create([_daemon("web")])
    await _until(lambda: world.script.starts)
    real_delete = EmulatedContainer.delete

    async def failing_delete(self, **kwargs):
        raise DockerError(500, "removal failed")

    monkeypatch.setattr(EmulatedContainer, "delete", failing_delete)
    with pytest.raises(DockerError):
        await world.service.remove(sandbox_id)
    assert len(world.service.daemons.uids.in_use) == 1, "the daemon may still run: uid stays taken"
    # Nothing new can be handed that uid meanwhile.
    other = await world.create([_daemon("web")])
    await _until(lambda: len(world.script.starts) == 2)
    assert world.script.starts[-1]["uid"] != world.script.starts[0]["uid"]
    monkeypatch.setattr(EmulatedContainer, "delete", real_delete)
    await world.service.remove(sandbox_id)
    assert len(world.service.daemons.uids.in_use) == 1  # only the second sandbox's
    assert other in world.service.daemons._by_sandbox  # noqa: SLF001


@pytest.mark.asyncio
async def test_no_daemon_sandbox_is_created_while_adoption_could_not_run(world, monkeypatch):
    """Docker unreachable at startup: the fresh pool knows nothing of an older sandbox's daemons'
    uids, so a create with daemons is refused (a sandbox without daemons is not)."""
    fresh = world.make_service()
    app = create_runner_app(token=TOKEN, service=fresh)
    real_list = type(fresh._docker().containers).list  # noqa: SLF001
    down = {"on": True}

    async def list_(self, **params):
        if down["on"]:
            raise OSError("docker unreachable")
        return await real_list(self, **params)

    monkeypatch.setattr(type(fresh._docker().containers), "list", list_)  # noqa: SLF001
    await fresh.adopt_service_sandboxes()
    assert fresh._adopted is False  # noqa: SLF001
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        refused = await http.post(
            "/sandboxes",
            json={**CREATE, "service": {"max_concurrent_calls": 2, "daemons": [_daemon("a")]}},
        )
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "daemon_uids_exhausted"
        assert len(fresh.daemons.uids.in_use) == 0
        down["on"] = False
        allowed = await http.post(
            "/sandboxes",
            json={**CREATE, "service": {"max_concurrent_calls": 2, "daemons": [_daemon("a")]}},
        )
        assert allowed.status_code == 201, allowed.text
    await fresh.daemons.stop_all()


@pytest.mark.asyncio
async def test_a_lost_daemon_sandbox_that_cannot_be_removed_keeps_daemon_creates_refused(
    world, monkeypatch
):
    from aiodocker.exceptions import DockerError

    from backend.tests.fixtures.subprocess_docker import EmulatedContainer

    old = await world.create([_daemon("web")])
    await _until(lambda: world.script.starts)
    fresh = world.make_service()
    real_delete = EmulatedContainer.delete

    async def failing_delete(self, **kwargs):
        raise DockerError(500, "removal failed")

    monkeypatch.setattr(EmulatedContainer, "delete", failing_delete)
    await fresh.adopt_service_sandboxes()
    assert fresh._adopted is False  # noqa: SLF001
    assert not world.docker.by_id[old].removed
    monkeypatch.setattr(EmulatedContainer, "delete", real_delete)
    await fresh.adopt_service_sandboxes()
    assert fresh._adopted is True and world.docker.by_id[old].removed  # noqa: SLF001
