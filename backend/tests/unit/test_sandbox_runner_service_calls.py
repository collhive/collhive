"""The runner's service mode and call route without a Docker daemon.

Argv building, the uid pool and the per-sandbox call book, the service-mode
create body, the request schemas, and the call route's outcome mapping, busy
refusal, cleanup/quarantine/fail-closed behaviour over the emulated daemon
with `run_call`/`cleanup_uid` replaced by scripted fakes (the real kernel
isolation is `backend/tests/integration/test_service_calls_docker.py`).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import shutil
import subprocess
import sys

import aiohttp
import httpx
import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from pydantic import ValidationError

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import (
    ENVIRONMENT_CONTAINER_PIDS_LIMIT,
    ENVIRONMENT_CONTAINER_UID,
    ENVIRONMENT_LABEL_SERVICE_MAX_CALLS,
    ENVIRONMENT_LABEL_SERVICE_PROXY_ENV,
    SERVICE_CALL_CLEANUP_FAILURES_MAX,
    SERVICE_CALL_CLEANUP_TOTAL_SECONDS,
    SERVICE_CALL_CLIENT_MARGIN_SECONDS,
    SERVICE_CALL_FSIZE_BYTES,
    SERVICE_CALL_MEMORY_FLOOR_BYTES,
    SERVICE_CALL_NPROC,
    SERVICE_CALL_OUTPUT_MAX_BYTES,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
    SERVICE_PROXYCHAINS_CONF_PATH,
    SERVICE_SANDBOX_PIDS_BASE,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
)
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import (
    SandboxBusyClientError,
    SandboxGoneClientError,
    SandboxRunnerClient,
)
from backend.sandbox_runner.docker_backend import (
    CallRun,
    ContainerSpec,
    DockerWorkspaceBackend,
    SandboxEgress,
    StdinHalfCloseUnsupportedError,
    build_container_create_body,
)
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest
from backend.sandbox_runner.service_calls import (
    _PROXY_ENV,
    CallUidPool,
    ServiceCallBook,
    build_call_argv,
    build_daemon_argv,
    proxy_env_of,
    proxychains_conf,
)
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "service-calls-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
CREATE = {
    "environment_id": ENV_ID,
    "definition_hash": HASH,
    "session_id": "svc-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
}
CALL = {"payload": {"credential": "hunter2-secret"}, "timeout_seconds": 5, "runtime": "python"}


# --- argv, config, pool, book -------------------------------------------------------


PY = ["/opt/collhive/python/bin/python3", "-I", "-m", "collhive._run", "/work/service.py"]
NODE = ["/usr/bin/node", "/opt/collhive/runtime/node/run.mjs", "/work/service.mjs"]
# `--data` is the call's share of the container's memory: none here, the argv builder's
# own default. The wrapper makes the call's private $TMPDIR, then becomes the run command.
LIMIT = [
    "/usr/bin/prlimit",
    "--nproc=64:64",
    f"--fsize={SERVICE_CALL_FSIZE_BYTES}:{SERVICE_CALL_FSIZE_BYTES}",
    "--",
    "/bin/sh",
    "-c",
    'mkdir -m 0700 -- "$TMPDIR" && exec "$@"',
    "sh",
]
CHAINS = ["/usr/bin/proxychains4", "-q", "-f", SERVICE_PROXYCHAINS_CONF_PATH]
# With network access the wrapper first exports the egress proxy variables (see
# `test_the_wrapper_exports_...` for what it does when run).
PROXIED = LIMIT[:-2] + [_PROXY_ENV + LIMIT[-2], "sh"]


@pytest.mark.parametrize(
    ("runtime", "proxychains", "expected"),
    [
        ("python", False, LIMIT + PY),
        ("node", False, LIMIT + NODE),
        ("python", True, LIMIT + CHAINS + PY),
        ("node", True, LIMIT + CHAINS + NODE),
    ],
)
def test_the_argv_is_prlimit_then_proxychains_then_the_run_command_with_its_entry_file(
    runtime, proxychains, expected
):
    assert build_call_argv(runtime, proxychains=proxychains) == expected


def test_list_and_run_commands_share_their_binaries_and_entry_files():
    from backend.constants import SERVICE_LIST_COMMANDS, SERVICE_RUN_COMMANDS

    for runtime in ("python", "node"):
        assert SERVICE_LIST_COMMANDS[runtime][0] == SERVICE_RUN_COMMANDS[runtime][0]
        assert SERVICE_LIST_COMMANDS[runtime][-1] == SERVICE_RUN_COMMANDS[runtime][-1]


def test_an_unknown_runtime_has_no_argv():
    with pytest.raises(ValueError, match="runtime"):
        build_call_argv("ruby", proxychains=False)


def test_the_proxychains_config_names_the_proxy_as_an_ip_literal_with_remote_dns():
    conf = proxychains_conf("10.213.0.2", 3128).decode()
    lines = conf.splitlines()
    assert lines[:3] == ["strict_chain", "proxy_dns", "remote_dns_subnet 224"]
    assert lines[-2:] == ["[ProxyList]", "http 10.213.0.2 3128"]


def test_the_proxychains_config_does_not_tunnel_the_proxy_through_itself():
    conf = proxychains_conf("10.213.0.2", 3128).decode().splitlines()
    assert "localnet 10.213.0.2/255.255.255.255" in conf
    assert "localnet 127.0.0.0/255.0.0.0" in conf
    assert conf.index("localnet 10.213.0.2/255.255.255.255") < conf.index("[ProxyList]")


@pytest.mark.parametrize("host", ["egress-proxy", "::1", "fd00::2", "10.0.0.256", ""])
def test_the_proxychains_config_refuses_a_proxy_host_that_is_not_an_ipv4_literal(host):
    with pytest.raises(ValueError, match="IPv4 literal"):
        proxychains_conf(host, 3128)


def _run_wrapper(
    argv: list[str], conf: str | None, tmp_path, env: dict[str, str]
) -> subprocess.CompletedProcess:
    """Run the argv's `sh -c` wrapper for real, with the proxychains config at a temp path and
    `printenv` as the command, and return the process."""
    conf_path = tmp_path / "proxychains.conf"
    if conf is not None:
        conf_path.write_text(conf)
    script = argv[argv.index("-c") + 1].replace(SERVICE_PROXYCHAINS_CONF_PATH, str(conf_path))
    environment = {"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path / "call"), **env}
    return subprocess.run(
        ["/bin/sh", "-c", script, "sh", "/usr/bin/env"],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def _printed(run: subprocess.CompletedProcess) -> dict[str, str]:
    return dict(line.split("=", 1) for line in run.stdout.splitlines() if "=" in line)


PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")
BYPASS = "localhost,127.0.0.1,::1,127.0.0.0/8"


def _argvs(*, proxychains: bool, proxy_env: bool) -> list[list[str]]:
    return [
        build_call_argv("python", proxychains=proxychains, proxy_env=proxy_env),
        build_daemon_argv(
            ["x"], max_processes=5, memory_mib=64, proxychains=proxychains, proxy_env=proxy_env
        ),
    ]


def test_proxychains_alone_leaves_the_wrapper_as_it_was_and_the_flag_adds_the_export():
    assert build_call_argv("python", proxychains=True) == LIMIT + CHAINS + PY
    assert build_call_argv("python", proxychains=True, proxy_env=True) == PROXIED + CHAINS + PY
    # The flag without network access exports nothing: there is no proxy to name.
    assert build_call_argv("python", proxychains=False, proxy_env=True) == LIMIT + PY


def test_the_wrapper_exports_only_the_https_proxy_variables_and_the_loopback_bypass(tmp_path):
    for argv in _argvs(proxychains=True, proxy_env=True):
        run = _run_wrapper(argv, proxychains_conf("10.213.0.2", 3128).decode(), tmp_path, {})
        assert run.returncode == 0, run.stderr
        seen = _printed(run)
        assert seen["HTTPS_PROXY"] == seen["https_proxy"] == "http://10.213.0.2:3128"
        assert seen["NO_PROXY"] == seen["no_proxy"] == BYPASS
        # Plain http stays on proxychains: an absolute-form request through the proxy would lose
        # `Upgrade` and keep-alive.
        assert "HTTP_PROXY" not in seen and "http_proxy" not in seen
        shutil.rmtree(tmp_path / "call", ignore_errors=True)


def test_what_the_environment_declares_cannot_replace_the_proxy_variables(tmp_path):
    hostile = {
        name: "http://evil:1" for name in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
    }
    for argv in _argvs(proxychains=True, proxy_env=True):
        seen = _printed(
            _run_wrapper(argv, proxychains_conf("10.213.0.2", 3128).decode(), tmp_path, hostile)
        )
        assert seen["HTTPS_PROXY"] == seen["https_proxy"] == "http://10.213.0.2:3128"
        assert seen["NO_PROXY"] == seen["no_proxy"] == BYPASS
        shutil.rmtree(tmp_path / "call", ignore_errors=True)


def test_the_wrappers_own_shell_variables_neither_collide_with_nor_leak_into_the_environment(
    tmp_path,
):
    plain = ("u", "l", "k", "h", "p", "n")
    # Names a daemon's own `env` may well define, and (should one exist as an exported variable)
    # the wrapper's own: the wrapper must neither change the first nor leave a value in the second.
    declared = {**{name: f"mine-{name}" for name in plain}, "_collhive_h": "x", "_collhive_u": "x"}
    for argv in _argvs(proxychains=True, proxy_env=True):
        seen = _printed(
            _run_wrapper(argv, proxychains_conf("10.213.0.2", 3128).decode(), tmp_path, declared)
        )
        assert {name: seen.get(name) for name in plain} == {n: declared[n] for n in plain}
        assert not [name for name in seen if name.startswith("_collhive_")]
        assert seen["HTTPS_PROXY"] == "http://10.213.0.2:3128"
        shutil.rmtree(tmp_path / "call", ignore_errors=True)


def test_a_sandbox_without_the_flag_gets_no_proxy_variable_from_the_runner(tmp_path):
    # With network access but a service of an older context API, and with no network access.
    for proxychains in (True, False):
        for argv in _argvs(proxychains=proxychains, proxy_env=False):
            script = argv[argv.index("-c") + 1]
            assert "PROXY" not in script
            conf = proxychains_conf("10.213.0.2", 3128).decode() if proxychains else None
            seen = _printed(_run_wrapper(argv, conf, tmp_path, {}))
            assert not [name for name in PROXY_NAMES if name in seen]
            shutil.rmtree(tmp_path / "call", ignore_errors=True)


def test_a_config_from_an_older_runner_without_the_proxy_localnet_line_gets_no_variables(tmp_path):
    old = (
        proxychains_conf("10.213.0.2", 3128)
        .decode()
        .replace("localnet 10.213.0.2/255.255.255.255\n", "")
    )
    assert "255.255.255.255" not in old
    for argv in _argvs(proxychains=True, proxy_env=True):
        run = _run_wrapper(argv, old, tmp_path, {})
        assert run.returncode == 0, run.stderr  # the command still runs
        assert not [name for name in PROXY_NAMES if name in _printed(run)]
        shutil.rmtree(tmp_path / "call", ignore_errors=True)


def test_the_wrapper_refuses_to_run_without_the_proxy_line_in_its_config(tmp_path):
    argv = build_call_argv("python", proxychains=True, proxy_env=True)
    run = _run_wrapper(argv, "strict_chain\n[ProxyList]\n", tmp_path, {})
    assert run.returncode == 1 and run.stdout == ""


def test_the_flag_is_read_from_the_sandbox_label_and_a_sandbox_without_it_reads_false():
    label = ENVIRONMENT_LABEL_SERVICE_PROXY_ENV
    assert proxy_env_of({"Labels": {label: "1"}}) is True
    assert proxy_env_of({"Config": {"Labels": {label: "1"}}}) is True
    assert proxy_env_of({"Labels": {"collhive.service_max_concurrent_calls": "2"}}) is False
    assert proxy_env_of({"Labels": {label: "0"}}) is False
    assert proxy_env_of({}) is False


def test_the_uid_pool_is_disjoint_from_the_sandbox_user_and_any_ordinary_uid():
    assert not SERVICE_CALL_UID_MIN <= ENVIRONMENT_CONTAINER_UID <= SERVICE_CALL_UID_MAX
    assert SERVICE_CALL_UID_MIN >= 100_000  # above every id a host or image allocates


def test_the_pool_hands_out_distinct_uids_least_recently_released_first():
    pool = CallUidPool(10, 12)
    first, second = pool.acquire(), pool.acquire()
    assert (first, second) == (10, 11)
    pool.release(first)
    # 12 has been idle the longest; the one just released goes to the back.
    assert pool.acquire() == 12
    assert pool.acquire() == 10
    assert pool.acquire() is None


def test_a_quarantined_uid_is_never_handed_out_until_its_sandbox_is_gone():
    pool = CallUidPool(10, 11)
    uid = pool.acquire()
    pool.quarantine(uid, "sandbox-a")
    assert uid in pool.quarantined and uid not in pool.in_use
    assert pool.acquire() == 11
    assert pool.acquire() is None
    pool.forget_sandbox("sandbox-b")
    assert uid in pool.quarantined
    pool.forget_sandbox("sandbox-a")
    assert uid not in pool.quarantined
    assert pool.acquire() == uid


def test_the_book_refuses_above_the_limit_and_counts_down():
    book = ServiceCallBook()
    assert book.reserve("s", 2) and book.reserve("s", 2)
    assert not book.reserve("s", 2)
    assert book.reserve("other", 2)  # a different sandbox has its own count
    book.finish("s")
    assert book.in_flight("s") == 1 and book.reserve("s", 2)


def test_the_book_counts_failures_in_a_row_and_a_success_resets_them():
    book = ServiceCallBook()
    assert [book.cleanup_failed("s"), book.cleanup_failed("s")] == [1, 2]
    book.cleanup_succeeded("s")
    assert book.cleanup_failed("s") == 1


# --- the create body ------------------------------------------------------------------

SPEC = ContainerSpec(
    image=f"collhive-env/{ENV_ID}:{HASH}",
    environment_id=ENV_ID,
    session_id="svc-1",
    definition_hash=HASH,
    runtime="runc",
    idle_ttl=900,
    max_lifetime=3600,
    created_at=1,
)
KEY = "a" * 32


def _service_spec(**overrides) -> ContainerSpec:
    return ContainerSpec(**{**SPEC.__dict__, "service_max_concurrent_calls": 4, **overrides})


def test_a_service_workspace_is_world_readable_but_an_environments_is_not():
    service = build_container_create_body(_service_spec())["HostConfig"]["Tmpfs"]["/work"]
    environment = build_container_create_body(SPEC)["HostConfig"]["Tmpfs"]["/work"]
    assert "mode=0755" in service and f"uid={ENVIRONMENT_CONTAINER_UID}" in service
    assert "mode=0700" in environment


def test_a_service_body_keeps_every_hardening_setting_and_adds_only_its_own():
    environment = build_container_create_body(SPEC)
    service = build_container_create_body(_service_spec())
    for key in ("CapDrop", "SecurityOpt", "ReadonlyRootfs", "Memory", "NanoCpus", "Init"):
        assert service["HostConfig"][key] == environment["HostConfig"][key]
    assert service["User"] == environment["User"]
    assert service["HostConfig"]["NetworkMode"] == "none"
    assert service["Labels"][ENVIRONMENT_LABEL_SERVICE_MAX_CALLS] == "4"
    assert ENVIRONMENT_LABEL_SERVICE_MAX_CALLS not in environment["Labels"]
    # Room for every concurrent call's nproc on top of a base, so one call's
    # bomb cannot starve the cleanup execs.
    assert service["HostConfig"]["PidsLimit"] == SERVICE_SANDBOX_PIDS_BASE + 4 * SERVICE_CALL_NPROC
    assert environment["HostConfig"]["PidsLimit"] == ENVIRONMENT_CONTAINER_PIDS_LIMIT
    for forbidden in ("Privileged", "Binds", "Devices", "CapAdd", "PortBindings"):
        assert forbidden not in service["HostConfig"]


def test_a_service_sandbox_on_the_proxy_network_gets_no_proxy_variables():
    egress = SandboxEgress(key=KEY, proxy_url="http://egress-proxy:3128")
    service = build_container_create_body(_service_spec(egress=egress))
    environment = build_container_create_body(ContainerSpec(**{**SPEC.__dict__, "egress": egress}))
    assert service["HostConfig"]["NetworkMode"] == f"collhive-sandbox-{KEY}"
    assert not any("PROXY" in item.upper() for item in service["Env"])
    assert any(item.startswith("HTTP_PROXY=") for item in environment["Env"])


def test_a_service_needs_at_least_one_call():
    with pytest.raises(ValueError, match="at least one"):
        build_container_create_body(_service_spec(service_max_concurrent_calls=0))


# --- the request schemas ----------------------------------------------------------------


def test_a_service_with_internet_names_its_egress_rule():
    """An allowlist or public_web; never the environments' implicit default."""
    base = {**CREATE, "internet_access": True, "service": {"max_concurrent_calls": 2}}
    with pytest.raises(ValidationError, match="egress rule"):
        CreateSandboxRequest.model_validate(base)
    web = CreateSandboxRequest.model_validate({**base, "egress": {"kind": "public_web"}})
    assert web.egress is not None and web.egress.kind == "public_web"
    ok = CreateSandboxRequest.model_validate(
        {**base, "egress": {"kind": "allowlist", "entries": ["files.corp.test:445"]}}
    )
    assert ok.service is not None and ok.service.max_concurrent_calls == 2
    # No network at all is fine, and an environment sandbox is unchanged.
    CreateSandboxRequest.model_validate({**CREATE, "service": {"max_concurrent_calls": 1}})
    assert CreateSandboxRequest.model_validate(CREATE).service is None


