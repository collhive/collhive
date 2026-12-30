"""The runner's supervision of a service's daemons.

A daemon is a long-running process of a service, started with the service's sandbox and kept up
between calls (context API 3). The runner runs it from OUTSIDE, as it runs calls: a detached
`docker exec` as the daemon's own uid (one per live daemon, from the runner-wide pool
`SERVICE_DAEMON_UID_MIN`..`MAX`, outside the call pool), wrapped like a call
(`service_calls.build_daemon_argv`). Nothing runs as root in the container and there is no
supervisor inside it.

`DaemonRunner` is one daemon's life in this process's memory: start, the ready check, the watch
(the exec ends: restart in place with a growing wait, up to a count of failures in a row, then
`exhausted`), and a ring buffer of its combined output (`SERVICE_DAEMON_LOG_BUFFER_BYTES`, never
stored). `DaemonManager` holds the daemons of every sandbox and answers the two questions the
rest of the runner has: may a call run now (`wait_ready`), and what is each daemon doing
(`status`). Docker is behind `DaemonHost`, so all of it is testable with a fake.

A daemon never renews its sandbox's lease: its output and its restarts are not use.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic_ai.workspaces import WorkspaceUnavailableError

from backend.constants import (
    SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS,
    SERVICE_DAEMON_LOG_BUFFER_BYTES,
    SERVICE_DAEMON_MAX_CONSECUTIVE_FAILURES,
    SERVICE_DAEMON_READY_CHECK_TIMEOUT_SECONDS,
    SERVICE_DAEMON_READY_POLL_SECONDS,
    SERVICE_DAEMON_READY_SLOW_POLL_SECONDS,
    SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS,
    SERVICE_DAEMON_RESTART_BACKOFF_BASE_SECONDS,
    SERVICE_DAEMON_RESTART_BACKOFF_CAP_SECONDS,
    SERVICE_DAEMON_STABLE_SECONDS,
    SERVICE_DAEMON_STOP_GRACE_SECONDS,
    SERVICE_DAEMON_UID_MAX,
    SERVICE_DAEMON_UID_MIN,
    SERVICE_DATA_DIR,
    SERVICE_DATA_ENV,
    SERVICE_DATA_READONLY_ENV,
    WORKSPACE_DAEMON_CHECK_DIR,
    service_call_tmpdir,
)
from backend.sandbox_runner.schemas import ServiceDaemon
from backend.sandbox_runner.service_calls import (
    CallUidPool,
    build_daemon_argv,
    build_ready_argv,
    build_workspace_daemon_argv,
    build_workspace_ready_argv,
)

logger = logging.getLogger(__name__)

DaemonState = Literal["starting", "ready", "restarting", "exhausted", "stopped"]
STARTING: DaemonState = "starting"
READY: DaemonState = "ready"
RESTARTING: DaemonState = "restarting"
EXHAUSTED: DaemonState = "exhausted"
STOPPED: DaemonState = "stopped"

Clock = Callable[[], float]


class DaemonHost(Protocol):
    """What the supervision needs of Docker (`DockerWorkspaceBackend` implements it)."""

    async def run_daemon(
        self,
        argv: list[str],
        *,
        uid: int,
        environment: Mapping[str, str],
        on_output: Callable[[bytes], None],
        on_started: Callable[[], None],
        stdin: bytes | None = None,
    ) -> int | None: ...

    async def check_as(
        self, argv: list[str], *, uid: int, environment: Mapping[str, str], timeout: float
    ) -> int | None: ...

    async def stop_daemon_uid(self, uid: int, grace: float) -> None: ...

    async def kill_daemon_uid(self, uid: int) -> None: ...


@dataclass(frozen=True)
class DaemonTiming:
    """The waits of the supervision; tests shrink them."""

    backoff_base: float = SERVICE_DAEMON_RESTART_BACKOFF_BASE_SECONDS
    backoff_cap: float = SERVICE_DAEMON_RESTART_BACKOFF_CAP_SECONDS
    max_failures: int = SERVICE_DAEMON_MAX_CONSECUTIVE_FAILURES
    stable_seconds: float = SERVICE_DAEMON_STABLE_SECONDS
    ready_poll: float = SERVICE_DAEMON_READY_POLL_SECONDS
    ready_slow_poll: float = SERVICE_DAEMON_READY_SLOW_POLL_SECONDS
    check_timeout: float = SERVICE_DAEMON_READY_CHECK_TIMEOUT_SECONDS
    stop_grace: float = SERVICE_DAEMON_STOP_GRACE_SECONDS


class DaemonNotReadyError(Exception):
    """A call cannot run: *name* is not ready (it did not become ready in time, or it is
    `exhausted`). *log_tail* is the end of its output, for the error the call fails with."""

    def __init__(self, name: str, state: str, reason: str, log_tail: str) -> None:
        super().__init__(f"daemon {name} not ready: {reason}")
        self.name = name
        self.state = state
        self.reason = reason
        self.log_tail = log_tail


@dataclass(frozen=True)
class DaemonStatus:
    name: str
    state: DaemonState
    restart_count: int
    last_exit_code: int | None
    log_tail: str
    # How many times the daemon was started (the first start is 1). A workspace's commands read
    # it in `COLLHIVE_DAEMONS`: a changed number is a daemon whose state was lost.
    generation: int = 0


class LogBuffer:
    """The last *cap* bytes of a daemon's output, restarts marked. Bytes, so a cut in the
    middle of a character only garbles that one (decoded with replacement)."""

    def __init__(self, cap: int = SERVICE_DAEMON_LOG_BUFFER_BYTES) -> None:
        self._cap = cap
        self._data = bytearray()

    def write(self, data: bytes) -> None:
        self._data.extend(data)
        if len(self._data) > self._cap:
            del self._data[: len(self._data) - self._cap]

    def mark(self, text: str) -> None:
        """A line of the runner's own in the log (a restart, a give-up), on a line of its own."""
        prefix = b"" if not self._data or self._data.endswith(b"\n") else b"\n"
        self.write(prefix + f"--- {text} ---\n".encode())

    def tail(self, max_chars: int | None = None) -> str:
        text = bytes(self._data).decode("utf-8", errors="replace")
        return text if max_chars is None else text[-max_chars:]


