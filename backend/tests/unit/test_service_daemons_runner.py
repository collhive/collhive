"""A service's daemons in the sandbox runner, without Docker: their uids and the reaper's skip
range, the command they run, the loopback exemption of the proxychains config, the container
limits, the log buffer, the ready check, the restart policy and the manager. Docker is a fake
`DaemonHost`; the real kernel behaviour is `test_service_daemons_docker.py`."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field

import pytest
from pydantic_ai.workspaces import WorkspaceUnavailableError

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import (
    DEFAULT_SERVICE_MEMORY_MIB,
    ENVIRONMENT_LABEL_SERVICE_DAEMONS,
    ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
    SERVICE_DAEMON_UID_MAX,
    SERVICE_DAEMON_UID_MIN,
    SERVICE_DAEMON_UID_POOL_SIZE,
    SERVICE_DATA_DIR,
    SERVICE_DATA_ENV,
    SERVICE_PROXYCHAINS_CONF_PATH,
    SERVICE_SANDBOX_PIDS_BASE,
    service_call_memory_bytes,
)
from backend.sandbox_runner.docker_backend import (
    ContainerSpec,
    DockerWorkspaceBackend,
    build_container_create_body,
)
from backend.sandbox_runner.schemas import ServiceDaemon
from backend.sandbox_runner.service_calls import (
    _PROXY_ENV,
    PORT_READY_SCRIPT,
    build_daemon_argv,
    build_ready_argv,
    proxychains_conf,
)
from backend.sandbox_runner.service_daemons import (
    EXHAUSTED,
    READY,
    RESTARTING,
    STARTING,
    STOPPED,
    DaemonManager,
    DaemonNotReadyError,
    DaemonRunner,
    DaemonTiming,
    DaemonUidsExhaustedError,
    LogBuffer,
    daemon_environment,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the port check reads /proc/net"
)


# --- uids and the reaper -------------------------------------------------------------------


def daemon_uid(index: int) -> int:
    return SERVICE_DAEMON_UID_MIN + index


def test_daemon_uids_follow_the_call_pool_with_a_pool_of_their_own():
    assert SERVICE_DAEMON_UID_MIN == SERVICE_CALL_UID_MAX + 1 == 201000
    assert SERVICE_DAEMON_UID_MAX == SERVICE_DAEMON_UID_MIN + SERVICE_DAEMON_UID_POOL_SIZE - 1
    assert SERVICE_DAEMON_UID_MAX == 201999


def test_the_reaper_skips_the_call_pool_and_every_daemon_uid_and_nothing_else():
    low, high = docker_backend._SERVICE_UID_RANGE.split("-")
    assert (int(low), int(high)) == (SERVICE_CALL_UID_MIN, SERVICE_DAEMON_UID_MAX)

    def skipped(uid: int) -> bool:
        # The reaper's own predicate (`_REAP_SCRIPT`), run by the shell it runs in.
        script = (
            'R="$2"; u="$1"; [ "$u" -ge "${R%-*}" ] && [ "$u" -le "${R#*-}" ]'
            " && echo skip || echo reap"
        )
        out = subprocess.run(
            ["/bin/sh", "-c", script, "sh", str(uid), docker_backend._SERVICE_UID_RANGE],
            capture_output=True,
            text=True,
        ).stdout.strip()
        return out == "skip"

    assert "${COLLHIVE_REAP_SKIP_UIDS%-*}" in docker_backend._REAP_SCRIPT
    for uid in (
        SERVICE_CALL_UID_MIN,
        SERVICE_CALL_UID_MAX,
        SERVICE_DAEMON_UID_MIN,
        SERVICE_DAEMON_UID_MAX,
    ):
        assert skipped(uid)
    for uid in (0, 1000, SERVICE_CALL_UID_MIN - 1, SERVICE_DAEMON_UID_MAX + 1):
        assert not skipped(uid)


class _Container:
    id = "c" * 64

    def __init__(self) -> None:
        self.execs: list[dict] = []

    async def exec(self, cmd, **kwargs):
        self.execs.append({"cmd": cmd, **kwargs})
        raise RuntimeError("stop here")


@pytest.mark.asyncio
async def test_a_service_sandbox_reaper_is_told_to_skip_the_daemon_range():
    from backend.constants import SERVICE_RUN_COMMANDS  # noqa: F401 - the module is importable

    spec = _spec(daemons=1)
    backend = DockerWorkspaceBackend(None, max_output_bytes=1024, spec=spec)  # type: ignore[arg-type]
    container = _Container()
    assert await backend._reap(container) is False  # the fake exec fails; we read what it got
    env = container.execs[0]["environment"]
    assert env["COLLHIVE_REAP_SKIP_UIDS"] == f"{SERVICE_CALL_UID_MIN}-{SERVICE_DAEMON_UID_MAX}"


@pytest.mark.asyncio
async def test_a_call_cleanup_can_never_target_a_daemon_uid_and_a_daemon_never_a_call_uid():
    backend = DockerWorkspaceBackend(None, max_output_bytes=1024, spec=_spec(daemons=1))  # type: ignore[arg-type]
    for uid in (SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MAX):
        with pytest.raises(ValueError, match="daemon"):
            await backend.cleanup_uid(uid)
    for uid in (SERVICE_CALL_UID_MIN, SERVICE_CALL_UID_MAX):
        with pytest.raises(ValueError, match="not a daemon uid"):
            await backend.run_daemon(
                ["x"], uid=uid, environment={}, on_output=lambda _b: None, on_started=lambda: None
            )
        with pytest.raises(ValueError, match="not a daemon uid"):
            await backend.stop_daemon_uid(uid, 0.1)
        with pytest.raises(ValueError, match="not a daemon uid"):
            await backend.check_as(["x"], uid=uid, environment={}, timeout=1)


# --- what a daemon runs --------------------------------------------------------------------

TMPDIR = 'rm -rf -- "$TMPDIR" 2>/dev/null; mkdir -m 0700 -- "$TMPDIR" && exec "$@"'


def test_a_daemon_runs_in_the_call_wrapper_with_its_own_process_and_data_limits():
    argv = build_daemon_argv(
        ["/srv/run.sh", "--x"], max_processes=70, memory_mib=300, proxychains=False
    )
    mib300 = 300 * 1024 * 1024
    assert argv == [
        "/usr/bin/prlimit",
        "--nproc=70:70",
        # RLIMIT_DATA (private writable memory), never address space: like a call's.
        f"--data={mib300}:{mib300}",
        "--",
        "/bin/sh",
        "-c",
        TMPDIR,
        "sh",
        "/srv/run.sh",
        "--x",
    ]
    assert not any(a.startswith("--as") for a in argv)


def test_a_daemon_with_network_access_goes_through_proxychains_and_with_storage_gets_umask_007():
    argv = build_daemon_argv(
        ["run"],
        max_processes=5,
        memory_mib=64,
        proxychains=True,
        data_dir=True,
        proxy_env=True,
    )
    assert argv[argv.index("-c") + 1] == _PROXY_ENV + "umask 007 && " + TMPDIR
    assert argv[-5:] == [
        "/usr/bin/proxychains4",
        "-q",
        "-f",
        SERVICE_PROXYCHAINS_CONF_PATH,
        "run",
    ]


def test_the_ready_argv_is_a_port_script_or_a_command_under_the_daemons_limit():
    assert build_ready_argv(None, 8888, 64, uid=201007) == [
        "/bin/sh",
        "-c",
        PORT_READY_SCRIPT,
        "sh",
        "8888",
        "201007",
    ]
    assert build_ready_argv(["curl", "-fs", "http://127.0.0.1:1"], None, 9, uid=201007) == [
        "/usr/bin/prlimit",
        "--nproc=9:9",
        "--",
        "curl",
        "-fs",
        "http://127.0.0.1:1",
    ]
    with pytest.raises(ValueError):
        build_ready_argv(None, None, 1, uid=1)
    with pytest.raises(ValueError):
        build_ready_argv(["x"], 80, 1, uid=1)


def test_the_port_script_sees_the_daemons_own_listener_and_no_one_elses():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        me = os.getuid()  # the listener is this process's

        def ready(p: int, uid: int = me) -> int:
            return subprocess.run(
                ["/bin/sh", "-c", PORT_READY_SCRIPT, "sh", str(p), str(uid)]
            ).returncode

        assert ready(port) == 0
        # A socket of ANY OTHER uid does not count: a call that squats the port is not the daemon.
        assert ready(port, me + 1) == 1
        other = port + 1 if port < 65535 else port - 1
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", other))  # free: nobody listens there
            except OSError:
                pytest.skip("the neighbouring port is taken")
        assert ready(other) == 1


def test_the_environment_is_service_wide_only_and_the_runners_names_win():
    uid = daemon_uid(1)
    env = daemon_environment(uid, {"A": "1", "HOME": "/evil", "TMPDIR": "/evil"}, data_dir=False)
    assert env == {"A": "1", "HOME": "/tmp/call-201001", "TMPDIR": "/tmp/call-201001"}
    data = daemon_environment(uid, None, data_dir=True, data_readonly=True)
    assert data[SERVICE_DATA_ENV] == SERVICE_DATA_DIR and data["COLLHIVE_DATA_READONLY"] == "1"
    assert "COLLHIVE_DATA_READONLY" not in daemon_environment(uid, None, data_dir=True)


def test_the_proxychains_config_sends_loopback_straight_and_keeps_the_rest():
    conf = proxychains_conf("10.213.0.2", 3128).decode().splitlines()
    assert "localnet 127.0.0.0/255.0.0.0" in conf
    assert "localnet 10.213.0.2/255.255.255.255" in conf
    # Before the proxy list, where proxychains reads its directives.
    assert conf.index("localnet 127.0.0.0/255.0.0.0") < conf.index("[ProxyList]")
    assert conf[:3] == ["strict_chain", "proxy_dns", "remote_dns_subnet 224"]
    assert conf[-2:] == ["[ProxyList]", "http 10.213.0.2 3128"]


# --- the container's limits ----------------------------------------------------------------


def _spec(daemons: int = 0, memory: int = 0, procs: int = 0, **overrides) -> ContainerSpec:
    return ContainerSpec(
        image="collhive-env/x:abc",
        environment_id="e",
        session_id="s",
        definition_hash="h",
        runtime="runc",
        idle_ttl=900,
        max_lifetime=3600,
        created_at=1,
        service_max_concurrent_calls=4,
        service_memory_mib=1024,
        service_call_nproc=64,
        service_daemon_count=daemons,
        service_daemon_memory_mib=memory,
        service_daemon_processes=procs,
        **overrides,
    )


def test_the_daemons_memory_and_processes_are_added_on_top_of_the_containers():
    plain = build_container_create_body(_spec())
    body = build_container_create_body(_spec(daemons=2, memory=256 + 512, procs=64 + 100))
    mib = 1024 * 1024
    assert plain["HostConfig"]["Memory"] == 1024 * mib
    assert body["HostConfig"]["Memory"] == body["HostConfig"]["MemorySwap"] == (1024 + 768) * mib
    assert body["HostConfig"]["PidsLimit"] == plain["HostConfig"]["PidsLimit"] + 164
    assert body["Labels"][ENVIRONMENT_LABEL_SERVICE_DAEMONS] == "2"


def test_the_calls_share_is_computed_from_the_services_own_memory_not_the_daemons():
    body = build_container_create_body(_spec(daemons=1, memory=4096, procs=64))
    assert body["Labels"][ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB] == "1024"
    # The runner reads the label (`SandboxService.call`), so each call keeps today's share.
    assert service_call_memory_bytes(4, 1024) == service_call_memory_bytes(
        4, int(body["Labels"][ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB])
    )
    assert body["HostConfig"]["PidsLimit"] > SERVICE_SANDBOX_PIDS_BASE + 4 * 64


def test_a_sandbox_without_daemons_is_built_exactly_as_before():
    body = build_container_create_body(_spec())
    assert ENVIRONMENT_LABEL_SERVICE_DAEMONS not in body["Labels"]
    assert body["HostConfig"]["PidsLimit"] == SERVICE_SANDBOX_PIDS_BASE + 4 * 64
    assert body["HostConfig"]["Memory"] == 1024 * 1024 * 1024
    # Zero daemons with stray sums changes nothing either: the count is what switches it on.
    assert build_container_create_body(_spec(memory=999, procs=999)) == body
    default = build_container_create_body(
        ContainerSpec(**{**_spec().__dict__, "service_memory_mib": None})
    )
    assert default["HostConfig"]["Memory"] == DEFAULT_SERVICE_MEMORY_MIB * 1024 * 1024


def test_the_proxy_env_flag_is_a_label_only_when_set():
    from backend.constants import ENVIRONMENT_LABEL_SERVICE_PROXY_ENV

    assert ENVIRONMENT_LABEL_SERVICE_PROXY_ENV not in build_container_create_body(_spec())["Labels"]
    flagged = build_container_create_body(_spec(service_proxy_env=True))
    assert flagged["Labels"][ENVIRONMENT_LABEL_SERVICE_PROXY_ENV] == "1"


def test_only_a_service_sandbox_can_have_daemons():
    spec = ContainerSpec(**{**_spec(daemons=1).__dict__, "service_max_concurrent_calls": None})
    with pytest.raises(ValueError, match="only a service"):
        build_container_create_body(spec)


# --- the log buffer ------------------------------------------------------------------------


def test_the_log_buffer_keeps_only_the_last_bytes():
    log = LogBuffer(cap=10)
    log.write(b"0123456789")
    log.write(b"abc")
    assert log.tail() == "3456789abc"
    log.write(b"x" * 100)
    assert log.tail() == "x" * 10


def test_a_restart_marker_sits_on_its_own_line_and_survives_in_order():
    log = LogBuffer()
    log.write(b"first run output")
    log.mark("exited with code 1; restarting in 1s")
    log.write(b"second run output\n")
    log.mark("again")
    assert log.tail() == (
        "first run output\n--- exited with code 1; restarting in 1s ---\n"
        "second run output\n--- again ---\n"
    )
    assert log.tail(6) == "gain ---\n"[-6:]


def test_the_log_buffer_decodes_a_cut_character_without_failing():
    log = LogBuffer(cap=4)
    log.write("aé€".encode())  # 1 + 2 + 3 bytes: the cut lands inside a character
    assert isinstance(log.tail(), str)


# --- a fake host and a fake clock ----------------------------------------------------------


@dataclass
class Run:
    exit_code: int | None = 1
    output: bytes = b""
    hold: asyncio.Event | None = None  # None: the run ends at once; an event: it lives until set
    raises: Exception | None = None
    lasts: float = 0.0  # fake seconds the run stays up


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class FakeHost:
    clock: Clock = field(default_factory=Clock)
    scripts: dict[int, list[Run]] = field(default_factory=lambda: defaultdict(list))
    starts: list[dict] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    stops: list[tuple[int, float]] = field(default_factory=list)
    kills: list[int] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    ready_after: dict[int, int] = field(default_factory=dict)  # uid -> checks that fail first
    check_exit: int | None = None

    async def run_daemon(self, argv, *, uid, environment, on_output, on_started):
        self.starts.append({"argv": argv, "uid": uid, "environment": dict(environment)})
        self.events.append(f"start {uid}")
        script = self.scripts[uid]
        run = script.pop(0) if script else Run(exit_code=0, hold=asyncio.Event())
        if run.raises is not None:
            raise run.raises
        on_started()
        if run.output:
            on_output(run.output)
        if run.hold is not None:
            await run.hold.wait()
        self.clock.now += run.lasts
        return run.exit_code

    async def check_as(self, argv, *, uid, environment, timeout):
        self.checks.append({"argv": argv, "uid": uid, "environment": dict(environment)})
        if self.check_exit is not None:
            return self.check_exit
        left = self.ready_after.get(uid, 0)
        if left > 0:
            self.ready_after[uid] = left - 1
            return 1
        return 0

    async def stop_daemon_uid(self, uid, grace):
        self.stops.append((uid, grace))

    async def kill_daemon_uid(self, uid):
        self.kills.append(uid)
        self.events.append(f"kill {uid}")


def _daemon(name="d", **fields) -> ServiceDaemon:
    return ServiceDaemon.model_validate({"name": name, "command": ["run", name], **fields})


async def _settle(times: int = 20) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


def _runner(
    host: FakeHost, daemon: ServiceDaemon, *, timing=None, sleeps=None, index=0, real_time=False
):
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)
        await asyncio.sleep(0)

    uid = daemon_uid(index)
    ready = daemon.ready
    return DaemonRunner(
        daemon,
        uid,
        host,
        argv=["wrapped", *daemon.command],
        ready_argv=None
        if ready is None
        else build_ready_argv(ready.command, ready.port, daemon.max_processes, uid=uid),
        environment={"HOME": "/tmp/h"},
        timing=timing or DaemonTiming(),
        clock=time.monotonic if real_time else host.clock,
        sleep=asyncio.sleep if real_time else sleep,
    )


# --- start, restart, exhaustion ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_daemon_without_a_ready_check_is_ready_once_started_and_gets_its_wrapped_argv():
    host = FakeHost()
    runner = _runner(host, _daemon())
    assert runner.state == STARTING
    runner.start()
    await _settle()
    assert runner.state == READY
    assert host.starts[0]["argv"] == ["wrapped", "run", "d"] and host.starts[0]["uid"] == 201000
    assert host.checks == []
    await runner.wait_ready(0.1)  # does not wait
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_a_failing_daemon_restarts_with_doubling_waits_and_is_exhausted_after_five():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=n, output=f"run {n}\n".encode()) for n in range(1, 6)]
    sleeps: list[float] = []
    runner = _runner(host, _daemon(), sleeps=sleeps)
    runner.start()
    await runner.join()
    assert sleeps == [1, 2, 4, 8]
    assert len(host.starts) == 5
    assert runner.state == EXHAUSTED
    assert runner.restart_count == 4 and runner.last_exit_code == 5
    tail = runner.status().log_tail
    assert "run 1\n--- exited with code 1; restarting in 1s ---\nrun 2" in tail
    assert tail.rstrip().endswith("giving up after 5 failures in a row ---")
    # Nothing restarts an exhausted daemon.
    await _settle()
    assert len(host.starts) == 5


@pytest.mark.asyncio
async def test_the_wait_between_restarts_is_capped():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=1) for _ in range(9)]
    sleeps: list[float] = []
    timing = DaemonTiming(max_failures=9, backoff_cap=5.0)
    runner = _runner(host, _daemon(), timing=timing, sleeps=sleeps)
    runner.start()
    await runner.join()
    assert sleeps == [1, 2, 4, 5, 5, 5, 5, 5]


@pytest.mark.asyncio
async def test_a_run_that_stayed_up_resets_the_count_so_slow_failures_never_exhaust():
    host = FakeHost()
    # Three quick failures, a run that lasts, then three more: never five in a row.
    host.scripts[201000] = [
        Run(exit_code=1),
        Run(exit_code=1),
        Run(exit_code=1),
        Run(exit_code=1, lasts=61.0),
        Run(exit_code=1),
        Run(exit_code=1),
        Run(exit_code=1),
        Run(exit_code=0, hold=asyncio.Event()),
    ]
    sleeps: list[float] = []
    runner = _runner(host, _daemon(), sleeps=sleeps)
    runner.start()
    await _settle(200)
    assert runner.state == READY and len(host.starts) == 8
    # After the long run the wait starts again from one second.
    assert sleeps == [1, 2, 4, 1, 2, 4, 8][: len(sleeps)] and sleeps[3] == 1
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_without_the_reset_the_same_failures_exhaust_it():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=1, lasts=59.0) for _ in range(5)]  # just under stable
    runner = _runner(host, _daemon())
    runner.start()
    await runner.join()
    assert runner.state == EXHAUSTED and len(host.starts) == 5


@pytest.mark.asyncio
async def test_restart_never_stops_after_the_exit_and_never_restarts():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=3, output=b"bye\n")]
    sleeps: list[float] = []
    runner = _runner(host, _daemon(restart="never"), sleeps=sleeps)
    runner.start()
    await runner.join()
    assert runner.state == STOPPED and runner.last_exit_code == 3 and runner.restart_count == 0
    assert sleeps == [] and len(host.starts) == 1
    assert runner.status().log_tail == "bye\n--- exited with code 3 ---\n"


@pytest.mark.asyncio
async def test_a_daemon_that_cannot_be_started_counts_as_a_failure_and_the_log_says_why():
    host = FakeHost()
    host.scripts[201000] = [Run(raises=OSError("no exec")), Run(exit_code=0, hold=asyncio.Event())]
    runner = _runner(host, _daemon(), sleeps=[])
    runner.start()
    await _settle(50)
    assert runner.state == READY and runner.restart_count == 1
    assert "could not start: OSError" in runner.status().log_tail
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_a_sandbox_that_is_gone_ends_the_supervision_without_a_restart():
    host = FakeHost()
    host.scripts[201000] = [Run(raises=WorkspaceUnavailableError("gone"))]
    runner = _runner(host, _daemon())
    runner.start()
    await runner.join()
    assert runner.state == STOPPED and len(host.starts) == 1


@pytest.mark.asyncio
async def test_a_restarting_daemon_reports_restarting_and_its_restart_count():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=2), Run(exit_code=0, hold=asyncio.Event())]
    gate = asyncio.Event()

    async def sleep(_seconds: float) -> None:
        await gate.wait()

    runner = _runner(host, _daemon())
    runner._sleep = sleep
    runner.start()
    await _settle()
    assert runner.state == RESTARTING and runner.restart_count == 0
    assert runner.last_exit_code == 2
    gate.set()
    await _settle()
    assert runner.state == READY and runner.restart_count == 1
    runner.cancel()
    await runner.join()


# --- ready --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_waits_for_the_port_check_to_pass_then_goes():
    host = FakeHost()
    host.ready_after[201000] = 3
    timing = DaemonTiming(ready_poll=0.01)
    daemon = _daemon(ready={"port": 8888, "timeout_seconds": 5})
    runner = _runner(host, daemon, timing=timing, real_time=True)
    runner.start()
    await _settle()
    assert runner.state == STARTING
    await runner.wait_ready(2.0)
    assert runner.state == READY and len(host.checks) == 4
    assert host.checks[0]["argv"][-3:] == ["sh", "8888", str(runner.uid)]
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_a_command_check_runs_as_the_daemon_and_exit_zero_is_ready():
    host = FakeHost()
    daemon = _daemon(ready={"command": ["curl", "-fs", "http://127.0.0.1:1/h"]})
    runner = _runner(host, daemon)
    runner.start()
    await runner.wait_ready(2.0)
    assert host.checks[0]["uid"] == 201000
    assert host.checks[0]["argv"][-3:] == ["curl", "-fs", "http://127.0.0.1:1/h"]
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_a_daemon_that_never_gets_ready_fails_the_call_naming_it_with_its_log():
    host = FakeHost()
    host.check_exit = 1
    host.scripts[201000] = [
        Run(exit_code=0, output=b"starting up...\nstuck\n", hold=asyncio.Event())
    ]
    daemon = _daemon("searxng", ready={"port": 8888, "timeout_seconds": 1})
    timing = DaemonTiming(ready_poll=0.01, ready_slow_poll=0.01)
    runner = _runner(host, daemon, timing=timing, real_time=True)
    runner.start()
    began = time.monotonic()
    with pytest.raises(DaemonNotReadyError) as raised:
        await runner.wait_ready(10.0)
    error = raised.value
    # Its own 1 s timeout ended the wait, not the call's 10 s.
    assert time.monotonic() - began < 5
    assert "not ready after 1 seconds" in str(error)
    assert str(error).startswith("daemon searxng not ready")
    assert error.name == "searxng" and error.state == STARTING
    assert "starting up...\nstuck" in error.log_tail
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_the_calls_own_time_bounds_the_wait_too():
    host = FakeHost()
    host.check_exit = 1
    timing = DaemonTiming(ready_poll=0.01, ready_slow_poll=0.01)
    runner = _runner(
        host, _daemon(ready={"port": 1, "timeout_seconds": 600}), timing=timing, real_time=True
    )
    runner.start()
    with pytest.raises(DaemonNotReadyError, match="the call's time ran out"):
        await runner.wait_ready(0.1)
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_an_exhausted_daemon_fails_the_call_at_once_and_so_does_one_that_never_ran():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=1) for _ in range(5)]
    runner = _runner(host, _daemon(ready={"port": 1}))
    host.check_exit = 1
    runner.start()
    await runner.join()
    with pytest.raises(DaemonNotReadyError, match="keeps exiting") as raised:
        await runner.wait_ready(5.0)
    assert raised.value.state == EXHAUSTED

    host2 = FakeHost()
    host2.check_exit = 1
    host2.scripts[201000] = [Run(exit_code=1, output=b"boom\n")]
    never = _runner(host2, _daemon(restart="never", ready={"port": 1}))
    never.start()
    await never.join()
    with pytest.raises(DaemonNotReadyError, match="exited before it was ready"):
        await never.wait_ready(5.0)


@pytest.mark.asyncio
async def test_a_never_restarted_daemon_that_was_ready_and_then_exited_does_not_block_calls():
    host = FakeHost()
    gone = asyncio.Event()
    host.scripts[201000] = [Run(exit_code=0, hold=gone)]
    runner = _runner(host, _daemon(restart="never"))
    runner.start()
    await _settle()
    assert runner.state == READY
    gone.set()
    await runner.join()
    assert runner.state == STOPPED
    await runner.wait_ready(0.1)  # it was ready once: the author chose that it may exit


# --- the manager --------------------------------------------------------------------------


def _manager(host: FakeHost, timing: DaemonTiming | None = None) -> DaemonManager:
    return DaemonManager(timing=timing or DaemonTiming(ready_poll=0.01))


@pytest.mark.asyncio
async def test_the_manager_starts_each_daemon_as_its_own_uid_with_its_own_environment():
    host = FakeHost()
    manager = _manager(host)
    manager.start(
        "sb1",
        [
            _daemon("a", env={"X": "1"}, max_processes=10),
            _daemon("b", env={"Y": "2"}, max_processes=20),
        ],
        host,
        proxychains=True,
        data_dir=True,
    )
    await _settle()
    by_uid = {s["uid"]: s for s in host.starts}
    assert sorted(by_uid) == [201000, 201001]
    assert by_uid[201000]["environment"]["X"] == "1" and "Y" not in by_uid[201000]["environment"]
    assert by_uid[201001]["environment"]["TMPDIR"] == "/tmp/call-201001"
    assert by_uid[201000]["environment"][SERVICE_DATA_ENV] == SERVICE_DATA_DIR
    assert "--nproc=10:10" in by_uid[201000]["argv"] and "--nproc=20:20" in by_uid[201001]["argv"]
    assert "/usr/bin/proxychains4" in by_uid[201000]["argv"]
    assert [d.name for d in manager.status("sb1")] == ["a", "b"]
    assert manager.has("sb1") and not manager.has("other") and manager.status("other") == []
    await manager.stop("sb1")


@pytest.mark.asyncio
async def test_the_manager_waits_for_every_daemon_but_those_the_caller_skips():
    host = FakeHost()
    host.check_exit = 1  # the checked daemon never gets ready
    manager = _manager(host)
    manager.start(
        "sb",
        [_daemon("plain"), _daemon("slow", ready={"port": 9, "timeout_seconds": 600})],
        host,
        proxychains=False,
        data_dir=False,
    )
    await _settle()
    with pytest.raises(DaemonNotReadyError, match="daemon slow not ready"):
        await manager.wait_ready("sb", 0.1)
    waited = await manager.wait_ready("sb", 0.1, skip=["slow"])
    assert waited >= 0
    assert await manager.wait_ready("nosuch", 1.0) >= 0  # no daemons: nothing to wait for
    await manager.stop("sb")


@pytest.mark.asyncio
async def test_stopping_signals_every_daemon_uid_with_the_grace_and_ends_the_supervision():
    host = FakeHost()
    timing = DaemonTiming(stop_grace=2.5)
    manager = _manager(host, timing)
    manager.start("sb", [_daemon("a"), _daemon("b")], host, proxychains=False, data_dir=False)
    await _settle()
    await manager.stop("sb")
    assert sorted(host.stops) == [(201000, 2.5), (201001, 2.5)]
    assert not manager.has("sb")
    n = len(host.starts)
    await _settle()
    assert len(host.starts) == n  # nothing restarts them


@pytest.mark.asyncio
async def test_dropping_a_sandbox_signals_nothing():
    host = FakeHost()
    manager = _manager(host)
    manager.start("sb", [_daemon("a")], host, proxychains=False, data_dir=False)
    await _settle()
    manager.drop("sb")
    await _settle()
    assert host.stops == [] and not manager.has("sb")


@pytest.mark.asyncio
async def test_stopping_survives_a_host_that_cannot_signal():
    class Broken(FakeHost):
        async def stop_daemon_uid(self, uid, grace):
            raise RuntimeError("container gone")

    host = Broken()
    manager = _manager(host)
    manager.start("sb", [_daemon("a")], host, proxychains=False, data_dir=False)
    await _settle()
    await manager.stop("sb")
    assert not manager.has("sb")


# --- the runner-wide pool of daemon uids ----------------------------------------------------


@pytest.mark.asyncio
async def test_two_sandboxes_never_share_a_daemon_uid_and_a_stop_hands_the_uids_back():
    host = FakeHost()
    manager = _manager(host)
    manager.start("one", [_daemon("a"), _daemon("b")], host, proxychains=False, data_dir=False)
    manager.start("two", [_daemon("a")], host, proxychains=False, data_dir=False)
    await _settle()
    uids = [s["uid"] for s in host.starts]
    assert len(uids) == 3 and len(set(uids)) == 3
    assert all(SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX for uid in uids)
    assert len(manager.uids.in_use) == 3
    await manager.stop("one")
    assert len(manager.uids.in_use) == 3, "stopped is not gone: the uids wait for the removal"
    manager.drop("one")
    assert len(manager.uids.in_use) == 1
    manager.drop("two")
    assert manager.uids.in_use == frozenset() and manager.uids.invariant_holds()


@pytest.mark.asyncio
async def test_a_stopped_sandboxes_uid_is_not_handed_out_before_its_processes_are_signalled():
    host = FakeHost()
    manager = _manager(host)
    manager.start("one", [_daemon("a")], host, proxychains=False, data_dir=False)
    await _settle()
    (uid,) = manager.uids.in_use
    in_use_while_stopping: list[bool] = []

    async def stop_daemon_uid(uid, grace):
        in_use_while_stopping.append(uid in manager.uids.in_use)

    host.stop_daemon_uid = stop_daemon_uid  # type: ignore[method-assign]
    await manager.stop("one")
    assert in_use_while_stopping == [True] and uid in manager.uids.in_use
    manager.drop("one")  # the container is gone
    assert uid not in manager.uids.in_use


@pytest.mark.asyncio
async def test_a_daemon_that_could_not_be_signalled_keeps_its_uid_until_the_container_is_gone():
    host = FakeHost()
    manager = _manager(host)
    manager.start("one", [_daemon("a")], host, proxychains=False, data_dir=False)
    await _settle()
    (uid,) = manager.uids.in_use

    async def stop_daemon_uid(uid, grace):
        raise OSError("docker is down")

    host.stop_daemon_uid = stop_daemon_uid  # type: ignore[method-assign]
    await manager.stop("one")
    assert uid in manager.uids.in_use, "its removal may fail too: a process may still run"
    await manager.stop("one")  # a retried removal stops nothing more and releases nothing
    assert uid in manager.uids.in_use
    manager.drop("one")
    assert manager.uids.in_use == frozenset() and manager.uids.invariant_holds()


@pytest.mark.asyncio
async def test_with_no_free_daemon_uid_nothing_is_started_and_nothing_is_kept():
    from backend.sandbox_runner.service_calls import CallUidPool

    host = FakeHost()
    manager = DaemonManager(
        timing=DaemonTiming(ready_poll=0.01),
        uid_pool=CallUidPool(SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MIN + 1),
    )
    manager.start("one", [_daemon("a")], host, proxychains=False, data_dir=False)
    with pytest.raises(DaemonUidsExhaustedError):
        manager.start("two", [_daemon("a"), _daemon("b")], host, proxychains=False, data_dir=False)
    # The one uid the failed start took is back: a smaller sandbox still fits.
    assert len(manager.uids.in_use) == 1 and not manager.has("two")
    manager.start("three", [_daemon("a")], host, proxychains=False, data_dir=False)
    await _settle()
    assert len({s["uid"] for s in host.starts}) == 2


# --- what a run leaves behind ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_what_a_run_left_behind_is_killed_before_the_daemon_starts_again():
    host = FakeHost()
    host.scripts[201000] = [Run(exit_code=1), Run(exit_code=1)]
    runner = _runner(host, _daemon())
    runner.start()
    await _settle()
    # start, kill the leftovers, (restart wait), start again, kill, then the hold of the third.
    assert host.events[:5] == [
        "start 201000",
        "kill 201000",
        "start 201000",
        "kill 201000",
        "start 201000",
    ]
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
async def test_a_host_that_cannot_kill_the_leftovers_does_not_stop_the_restart():
    class Broken(FakeHost):
        async def kill_daemon_uid(self, uid):
            raise RuntimeError("exec failed")

    host = Broken()
    host.scripts[201000] = [Run(exit_code=1)]
    runner = _runner(host, _daemon())
    runner.start()
    await _settle()
    assert len(host.starts) == 2
    runner.cancel()
    await runner.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy_env", [True, False])
async def test_the_manager_gives_each_daemon_the_proxy_wrapper_only_when_flagged(proxy_env):
    host = FakeHost()
    manager = _manager(host)
    manager.start(
        "sb1",
        [_daemon("a")],
        host,
        proxychains=True,
        proxy_env=proxy_env,
        data_dir=False,
    )
    await _settle()
    (start,) = host.starts
    assert (_PROXY_ENV in start["argv"][start["argv"].index("-c") + 1]) is proxy_env