@pytest.mark.parametrize("calls", [0, 65, -1])
def test_the_concurrent_call_cap_is_bounded(calls):
    with pytest.raises(ValidationError):
        CreateSandboxRequest.model_validate({**CREATE, "service": {"max_concurrent_calls": calls}})


@pytest.mark.parametrize(
    "bad",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": 601},
        {"runtime": "ruby"},
        {"payload": "not an object"},
        {"argv": ["sh"]},  # the caller never names the command
        {"user": "0"},
    ],
)
def test_a_call_request_cannot_name_a_command_or_a_bad_limit(bad):
    with pytest.raises(ValidationError):
        CallRequest.model_validate({**CALL, **bad})


def test_the_stream_half_close_relies_on_aiodocker_internals_pinned_here():
    import aiodocker.stream as stream

    source = inspect.getsource(stream.Stream.close)
    assert "self._resp.connection" in source and "write_eof" in source
    assert "_resp" in inspect.getsource(stream.Stream.write_in)


# --- the route over the emulated daemon with scripted fakes -------------------------------


class Script:
    """What the faked `run_call` / `cleanup_uid` do, and what they saw."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.cleanups: list[int] = []
        self.cleanup_ok = True
        self.result = CallRun(outcome="completed", exit_code=0, stdout='{"ok":true}', stderr="")
        self.raises: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()
        self.original_cleanup = None
        self.original_pool = None


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1_760_000_000.0)
    service = SandboxService(
        EmulatedHandle(docker), runtime="runc", max_output_bytes=64 * 1024, clock=lambda: 1.76e9
    )
    script = Script()

    async def run_call(
        self, argv, *, uid, payload, timeout, max_output, data_dir=False, data_readonly=False
    ):
        script.calls.append(
            {"argv": argv, "uid": uid, "payload": payload, "timeout": timeout, "cap": max_output}
        )
        script.entered.set()
        if script.gate is not None:
            await script.gate.wait()
        if script.raises is not None:
            raise script.raises
        return script.result

    async def cleanup_uid(self, uid):
        script.cleanups.append(uid)
        return script.cleanup_ok

    monkeypatch.setattr(DockerWorkspaceBackend, "run_call", run_call)
    script.original_cleanup = cleanup_uid
    script.original_pool = DockerWorkspaceBackend.pool_uids_in_use
    monkeypatch.setattr(DockerWorkspaceBackend, "cleanup_uid", cleanup_uid)
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:

        async def create(
            calls: int = 2, memory_mib: int | None = None, call_nproc: int | None = None
        ) -> str:
            service = {"max_concurrent_calls": calls}
            if memory_mib is not None:
                service["memory_mib"] = memory_mib
            if call_nproc is not None:
                service["call_nproc"] = call_nproc
            response = await http.post("/sandboxes", json={**CREATE, "service": service})
            assert response.status_code == 201, response.text
            return response.json()["sandbox_id"]

        yield type(
            "World",
            (),
            {
                "http": http,
                "service": service,
                "script": script,
                "docker": docker,
                "create": create,
            },
        )
    await docker.close()


@pytest.mark.asyncio
async def test_a_completed_call_returns_the_document_and_runs_the_built_argv_as_a_pool_uid(world):
    sandbox_id = await world.create()
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["outcome"], body["exit_code"], body["stdout"]) == ("completed", 0, '{"ok":true}')
    assert body["duration_seconds"] >= 0
    (call,) = world.script.calls
    assert SERVICE_CALL_UID_MIN <= call["uid"] <= SERVICE_CALL_UID_MAX
    data = f"--data={service_call_memory_bytes(2)}:{service_call_memory_bytes(2)}"
    assert call["argv"] == [LIMIT[0], LIMIT[1], data, *LIMIT[2:], *PY]
    assert call["payload"] == b'{"credential":"hunter2-secret"}'
    assert call["timeout"] == 5
    # A call has its own output cap, whatever the runner's exec cap (64 KiB here).
    assert call["cap"] == SERVICE_CALL_OUTPUT_MAX_BYTES
    # First use of the uid cleans it before, then it is cleaned after.
    assert world.script.cleanups == [call["uid"], call["uid"]]
    assert world.service.call_uids.in_use == frozenset()
    assert world.service.calls.in_flight(sandbox_id) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["timeout", "output_limit"])
async def test_a_stopped_call_reports_its_outcome_and_the_partial_output(world, outcome):
    world.script.result = CallRun(
        outcome=outcome, exit_code=None, stdout="part", stderr="e" * 20000
    )
    sandbox_id = await world.create()
    body = (await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)).json()
    assert body["outcome"] == outcome and body["exit_code"] is None and body["stdout"] == "part"
    assert len(body["stderr"]) <= 16 * 1024
    # Cleaned all the same: the stop is the cleanup's job.
    assert len(world.script.cleanups) == 2


@pytest.mark.asyncio
async def test_a_nonzero_exit_is_a_completed_call(world):
    world.script.result = CallRun(outcome="completed", exit_code=3, stdout="", stderr="boom")
    sandbox_id = await world.create()
    body = (await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)).json()
    assert (body["outcome"], body["exit_code"], body["stderr"]) == ("completed", 3, "boom")


@pytest.mark.asyncio
async def test_a_sandbox_lost_during_the_call_is_sandbox_destroyed(world):
    from pydantic_ai.workspaces import WorkspaceUnavailableError

    world.script.raises = WorkspaceUnavailableError("the sandbox is gone")
    sandbox_id = await world.create()
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert response.status_code == 200
    assert response.json()["outcome"] == "sandbox_destroyed"
    assert world.service.call_uids.in_use == frozenset()


@pytest.mark.asyncio
async def test_the_cap_is_held_by_the_runner_and_busy_is_a_409_with_a_code(world):
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create(calls=1)
    first = asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
    await world.script.entered.wait()
    second = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "busy"
    assert len(world.script.calls) == 1  # the refused call never ran
    world.script.gate.set()
    assert (await first).json()["outcome"] == "completed"
    # The slot is free again.
    world.script.gate = None
    assert (await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)).status_code == 200


@pytest.mark.asyncio
async def test_a_service_over_the_memory_floor_is_clamped_so_each_call_keeps_its_floor(world):
    """A service saved before the per-call memory floor may allow more calls than the
    container's memory can give the floor each: the runner clamps the cap, never the share."""
    allowed = service_max_concurrent_calls_allowed()
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create(calls=64)
    running = [
        asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
        for _ in range(allowed)
    ]
    for _ in range(100):
        if len(world.script.calls) == allowed:
            break
        await asyncio.sleep(0.01)
    assert len(world.script.calls) == allowed
    over = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert (over.status_code, over.json()["detail"]["code"]) == (409, "busy")
    share = service_call_memory_bytes(allowed)
    assert share >= SERVICE_CALL_MEMORY_FLOOR_BYTES
    assert all(f"--data={share}:{share}" in c["argv"] for c in world.script.calls)
    world.script.gate.set()
    for response in await asyncio.gather(*running):
        assert response.json()["outcome"] == "completed"