class DaemonUidsExhaustedError(Exception):
    """The runner has fewer free daemon uids than a new sandbox has daemons."""


def new_daemon_uid_pool() -> CallUidPool:
    """The runner's ONE pool of daemon uids (see `SERVICE_DAEMON_UID_MIN`)."""
    return CallUidPool(SERVICE_DAEMON_UID_MIN, SERVICE_DAEMON_UID_MAX)


def daemon_environment(
    uid: int,
    env: Mapping[str, str] | None,
    *,
    data_dir: bool,
    data_readonly: bool = False,
) -> dict[str, str]:
    """What a daemon's exec gets: what a call gets that is service-wide (HOME and TMPDIR, its
    private directory; the data folder when there is one) and the daemon's own `env`; nothing
    of any employee. The runner's own names win over the daemon's `env`."""
    environment = dict(env or {})
    environment["HOME"] = service_call_tmpdir(uid)
    environment["TMPDIR"] = service_call_tmpdir(uid)
    if data_dir:
        environment[SERVICE_DATA_ENV] = SERVICE_DATA_DIR
        if data_readonly:
            environment[SERVICE_DATA_READONLY_ENV] = "1"
    return environment


class DaemonRunner:
    """One daemon in one sandbox. `start()` once; `stop()` ends the supervision (the process
    itself is stopped through the host, see `DaemonManager.stop`)."""

    def __init__(
        self,
        definition: ServiceDaemon,
        uid: int,
        host: DaemonHost,
        *,
        argv: list[str],
        ready_argv: list[str] | None,
        environment: Mapping[str, str],
        timing: DaemonTiming | None = None,
        clock: Clock = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
        generation_base: int = 0,
        check_environment: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> None:
        self.definition = definition
        # What the daemon reads on its stdin at each start (a workspace's secret settings): held
        # here only, never logged or written anywhere.
        self._stdin = stdin
        self.uid = uid
        self.generation = generation_base
        self._host = host
        self._argv = argv
        self._ready_argv = ready_argv
        self._environment = dict(environment)
        # What the ready check gets (default: the daemon's own). A workspace daemon makes its
        # private directory itself at each start, so its check is given one that exists.
        self._check_environment = dict(check_environment or environment)
        self._timing = timing or DaemonTiming()
        self._clock = clock
        self._sleep = sleep
        self._log = LogBuffer()
        self.state: DaemonState = STARTING
        self.restart_count = 0
        self.last_exit_code: int | None = None
        self._was_ready = False
        # By when the current (or next) run must be ready; the ready timeout counts from each
        # start, so a restarted daemon gets its whole window again.
        self._ready_window = float(
            definition.ready.timeout_seconds
            if definition.ready is not None
            else SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS
        )
        self._ready_deadline = clock() + self._ready_window
        self._changed = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._probe: asyncio.Task | None = None

    @property
    def name(self) -> str:
        return self.definition.name

    # -- state --

    def _set(self, state: DaemonState) -> None:
        self.state = state
        self._notify()

    def _notify(self) -> None:
        # Everyone waiting wakes on the old event; the next waiters get a new one.
        previous, self._changed = self._changed, asyncio.Event()
        previous.set()

    def status(self) -> DaemonStatus:
        return DaemonStatus(
            name=self.name,
            state=self.state,
            restart_count=self.restart_count,
            last_exit_code=self.last_exit_code,
            log_tail=self._log.tail(),
            generation=self.generation,
        )

    def log_tail(self, max_chars: int = SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS) -> str:
        return self._log.tail(max_chars)

    # -- the life --

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.ensure_future(self._supervise())

    def cancel(self) -> None:
        """End the supervision now (no restart). The process is stopped through the host."""
        for task in (self._task, self._probe):
            if task is not None and not task.done():
                task.cancel()
        if self.state not in (EXHAUSTED,):
            self.state = STOPPED
        self._notify()

    async def join(self) -> None:
        tasks = [t for t in (self._task, self._probe) if t is not None]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def force_restart(self) -> None:
        """Restart the daemon on purpose (a force-stop of a command, an admin's action): end
        the supervision, SIGTERM what the uid runs, a short grace, SIGKILL, then start again
        with a new generation. It starts over from nothing: the failures in a row are forgotten
        (an `exhausted` daemon runs again) and this restart counts as none of them."""
        # A call arriving meanwhile waits for the new run: its window starts after the stop (the
        # old run's deadline may long be past, and would refuse the call at once).
        self._ready_deadline = self._clock() + self._timing.stop_grace + self._ready_window
        for task in (self._task, self._probe):
            if task is not None and not task.done():
                task.cancel()
        await self.join()
        self._task = self._probe = None
        # Visible at once: the next call waits for the new run instead of seeing the old state.
        self._set(RESTARTING)
        try:
            await self._host.stop_daemon_uid(self.uid, self._timing.stop_grace)
        except asyncio.CancelledError:
            raise
        except WorkspaceUnavailableError:
            self.cancel()  # the sandbox is gone: nothing to restart
            return
        except Exception as exc:  # noqa: BLE001 - the next run clears the uid again
            logger.info("could not stop daemon %s before its restart: %r", self.name, exc)
        self._log.mark("restarted on purpose")
        self._was_ready = False
        self.restart_count += 1
        self.start()

    async def _supervise(self) -> None:
        failures = 0
        timing = self._timing
        while True:
            started = self._clock()
            self.generation += 1
            self._ready_deadline = started + self._ready_window
            self._set(STARTING)
            if self._ready_argv is not None:
                self._probe = asyncio.ensure_future(self._probe_ready())
            exit_code: int | None = None
            try:
                exit_code = await self._host.run_daemon(
                    self._argv,
                    uid=self.uid,
                    environment=self._environment,
                    on_output=self._log.write,
                    on_started=self._on_started,
                    **({"stdin": self._stdin} if self._stdin else {}),
                )
            except asyncio.CancelledError:
                raise
            except WorkspaceUnavailableError:
                self.cancel()  # the sandbox is gone: nothing to supervise
                return
            except Exception as exc:  # noqa: BLE001 - a daemon that cannot start counts as one that failed
                self._log.mark(f"could not start: {type(exc).__name__}")
                logger.warning("daemon %s could not be started: %r", self.name, exc)
            finally:
                await self._end_probe()
            await self._kill_leftovers()
            self.last_exit_code = exit_code
            if self._clock() - started >= timing.stable_seconds:
                failures = 0
            code_text = "unknown" if exit_code is None else str(exit_code)
            if self.definition.restart == "never":
                self._log.mark(f"exited with code {code_text}")
                self._set(STOPPED)
                return
            failures += 1
            if failures >= timing.max_failures:
                self._log.mark(
                    f"exited with code {code_text}; giving up after {failures} failures in a row"
                )
                self._set(EXHAUSTED)
                return
            delay = min(timing.backoff_base * 2 ** (failures - 1), timing.backoff_cap)
            self._log.mark(f"exited with code {code_text}; restarting in {delay:g}s")
            self._ready_deadline = self._clock() + delay + self._ready_window
            self._set(RESTARTING)
            await self._sleep(delay)
            self.restart_count += 1

    async def _kill_leftovers(self) -> None:
        """The run ended: whatever else it left running as this uid (a child that outlived the
        daemon) goes now, before anything starts again - the uid is the daemon's own. Best
        effort: a sandbox that cannot be reached is the next start's problem."""
        try:
            await self._host.kill_daemon_uid(self.uid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.info("could not clear daemon %s's leftovers: %r", self.name, exc)

    def _on_started(self) -> None:
        if self._ready_argv is None:
            self._was_ready = True
            self._set(READY)

    async def _end_probe(self) -> None:
        probe, self._probe = self._probe, None
        if probe is not None:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)

    async def _probe_ready(self) -> None:
        """Try the ready check until it passes: every `ready_poll` seconds, and past the
        daemon's own timeout (the calls have given up by then) every `ready_slow_poll`, so a
        slow start is still noticed."""
        assert self._ready_argv is not None
        while True:
            try:
                code = await self._host.check_as(
                    self._ready_argv,
                    uid=self.uid,
                    environment=self._check_environment,
                    timeout=self._timing.check_timeout,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a check that cannot run is a check that failed
                code = None
            if code == 0:
                self._was_ready = True
                self._set(READY)
                return
            past = self._clock() >= self._ready_deadline
            await self._sleep(self._timing.ready_slow_poll if past else self._timing.ready_poll)

    # -- what a call waits for --

    def _not_ready(self, reason: str) -> DaemonNotReadyError:
        return DaemonNotReadyError(self.name, self.state, reason, self.log_tail())

    async def wait_ready(self, budget: float) -> None:
        """Return when a call may run: the daemon is ready (a daemon with no check, once
        started). Raise `DaemonNotReadyError` when it is `exhausted`, was never ready and
        `stopped`, did not become ready within its own timeout, or *budget* seconds (the call's
        own remaining time) ran out first. A daemon that `stopped` after having been ready
        (its `restart` is `never`) does not block: the author chose it."""
        end = self._clock() + budget
        while True:
            if self.state == READY:
                return
            if self.state == EXHAUSTED:
                raise self._not_ready("it keeps exiting")
            if self.state == STOPPED:
                if self._was_ready:
                    return
                raise self._not_ready("it exited before it was ready")
            now = self._clock()
            remaining = min(self._ready_deadline, end) - now
            if remaining <= 0:
                if self._ready_deadline <= end:
                    raise self._not_ready(f"not ready after {self._ready_window:g} seconds")
                raise self._not_ready("the call's time ran out waiting for it")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), remaining)