@pytest.mark.asyncio
async def test_a_service_with_more_memory_runs_more_calls_each_with_its_share(world):
    """4096 MiB and 8 concurrent calls (more than 2048 MiB carries): all 8 run at once and each
    gets (4096 - 160) / 8 = 492 MiB; the container is created with that memory."""
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create(calls=8, memory_mib=4096)
    running = [
        asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
        for _ in range(8)
    ]
    for _ in range(200):
        if len(world.script.calls) == 8:
            break
        await asyncio.sleep(0.01)
    assert len(world.script.calls) == 8
    over = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert (over.status_code, over.json()["detail"]["code"]) == (409, "busy")
    share = 492 * 1024 * 1024
    assert share == service_call_memory_bytes(8, 4096)
    assert all(f"--data={share}:{share}" in c["argv"] for c in world.script.calls)
    world.script.gate.set()
    for response in await asyncio.gather(*running):
        assert response.json()["outcome"] == "completed"


@pytest.mark.asyncio
async def test_a_call_runs_under_the_threads_its_sandbox_was_made_with(world):
    """A browser service's sandbox carries 256 threads per call, a plain one 64."""
    browser = await world.create(calls=2, memory_mib=2048, call_nproc=256)
    plain = await world.create(calls=2)
    for sandbox_id in (browser, plain):
        assert (
            await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        ).status_code == 200
    first, second = world.script.calls
    assert "--nproc=256:256" in first["argv"] and "--nproc=64:64" not in first["argv"]
    assert "--nproc=64:64" in second["argv"] and "--nproc=256:256" not in second["argv"]


@pytest.mark.asyncio
async def test_concurrent_calls_get_different_uids(world):
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create(calls=2)
    posts = [
        asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
        for _ in range(2)
    ]
    while len(world.script.calls) < 2:
        await asyncio.sleep(0.01)
    uids = {c["uid"] for c in world.script.calls}
    assert len(uids) == 2
    world.script.gate.set()
    await asyncio.gather(*posts)
    await world.service.settle()
    assert world.service.call_uids.in_use == frozenset()


@pytest.mark.asyncio
async def test_the_cap_is_per_sandbox_but_the_uid_pool_is_shared(world):
    world.script.gate = asyncio.Event()
    a, b = await world.create(calls=1), await world.create(calls=1)
    posts = [
        asyncio.ensure_future(world.http.post(f"/sandboxes/{sid}/calls", json=CALL))
        for sid in (a, b)
    ]
    while len(world.script.calls) < 2:
        await asyncio.sleep(0.01)
    # RLIMIT_NPROC is host-wide: two sandboxes never share a uid.
    assert world.script.calls[0]["uid"] != world.script.calls[1]["uid"]
    world.script.gate.set()
    await asyncio.gather(*posts)


@pytest.mark.asyncio
async def test_an_empty_uid_pool_is_busy(world):
    world.service.call_uids = CallUidPool(5, 5)
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create(calls=2)
    first = asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
    await world.script.entered.wait()
    second = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert second.status_code == 409 and second.json()["detail"]["code"] == "busy"
    assert world.service.calls.in_flight(sandbox_id) == 1  # the refused one was not counted
    world.script.gate.set()
    await first


@pytest.mark.asyncio
async def test_an_environment_sandbox_takes_no_calls_and_a_missing_one_is_gone(world):
    created = await world.http.post("/sandboxes", json=CREATE)
    environment_id = created.json()["sandbox_id"]
    refused = await world.http.post(f"/sandboxes/{environment_id}/calls", json=CALL)
    assert refused.status_code == 409 and world.script.calls == []
    gone = await world.http.post(f"/sandboxes/{'0' * 64}/calls", json=CALL)
    assert gone.status_code == 410


@pytest.mark.asyncio
async def test_a_failed_cleanup_after_a_call_quarantines_the_uid_but_returns_the_result(
    world, monkeypatch
):
    world.script.cleanup_ok = True
    sandbox_id = await world.create(calls=2)
    # Pre-clean passes, the cleanup after the call fails.
    results = iter([True, False, *([True] * 20)])

    async def cleanup(self, uid):
        world.script.cleanups.append(uid)
        return next(results)

    monkeypatch.setattr(DockerWorkspaceBackend, "cleanup_uid", cleanup)
    body = (await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)).json()
    assert body["outcome"] == "completed" and body["stdout"] == '{"ok":true}'
    (quarantined,) = world.service.call_uids.quarantined
    assert quarantined == world.script.calls[0]["uid"]
    await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert world.script.calls[1]["uid"] != quarantined


@pytest.mark.asyncio
async def test_repeated_cleanup_failures_destroy_the_sandbox_fail_closed(world):
    world.script.cleanup_ok = False  # every uid is found uncleanable before it runs
    sandbox_id = await world.create(calls=2)
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert response.status_code == 200
    assert response.json()["outcome"] == "sandbox_destroyed"
    assert world.script.calls == []  # nothing ran on an uncleaned uid
    assert len(world.script.cleanups) == SERVICE_CALL_CLEANUP_FAILURES_MAX
    assert (await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)).status_code == 410
    # Removing the sandbox released its quarantined uids.
    assert world.service.call_uids.quarantined == frozenset()