class DaemonManager:
    """Every sandbox's daemons, in this process's memory (a runner restart forgets them: the
    sandboxes that had some are removed at adoption, see `SandboxService`)."""

    def __init__(
        self,
        *,
        timing: DaemonTiming | None = None,
        clock: Clock = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
        uid_pool: CallUidPool | None = None,
    ) -> None:
        # One uid per live daemon, from a pool of the whole runner: `RLIMIT_NPROC` counts a uid
        # host-wide, so two daemons of different sandboxes must never share one.
        self.uids = uid_pool or new_daemon_uid_pool()
        self._timing = timing or DaemonTiming()
        self._clock = clock
        self._sleep = sleep
        self._by_sandbox: dict[str, list[DaemonRunner]] = {}
        self._hosts: dict[str, DaemonHost] = {}
        # The uids of daemons that were stopped but whose container is not known to be gone:
        # they stay taken (a process of one may still run) until `drop`.
        self._pending: dict[str, list[int]] = {}
        # A workspace's generations the commands were last told about (see `claim_restarted`).
        self._told: dict[str, dict[str, int]] = {}
        # The workspaces whose first command has not been through the gate yet (see
        # `claim_first_command`).
        self._awaiting_first_command: set[str] = set()
        # One restart of a sandbox's daemons at a time (see `restart_all`).
        self._restart_locks: dict[str, asyncio.Lock] = {}

    def has(self, sandbox_id: str) -> bool:
        return sandbox_id in self._by_sandbox

    # -- a workspace's daemons --

    def reserve(self, count: int) -> list[int]:
        """*count* free daemon uids, taken (before the sandbox exists: its labels name them).
        `DaemonUidsExhaustedError`, with none taken, when the pool has too few."""
        uids: list[int] = []
        for _ in range(count):
            uid = self.uids.acquire()
            if uid is None:
                self.unreserve(uids)
                raise DaemonUidsExhaustedError(f"the runner has no free uid for {count} daemon(s)")
            uids.append(uid)
        return uids

    def owns(self, uids: Sequence[int]) -> bool:
        """Whether a started sandbox's daemons run as any of *uids*."""
        wanted = set(uids)
        return any(r.uid in wanted for runners in self._by_sandbox.values() for r in runners)

    def unreserve(self, uids: Sequence[int]) -> None:
        for uid in uids:
            self.uids.release(uid)

    def start_workspace(
        self,
        sandbox_id: str,
        daemons: Sequence[ServiceDaemon],
        uids: Sequence[int],
        host: DaemonHost,
        *,
        generation_base: int = 0,
        told: bool = True,
        stdin: bytes | None = None,
        settings_env: dict[str, str] | None = None,
    ) -> None:
        """Start the daemons of a workspace's sandbox, each as the (already taken) uid in
        *uids*. Wrapped by the shell (`build_workspace_daemon_argv`); the sandbox's own network
        is theirs. *generation_base*: the number their first start counts from (a runner that
        adopted the sandbox starts above any it could have had). *told*: whether the commands
        count the first start as known (a fresh sandbox) or must be told (an adopted one)."""
        runners = []
        for daemon, uid in zip(daemons, uids, strict=True):
            # The workspace's ordinary settings join the daemon's own env here, in memory only.
            env = {**(daemon.env or {}), **(settings_env or {})} or None
            ready = daemon.ready
            runners.append(
                DaemonRunner(
                    daemon,
                    uid,
                    host,
                    argv=build_workspace_daemon_argv(
                        daemon.command,
                        max_processes=daemon.max_processes,
                        memory_mib=daemon.memory_mib,
                        uid=uid,
                    ),
                    ready_argv=(
                        None
                        if ready is None
                        else build_workspace_ready_argv(
                            ready.command, ready.port, daemon.max_processes, uid=uid
                        )
                    ),
                    environment=daemon_environment(uid, env, data_dir=False),
                    check_environment={
                        **daemon_environment(uid, env, data_dir=False),
                        "TMPDIR": WORKSPACE_DAEMON_CHECK_DIR,
                        "HOME": WORKSPACE_DAEMON_CHECK_DIR,
                    },
                    timing=self._timing,
                    clock=self._clock,
                    sleep=self._sleep,
                    generation_base=generation_base,
                    stdin=stdin,
                )
            )
        self._by_sandbox[sandbox_id] = runners
        self._hosts[sandbox_id] = host
        # What the commands were last told: the first start for a fresh sandbox (no news), 0
        # (every start is news) for an adopted one.
        self._told[sandbox_id] = {r.name: (generation_base + 1 if told else 0) for r in runners}
        self._awaiting_first_command.add(sandbox_id)
        for runner in runners:
            runner.start()

    async def restart_all(self, sandbox_id: str) -> list[str]:
        """Restart every daemon of the sandbox on purpose (all at once, each with its own
        grace); the names. The next call waits for them to be ready again."""
        runners = list(self._by_sandbox.get(sandbox_id, []))
        if runners:
            # The next command waits for them as at the session's start, outside its own time.
            self._awaiting_first_command.add(sandbox_id)
        lock = self._restart_locks.setdefault(sandbox_id, asyncio.Lock())
        if lock.locked():
            # A restart is under way (a Stop and an administrator's action together): one
            # restart serves both. A second would kill the daemon just started and count it
            # as a crash.
            async with lock:
                return [r.name for r in runners]
        async with lock:
            await asyncio.gather(*(r.force_restart() for r in runners), return_exceptions=True)
        return [r.name for r in runners]

    def environment_json(self, sandbox_id: str) -> str:
        """The `COLLHIVE_DAEMONS` value: compact JSON of each daemon's generation and state
        (a daemon that is starting is `restarting` to a command: it was ready before, or it is
        about to be)."""
        return json.dumps(
            {
                r.name: {
                    "generation": r.generation,
                    "state": "restarting" if r.state == STARTING else r.state,
                }
                for r in self._by_sandbox.get(sandbox_id, [])
            },
            separators=(",", ":"),
        )

    def claim_first_command(self, sandbox_id: str) -> bool:
        """True once per workspace: for the command that finds the daemons still starting for
        the first time. Its wait is the session's start (each daemon bounded by its own ready
        timeout), not part of the command's own time."""
        if sandbox_id not in self._awaiting_first_command:
            return False
        self._awaiting_first_command.discard(sandbox_id)
        return True

    def claim_restarted(self, sandbox_id: str) -> list[str]:
        """The names of the daemons whose generation changed since a command was last told, and
        mark them told (so each restart is reported once). A daemon's first start is no news."""
        told = self._told.setdefault(sandbox_id, {})
        restarted = []
        for runner in self._by_sandbox.get(sandbox_id, []):
            known = told.get(runner.name)
            if known is not None and known != runner.generation:
                restarted.append(runner.name)
            told[runner.name] = runner.generation
        return restarted

    def start(
        self,
        sandbox_id: str,
        daemons: Sequence[ServiceDaemon],
        host: DaemonHost,
        *,
        proxychains: bool,
        data_dir: bool,
        data_readonly: bool = False,
        proxy_env: bool = False,
    ) -> None:
        """Start every daemon of a new sandbox, each as a uid of its own from the runner's pool
        (released when the sandbox is dropped, i.e. once its container is gone).
        `DaemonUidsExhaustedError`,
        with nothing started, when the pool has too few free."""
        uids: list[int] = []
        for _ in daemons:
            uid = self.uids.acquire()
            if uid is None:
                for taken in uids:
                    self.uids.release(taken)
                raise DaemonUidsExhaustedError(
                    f"the runner has no free uid for {len(daemons)} daemon(s)"
                )
            uids.append(uid)
        runners = []
        for daemon, uid in zip(daemons, uids, strict=True):
            ready = daemon.ready
            runners.append(
                DaemonRunner(
                    daemon,
                    uid,
                    host,
                    argv=build_daemon_argv(
                        daemon.command,
                        max_processes=daemon.max_processes,
                        proxychains=proxychains,
                        proxy_env=proxy_env,
                        data_dir=data_dir,
                        memory_mib=daemon.memory_mib,
                    ),
                    ready_argv=(
                        None
                        if ready is None
                        else build_ready_argv(
                            ready.command, ready.port, daemon.max_processes, uid=uid
                        )
                    ),
                    environment=daemon_environment(
                        uid, daemon.env, data_dir=data_dir, data_readonly=data_readonly
                    ),
                    timing=self._timing,
                    clock=self._clock,
                    sleep=self._sleep,
                )
            )
        self._by_sandbox[sandbox_id] = runners
        self._hosts[sandbox_id] = host
        for runner in runners:
            runner.start()

    def status(self, sandbox_id: str) -> list[DaemonStatus]:
        return [r.status() for r in self._by_sandbox.get(sandbox_id, [])]

    async def wait_ready(
        self,
        sandbox_id: str,
        budget: float,
        *,
        skip: Sequence[str] = (),
        strict: bool = False,
        lenient: bool = False,
    ) -> float:
        """Wait until every daemon of the sandbox (but those named in *skip*, which the caller
        has given up on) lets a call run, each bounded by its own ready timeout and all of
        them by *budget* seconds. Returns the seconds it waited.

        A workspace's tools differ: *strict* (a declared tool) refuses while a daemon will not
        run again - `exhausted`, or `stopped` (its `restart` is `never` and it exited); *lenient*
        (`exec`, the file tools) runs anyway when one will not, since they are how an
        administrator or the model repairs it. Both still wait for a daemon that is starting or
        restarting."""
        started = self._clock()
        for runner in self._by_sandbox.get(sandbox_id, []):
            if runner.name in skip:
                continue
            if strict and runner.state == STOPPED:
                raise runner._not_ready("it exited and is not restarted")
            try:
                await runner.wait_ready(max(budget - (self._clock() - started), 0.0))
            except DaemonNotReadyError:
                if lenient and runner.state in (EXHAUSTED, STOPPED):
                    continue
                raise
        return self._clock() - started

    def drop(self, sandbox_id: str) -> None:
        """The sandbox is gone (its container removed): end the supervision, signal nothing, and
        only now hand its daemons' uids back - no process of them can be left."""
        self._hosts.pop(sandbox_id, None)
        self._told.pop(sandbox_id, None)
        self._awaiting_first_command.discard(sandbox_id)
        self._restart_locks.pop(sandbox_id, None)
        for runner in self._by_sandbox.pop(sandbox_id, []):
            runner.cancel()
            self.uids.release(runner.uid)
        for uid in self._pending.pop(sandbox_id, []):
            self.uids.release(uid)

    async def stop(self, sandbox_id: str) -> None:
        """Stop the sandbox's daemons: no more restarts, SIGTERM, a short grace, then SIGKILL.
        Best effort and bounded; the container's removal follows. Their uids are NOT released
        here: a daemon that could not be signalled may still run, and the container may fail to
        go too, so the uids stay taken until `drop` (the removal succeeded), like the call
        pool's quarantine."""
        runners = self._by_sandbox.pop(sandbox_id, [])
        host = self._hosts.pop(sandbox_id, None)
        if runners:
            self._pending.setdefault(sandbox_id, []).extend(r.uid for r in runners)
        for runner in runners:
            runner.cancel()
        if host is not None:
            results = await asyncio.gather(
                *(host.stop_daemon_uid(r.uid, self._timing.stop_grace) for r in runners),
                return_exceptions=True,
            )
            for runner, result in zip(runners, results, strict=True):
                if isinstance(result, Exception):
                    logger.info("could not signal daemon %s: %r", runner.name, result)
        await asyncio.gather(*(r.join() for r in runners), return_exceptions=True)

    async def stop_all(self) -> None:
        await asyncio.gather(
            *(self.stop(sandbox_id) for sandbox_id in list(self._by_sandbox)),
            return_exceptions=True,
        )