@pytest.mark.asyncio
async def test_the_payload_is_never_logged_or_echoed(world, caplog):
    caplog.set_level(logging.DEBUG)
    sandbox_id = await world.create()
    await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    world.script.result = CallRun(outcome="timeout", exit_code=None, stdout="", stderr="")
    await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    invalid = await world.http.post(
        f"/sandboxes/{sandbox_id}/calls", json={**CALL, "timeout_seconds": -1}
    )
    assert invalid.status_code == 422
    assert "hunter2-secret" not in invalid.text
    assert "hunter2-secret" not in caplog.text


@pytest.mark.asyncio
async def test_a_caller_that_goes_away_does_not_skip_the_cleanup(world):
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create()
    request = asyncio.ensure_future(
        world.service.call(sandbox_id, CallRequest.model_validate(CALL))
    )
    await world.script.entered.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    world.script.gate.set()
    for _ in range(100):
        if world.service.calls.in_flight(sandbox_id) == 0:
            break
        await asyncio.sleep(0.01)
    assert world.service.calls.in_flight(sandbox_id) == 0
    assert world.service.call_uids.in_use == frozenset()
    assert len(world.script.cleanups) == 2


@pytest.mark.asyncio
async def test_the_route_needs_the_token(world):
    sandbox_id = await world.create()
    anonymous = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world.http._transport.app),  # noqa: SLF001
        base_url="http://sandbox-runner",
    )
    async with anonymous:
        assert (
            await anonymous.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        ).status_code == 401


# --- the client ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_client_maps_session_busy_to_its_own_error_still_a_busy_one():
    from backend.sandbox_runner.client import SandboxSessionBusyClientError

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            409, json={"detail": {"code": "session_busy", "message": "previous request"}}
        )

    client = SandboxRunnerClient(
        "http://sandbox-runner:8100", "tok", transport=httpx2.MockTransport(handler)
    )
    request = CallRequest.model_validate(CALL)
    with pytest.raises(SandboxSessionBusyClientError, match="previous request") as raised:
        await client.call("x", request)
    assert isinstance(raised.value, SandboxBusyClientError)  # callers that wait on busy still do
    # A plain busy is not the session one.
    plain = SandboxRunnerClient(
        "http://sandbox-runner:8100",
        "tok",
        transport=httpx2.MockTransport(
            lambda r: httpx2.Response(409, json={"detail": {"code": "busy", "message": "full"}})
        ),
    )
    with pytest.raises(SandboxBusyClientError) as plain_raised:
        await plain.call("x", request)
    assert not isinstance(plain_raised.value, SandboxSessionBusyClientError)


@pytest.mark.asyncio
async def test_the_client_names_a_runner_that_predates_threads_per_call():
    """An older runner refuses the unknown field with a 422 that names it."""
    from backend.sandbox_runner.client import (
        SandboxRunnerPredatesNprocClientError,
        SandboxRunnerRequestError,
    )

    unknown = {
        "detail": [
            {
                "type": "extra_forbidden",
                "loc": ["body", "service", "call_nproc"],
                "msg": "Extra inputs are not permitted",
                "input": 256,
            }
        ]
    }
    other = {"detail": [{"type": "missing", "loc": ["body", "idle_ttl"], "msg": "Field required"}]}
    request = CreateSandboxRequest.model_validate(
        {**CREATE, "service": {"max_concurrent_calls": 3, "call_nproc": 256}}
    )

    out_of_range = {
        "detail": [
            {
                "type": "less_than_equal",
                "loc": ["body", "service", "call_nproc"],
                "msg": "Input should be less than or equal to 512",
                "input": 600,
            }
        ]
    }

    def client(body, name, status=422):
        return SandboxRunnerClient(
            "http://sandbox-runner:8100",
            "tok",
            name=name,
            transport=httpx2.MockTransport(lambda r: httpx2.Response(status, json=body)),
        )

    with pytest.raises(SandboxRunnerPredatesNprocClientError) as raised:
        await client(unknown, "Render box").create_sandbox(request)
    assert str(raised.value) == (
        "The sandbox runner «Render box» predates threads per call; update it to run a service "
        "with more than 64 threads per call."
    )
    # Anything else stays the generic request error: another 422, a current runner's range
    # error on call_nproc, and the same body under another status.
    for body, status in ((other, 422), (out_of_range, 422), (unknown, 400)):
        with pytest.raises(SandboxRunnerRequestError) as generic:
            await client(body, "Render box", status).create_sandbox(request)
        assert not isinstance(generic.value, SandboxRunnerPredatesNprocClientError), (body, status)


@pytest.mark.asyncio
async def test_the_client_maps_busy_and_gone_and_sends_the_request(world):
    seen: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        import json

        seen.append(json.loads(request.content))
        if request.url.path.endswith("/busy/calls"):
            return httpx2.Response(
                409, json={"detail": {"code": "busy", "message": "at the limit"}}
            )
        if request.url.path.endswith("/gone/calls"):
            return httpx2.Response(410, json={"detail": "sandbox gone"})
        return httpx2.Response(
            200,
            json={
                "outcome": "completed",
                "exit_code": 0,
                "stdout": "{}",
                "stderr": "",
                "duration_seconds": 0.5,
            },
        )

    client = SandboxRunnerClient(
        "http://sandbox-runner:8100", "tok", transport=httpx2.MockTransport(handler)
    )
    request = CallRequest.model_validate(CALL)
    done = await client.call("ok", request)
    assert done.outcome == "completed" and done.duration_seconds == 0.5
    assert seen[0] == {
        "payload": {"credential": "hunter2-secret"},
        "timeout_seconds": 5.0,
        "runtime": "python",
    }
    with pytest.raises(SandboxBusyClientError, match="at the limit"):
        await client.call("busy", request)
    with pytest.raises(SandboxGoneClientError):
        await client.call("gone", request)


@pytest.mark.asyncio
async def test_a_create_without_service_or_egress_is_byte_for_byte_unchanged():
    seen: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        import json

        seen.append(json.loads(request.content))
        return httpx2.Response(
            201,
            json={
                "sandbox_id": "a" * 64,
                "environment_id": ENV_ID,
                "session_id": "svc-1",
                "definition_hash": HASH,
                "image": "x",
                "running": True,
                "created_at": 1.0,
                "last_used_at": 1.0,
                "expires_at": 2.0,
                "deadline": 3.0,
            },
        )

    client = SandboxRunnerClient(
        "http://sandbox-runner:8100", "tok", transport=httpx2.MockTransport(handler)
    )
    await client.create_sandbox(CreateSandboxRequest.model_validate(CREATE))
    assert "service" not in seen[0] and "egress" not in seen[0]
    await client.create_sandbox(
        CreateSandboxRequest.model_validate({**CREATE, "service": {"max_concurrent_calls": 3}})
    )
    assert seen[1]["service"] == {"max_concurrent_calls": 3, "memory_mib": 2048}
    # The default threads per call are not sent (an older runner refuses an
    # unknown field); another value is.
    await client.create_sandbox(
        CreateSandboxRequest.model_validate(
            {**CREATE, "service": {"max_concurrent_calls": 3, "call_nproc": 256}}
        )
    )
    assert seen[2]["service"] == {"max_concurrent_calls": 3, "memory_mib": 2048, "call_nproc": 256}


# --- unexpected errors, the answer before the cleanup --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        DockerError(500, "daemon hiccup"),
        aiohttp.ClientConnectionError("connection dropped"),
        RuntimeError("anything at all"),
    ],
)
async def test_an_unexpected_error_mid_call_still_cleans_the_uid(world, error):
    world.script.raises = error
    sandbox_id = await world.create()
    with pytest.raises(type(error)):
        await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    await world.service.settle()
    uid = world.script.calls[0]["uid"]
    # Cleaned before (first use) AND after the failed run, then handed back.
    assert world.script.cleanups == [uid, uid]
    assert world.service.call_uids.in_use == frozenset()
    assert world.service.calls.in_flight(sandbox_id) == 0
    assert world.service.calls.is_clean(sandbox_id, uid)


@pytest.mark.asyncio
async def test_an_unexpected_error_with_a_failing_cleanup_quarantines_the_uid(world):
    world.script.raises = DockerError(500, "daemon hiccup")
    sandbox_id = await world.create()
    results = iter([True, False])  # first-use cleanup passes, the one after fails

    async def cleanup(self, uid):
        world.script.cleanups.append(uid)
        return next(results, True)

    DockerWorkspaceBackend.cleanup_uid = cleanup
    try:
        with pytest.raises(DockerError):
            await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        await world.service.settle()
    finally:
        DockerWorkspaceBackend.cleanup_uid = world.script.original_cleanup
    assert world.script.calls[0]["uid"] in world.service.call_uids.quarantined


@pytest.mark.asyncio
async def test_a_uid_is_not_marked_clean_while_its_call_runs(world):
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create()
    task = asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
    await world.script.entered.wait()
    uid = world.script.calls[0]["uid"]
    assert not world.service.calls.is_clean(sandbox_id, uid)  # any missed path re-cleans it
    world.script.gate.set()
    await task
    await world.service.settle()
    assert world.service.calls.is_clean(sandbox_id, uid)


@pytest.mark.asyncio
async def test_the_answer_is_returned_before_the_cleanup_and_the_slot_is_held_until_it_ends(
    world,
):
    sandbox_id = await world.create(calls=1)
    world.script.cleanup_gate = None
    first_use = True
    cleanup_gate = asyncio.Event()

    async def cleanup(self, uid):
        nonlocal first_use
        world.script.cleanups.append(uid)
        if first_use:
            first_use = False
            return True
        await cleanup_gate.wait()
        return True

    DockerWorkspaceBackend.cleanup_uid = cleanup
    try:
        response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        assert response.status_code == 200 and response.json()["outcome"] == "completed"
        # The answer is out, the cleanup is still running: slot and uid held.
        assert world.service.calls.in_flight(sandbox_id) == 1
        busy = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        assert busy.status_code == 409 and busy.json()["detail"]["code"] == "busy"
        assert world.service.call_uids.in_use != frozenset()
        cleanup_gate.set()
        await world.service.settle()
    finally:
        DockerWorkspaceBackend.cleanup_uid = world.script.original_cleanup
    assert world.service.calls.in_flight(sandbox_id) == 0
    assert world.service.call_uids.in_use == frozenset()


@pytest.mark.asyncio
async def test_a_sandbox_that_cannot_be_reached_does_not_leak_the_slot(world, monkeypatch):
    from backend.sandbox_runner.docker_backend import DockerUnavailableError

    sandbox_id = await world.create(calls=1)

    def broken(self, sandbox_id):
        raise DockerUnavailableError("no daemon")

    monkeypatch.setattr(SandboxService, "_backend", broken)
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert response.status_code == 503
    await world.service.settle()
    assert world.service.calls.in_flight(sandbox_id) == 0


@pytest.mark.asyncio
async def test_the_idle_window_never_ends_a_sandbox_with_a_call_in_flight(world):
    clock = {"now": 1.76e9}
    world.service.book.clock = lambda: clock["now"]
    world.script.gate = asyncio.Event()
    sandbox_id = await world.create(calls=1)
    task = asyncio.ensure_future(world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL))
    await world.script.entered.wait()
    clock["now"] += 900 + 100  # past the idle ttl (900), before max lifetime (3600)
    assert await world.service.sweep() == []
    assert (await world.http.get("/sandboxes")).json()["sandboxes"][0]["running"]
    clock["now"] += 4000  # past the max lifetime: that still ends it
    assert await world.service.sweep() == [sandbox_id]
    world.script.gate.set()
    await task


def test_a_connection_that_cannot_half_close_is_refused_loudly():
    class Transport:
        def __init__(self, can: bool) -> None:
            self.can = can

        def can_write_eof(self) -> bool:
            return self.can

    class Stream:
        def __init__(self, transport) -> None:
            connection = type("C", (), {"transport": transport})()
            self._resp = type("R", (), {"connection": connection})()

    DockerWorkspaceBackend._require_half_close(Stream(Transport(True)))
    with pytest.raises(StdinHalfCloseUnsupportedError, match="half-close"):
        DockerWorkspaceBackend._require_half_close(Stream(Transport(False)))


@pytest.mark.asyncio
async def test_a_half_close_refusal_is_a_clear_503_not_a_timeout(world):
    world.script.raises = StdinHalfCloseUnsupportedError("cannot half-close stdin")
    sandbox_id = await world.create()
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert response.status_code == 503 and "half-close" in response.json()["detail"]
    await world.service.settle()
    assert world.service.call_uids.in_use == frozenset()


@pytest.mark.asyncio
async def test_a_failed_delete_keeps_the_sandboxs_call_state(world, monkeypatch):
    sandbox_id = await world.create()
    world.service.calls.reserve(sandbox_id, 5)
    world.service.call_uids.quarantine(world.service.call_uids.acquire(), sandbox_id)

    async def failing_delete(self, **kwargs):
        raise DockerError(500, "daemon down")

    monkeypatch.setattr(type(world.docker.by_id[sandbox_id]), "delete", failing_delete)
    with pytest.raises(DockerError):
        await world.service.remove(sandbox_id)
    assert world.service.calls.in_flight(sandbox_id) == 1
    assert world.service.call_uids.quarantined != frozenset()
    monkeypatch.undo()


def test_the_client_margin_covers_the_pre_call_cleanups():
    assert SERVICE_CALL_CLIENT_MARGIN_SECONDS >= (
        SERVICE_CALL_CLEANUP_FAILURES_MAX * SERVICE_CALL_CLEANUP_TOTAL_SECONDS
    )


# --- the pool invariant, a gone sandbox, a Docker that is down at start ---------


def test_a_quarantined_never_acquired_uid_is_not_handed_out_or_held_twice():
    pool = CallUidPool(200000, 200004)
    pool.quarantine(200000, "A")  # a leftover found by adoption, never acquired
    taken = [pool.acquire() for _ in range(2)]
    pool.release(taken[0])
    pool.forget_sandbox("A")
    handed = [pool.acquire() for _ in range(5)]
    assert 200000 in handed and len(set(handed[:5]) - {None}) == len([h for h in handed if h])
    assert sorted(h for h in handed if h) == sorted(set(h for h in handed if h))  # no repeats
    assert pool.invariant_holds()


def test_the_pool_invariant_holds_after_every_operation_of_a_random_sequence():
    rng = random.Random(947)
    pool = CallUidPool(10, 19)
    held: list[int] = []
    sandboxes = ["a", "b", "c"]
    for _ in range(3000):
        op = rng.choice(["acquire", "release", "quarantine_held", "quarantine_any", "forget"])
        if op == "acquire":
            uid = pool.acquire()
            if uid is not None:
                assert uid not in held and uid not in pool.quarantined
                held.append(uid)
        elif op == "release" and held:
            pool.release(held.pop(rng.randrange(len(held))))
        elif op == "quarantine_held" and held:
            pool.quarantine(held.pop(rng.randrange(len(held))), rng.choice(sandboxes))
        elif op == "quarantine_any":
            pool.quarantine(rng.randint(8, 21), rng.choice(sandboxes))  # incl. never acquired
            held = [h for h in held if h in pool.in_use]
        elif op == "forget":
            pool.forget_sandbox(rng.choice(sandboxes))
        assert pool.invariant_holds(), op
        assert set(held) == pool.in_use
        assert not (pool.in_use & pool.quarantined) and not (pool.free & pool.quarantined)


@pytest.mark.asyncio
async def test_a_cleanup_that_fails_after_its_sandbox_was_deleted_leaks_no_uid(world):
    sandbox_id = await world.create()
    results = iter([True])  # the first-use cleanup passes

    gate = asyncio.Event()

    async def cleanup(self, uid):
        world.script.cleanups.append(uid)
        if next(results, None):
            return True
        await gate.wait()
        return False  # the post-call cleanup fails ...

    DockerWorkspaceBackend.cleanup_uid = cleanup
    try:
        response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
        assert response.status_code == 200
        # ... because the backend deleted the sandbox right after the answer.
        assert (await world.http.delete(f"/sandboxes/{sandbox_id}")).status_code == 200
        gate.set()
        await world.service.settle()
    finally:
        DockerWorkspaceBackend.cleanup_uid = world.script.original_cleanup
    assert world.service.call_uids.quarantined == frozenset()
    assert world.service.call_uids.in_use == frozenset()
    assert world.service.call_uids.invariant_holds()
    assert world.service.calls.cleanup_failed(sandbox_id) == 1  # no stale count survived


@pytest.mark.asyncio
async def test_docker_down_at_start_does_not_fail_the_runner_and_the_sweep_retries(world):
    attempts = {"n": 0}
    original = world.service._docker  # noqa: SLF001

    class Down:
        class containers:  # noqa: N801
            @staticmethod
            async def list(**kwargs):
                raise DockerError(900, "cannot connect")

    def flaky():
        attempts["n"] += 1
        return Down if attempts["n"] <= 1 else original()

    world.service._docker = flaky  # noqa: SLF001
    await world.service.adopt_service_sandboxes()  # must not raise
    assert world.service._adopted is False  # noqa: SLF001
    await world.service.sweep()  # Docker is back: the sweep runs the adoption
    assert world.service._adopted is True  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_ok", [True, False])
async def test_an_adoption_cleanup_never_shares_its_uid_with_a_live_call(world, cleanup_ok):
    """The adoption claims a uid while it cleans it; a call that starts
    meanwhile is handed a DIFFERENT one, and the adoption's outcome (released
    or quarantined) never frees a uid a call holds."""
    sandbox_id = await world.create(calls=2)
    other = await world.create(calls=2)
    pool = world.service.call_uids
    leftover = SERVICE_CALL_UID_MIN  # the lowest = the next one a call would get
    parked, resume = asyncio.Event(), asyncio.Event()

    async def pool_uids(self):
        return [leftover] if self._ref.id == sandbox_id else []

    async def cleanup(self, uid):
        world.script.cleanups.append(uid)
        if uid == leftover and not parked.is_set():
            parked.set()
            await resume.wait()
            return cleanup_ok
        return True

    DockerWorkspaceBackend.pool_uids_in_use = pool_uids
    DockerWorkspaceBackend.cleanup_uid = cleanup
    holders: list[int] = []
    try:
        adopting = asyncio.ensure_future(world.service.adopt_service_sandboxes())
        await parked.wait()
        assert leftover in pool.in_use  # claimed for the cleanup
        world.script.gate = asyncio.Event()
        call = asyncio.ensure_future(world.http.post(f"/sandboxes/{other}/calls", json=CALL))
        while not world.script.calls:
            await asyncio.sleep(0.01)
        holders.append(world.script.calls[0]["uid"])
        assert holders[0] != leftover and pool.invariant_holds()
        resume.set()
        await adopting
        assert pool.invariant_holds()
        # The call still holds its uid; the adoption's result did not touch it.
        assert holders[0] in pool.in_use and holders[0] not in pool.quarantined
        assert (leftover in pool.quarantined) == (not cleanup_ok)
        assert (leftover in pool.free) == cleanup_ok
        world.script.gate.set()
        await call
        await world.service.settle()
    finally:
        DockerWorkspaceBackend.pool_uids_in_use = world.script.original_pool
        DockerWorkspaceBackend.cleanup_uid = world.script.original_cleanup
    assert pool.invariant_holds() and pool.in_use == frozenset()


def test_take_claims_only_a_free_uid():
    pool = CallUidPool(10, 12)
    assert pool.take(11) and not pool.take(11)  # now in use
    pool.quarantine(12, "A")
    assert not pool.take(12) and not pool.take(99)
    assert pool.invariant_holds()


# --- runner identity: a runner acts only on its own sandboxes ------------------------------------


def test_the_runner_id_is_a_validated_slug_with_a_default(monkeypatch):
    from backend.sandbox_runner.config import (
        SandboxRunnerConfigError,
        check_runner_id,
        resolve_runner_id,
        runner_owns,
    )

    monkeypatch.delenv("SANDBOX_RUNNER_ID", raising=False)
    assert resolve_runner_id() == "default"
    monkeypatch.setenv("SANDBOX_RUNNER_ID", "")
    assert resolve_runner_id() == "default"  # empty = unset
    monkeypatch.setenv("SANDBOX_RUNNER_ID", "dev-2")
    assert resolve_runner_id() == "dev-2"
    for bad in ("Dev", "-x", "a b", "a_b", "x" * 64, "é"):
        monkeypatch.setenv("SANDBOX_RUNNER_ID", bad)
        with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_ID"):
            resolve_runner_id()
    assert check_runner_id("x" * 63)
    # Ownership: no label = the default runner's (upgrade path).
    assert runner_owns({}, "default") and runner_owns(None, "default")
    assert not runner_owns({}, "dev-2")
    assert runner_owns({"collhive.runner_id": "dev-2"}, "dev-2")
    assert not runner_owns({"collhive.runner_id": "dev-2"}, "default")


def test_every_sandbox_carries_its_runners_label():
    body = build_container_create_body(ContainerSpec(**{**SPEC.__dict__, "runner_id": "dev-2"}))
    assert body["Labels"]["collhive.runner_id"] == "dev-2"
    with pytest.raises(ValueError, match="runner_id"):
        build_container_create_body(ContainerSpec(**{**SPEC.__dict__, "runner_id": " "}))


@pytest.mark.asyncio
async def test_a_runner_sees_sweeps_and_reaches_only_its_own_sandboxes(world):
    mine = await world.create()
    other_service = SandboxService(
        world.service._handle,  # noqa: SLF001 - the same daemon
        runtime="runc",
        max_output_bytes=64 * 1024,
        clock=lambda: 1.76e9 + 2_000,  # past the idle window, before the 3600 s deadline
        runner_id="someone-else",
    )
    # The other runner lists none of it, cannot reach it, cannot remove it ...
    assert await other_service.list() == []
    assert await other_service.sweep() == []
    assert await other_service.remove(mine) is False
    with pytest.raises(Exception, match="gone"):
        await other_service.exec(mine, ["echo", "x"], 5)
    await other_service.adopt_service_sandboxes()  # touches nothing of mine
    assert mine in world.docker.by_id
    # ... while its own sweep does remove what is past its lease.
    assert (
        world.docker.by_id[mine].config["Labels"]["collhive.runner_id"] == world.service.runner_id
    )
    world.service.book.clock = lambda: 1.76e9 + 10_000
    assert await world.service.sweep() == [mine]


@pytest.mark.asyncio
async def test_a_sandbox_made_before_runner_ids_belongs_to_the_default_runner(world):
    sandbox_id = await world.create()
    del world.docker.by_id[sandbox_id].config["Labels"]["collhive.runner_id"]  # a pre-upgrade one
    default = SandboxService(
        world.service._handle,  # noqa: SLF001
        runtime="runc",
        max_output_bytes=64 * 1024,
        clock=lambda: 1.76e9 + 4_000,
    )  # runner_id defaults to "default"
    assert [s.sandbox_id for s in await default.list()] == [sandbox_id]
    assert await default.sweep() == [sandbox_id]  # it keeps sweeping the old ones


@pytest.mark.asyncio
async def test_the_network_sweep_lists_only_this_runners_networks(world):
    from ipaddress import IPv4Network

    from backend.sandbox_runner.config import EgressSettings
    from backend.sandbox_runner.egress import SandboxNetworks

    def network(name: str, key: str, runner: str | None) -> dict:
        labels = {"collhive.managed": "true", "collhive.sandbox_network": key}
        if runner is not None:
            labels["collhive.runner_id"] = runner
        return {"Name": name, "Labels": labels, "Internal": True}

    for name, key, runner in (
        ("collhive-sandbox-" + "a" * 32, "a" * 32, "mine"),
        ("collhive-sandbox-" + "b" * 32, "b" * 32, "theirs"),
        ("collhive-sandbox-" + "c" * 32, "c" * 32, None),  # pre-upgrade: the default runner's
    ):
        await world.docker.networks.create(network(name, key, runner))
    settings = EgressSettings(
        proxy_container=None,
        proxy_url="http://egress-proxy:3128",
        pool=IPv4Network("10.213.0.0/16"),
    )

    async def keys(runner_id: str) -> set[str]:
        networks = SandboxNetworks(world.service._handle, settings, lambda: 0.0, runner_id)  # noqa: SLF001
        return {n["Labels"]["collhive.sandbox_network"][0] for n in await networks.list_networks()}

    assert await keys("mine") == {"a"}
    assert await keys("theirs") == {"b"}
    assert await keys("default") == {"c"}


# --- a runner whose id changed: the deadline rule and the warning ---------------------


def _other(world, now: float, rules_file=None) -> SandboxService:
    from ipaddress import IPv4Network

    from backend.sandbox_runner.config import EgressSettings

    egress = (
        None
        if rules_file is None
        else EgressSettings(
            proxy_container=None,
            proxy_url="http://egress-proxy:3128",
            pool=IPv4Network("10.213.0.0/16"),
            rules_file=rules_file,
        )
    )
    return SandboxService(
        world.service._handle,  # noqa: SLF001 - the same daemon
        egress=egress,
        runtime="runc",
        max_output_bytes=64 * 1024,
        clock=lambda: now,
        runner_id="the-new-id",
    )


@pytest.mark.asyncio
async def test_any_runner_removes_a_foreign_sandbox_only_past_its_label_deadline(world):
    sandbox_id = await world.create()  # created at 1.76e9, max lifetime 3600
    assert await _other(world, 1.76e9 + 3599).sweep() == []  # idle long ago, deadline not yet
    assert not world.docker.by_id[sandbox_id].removed
    assert await _other(world, 1.76e9 + 3600).sweep() == [sandbox_id]
    assert world.docker.by_id[sandbox_id].removed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label", ["collhive.max_lifetime", "collhive.created_at", "collhive.idle_ttl"]
)
async def test_a_foreign_sandbox_without_readable_lease_labels_is_never_touched(
    world, label, caplog
):
    sandbox_id = await world.create()
    del world.docker.by_id[sandbox_id].config["Labels"][label]
    caplog.set_level(logging.INFO)
    other = _other(world, 1.76e9 + 10**7)  # centuries past any deadline
    assert await other.sweep() == []
    assert not world.docker.by_id[sandbox_id].removed
    assert "lease labels are unreadable" in caplog.text
    caplog.clear()
    await other.sweep()
    assert "lease labels are unreadable" not in caplog.text  # logged once


@pytest.mark.asyncio
async def test_a_foreign_network_is_closed_when_its_sandbox_is_gone_not_before(world, tmp_path):
    from backend.sandbox_runner.docker_backend import ContainerSpec  # noqa: F401

    key = "d" * 32
    await world.docker.networks.create(
        {
            "Name": f"collhive-sandbox-{key}",
            "Internal": True,
            "Labels": {
                "collhive.managed": "true",
                "collhive.runner_id": "old-id",
                "collhive.sandbox_network": key,
                "collhive.created_at": "1760000000",
            },
        }
    )
    rules = tmp_path / "rules.json"
    other = _other(world, 1.76e9 + 1_000, rules)
    # A foreign sandbox before its deadline still names the network: kept.
    sandbox_id = await world.create()
    world.docker.by_id[sandbox_id].config["Labels"]["collhive.sandbox_network"] = key
    await other.sweep()
    assert f"collhive-sandbox-{key}" in {n.name for n in world.docker.networks.live()}
    # Past the deadline the sandbox is removed and the network goes with it.
    later = _other(world, 1.76e9 + 4_000, rules)
    await later.sweep()
    assert world.docker.by_id[sandbox_id].removed
    assert f"collhive-sandbox-{key}" not in {n.name for n in world.docker.networks.live()}


@pytest.mark.asyncio
async def test_foreign_sandboxes_are_warned_about_at_start_and_then_once_per_interval(
    world, caplog, monkeypatch
):
    import backend.sandbox_runner.sandboxes as sandboxes_module

    monkeypatch.setattr(sandboxes_module, "SANDBOX_RUNNER_FOREIGN_WARN_INTERVAL_SECONDS", 600.0)
    await world.create()
    await world.create()
    now = {"t": 1.76e9 + 100}
    other = SandboxService(
        world.service._handle,  # noqa: SLF001
        runtime="runc",
        max_output_bytes=64 * 1024,
        clock=lambda: now["t"],
        runner_id="the-new-id",
    )
    caplog.set_level(logging.WARNING)

    def warnings() -> list[str]:
        return [r.getMessage() for r in caplog.records if "does not own" in r.getMessage()]

    await other.sweep()
    (text,) = warnings()
    assert f"{world.service.runner_id!r}: 2 sandbox(es)" in text and "'the-new-id'" in text
    assert "orphaned" in text and "SANDBOX_RUNNER_ID" in text
    await other.sweep()
    now["t"] += 599
    await other.sweep()
    assert len(warnings()) == 1  # at most once per interval
    now["t"] += 2
    await other.sweep()
    assert len(warnings()) == 2


@pytest.mark.asyncio
async def test_no_warning_when_nothing_foreign_exists(world, caplog):
    caplog.set_level(logging.WARNING)
    await world.service.sweep()
    assert not [r for r in caplog.records if "does not own" in r.getMessage()]


def _label_as_networked(world, sandbox_id: str, *, proxy_env: bool) -> None:
    """Make the emulated sandbox one with network access (and, with *proxy_env*, a service of
    context API 3), as its labels say: what a call reads back from the sandbox."""
    from backend.constants import ENVIRONMENT_LABEL_SANDBOX_NETWORK

    labels = world.docker.by_id[sandbox_id].config["Labels"]
    labels[ENVIRONMENT_LABEL_SANDBOX_NETWORK] = "k1"
    if proxy_env:
        labels[ENVIRONMENT_LABEL_SERVICE_PROXY_ENV] = "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy_env", [True, False])
async def test_a_call_runs_with_the_proxy_wrapper_only_when_the_sandbox_is_labelled(
    world, proxy_env
):
    sandbox_id = await world.create()
    _label_as_networked(world, sandbox_id, proxy_env=proxy_env)
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    assert response.status_code == 200, response.text
    (call,) = world.script.calls
    assert CHAINS[0] in call["argv"]  # a networked sandbox always runs under proxychains
    script = call["argv"][call["argv"].index("-c") + 1]
    assert (_PROXY_ENV in script) is proxy_env
