"""A fake sandbox runner and a world for execution-environment session tests.

``SessionRunner`` has the methods and typed errors of
``backend.sandbox_runner.client.SandboxRunnerClient`` that the session
dispatch, ``start_sandbox``, the image build and the reconcile call; the
database, the services, the dispatch and the orchestrator stay real. It
records every call, keeps sandboxes and their files in memory, answers 410
(``SandboxGoneClientError``) for a sandbox it no longer has, and can hold a
create on a gate or run an ``observe`` hook at the start of every call (the
"no transaction is open during a runner call" tests).

``use_runner`` makes the fake every runner a caller asks the runner registry for
(``backend.tests.fixtures.runners``), so one fake serves the dispatch, the helper
sync, the session service and the image clean-up.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend import orchestrator
from backend.db.models.conversations import Conversation
from backend.environments.helper_sync import _WIPE_SCRIPT
from backend.sandbox_runner.client import SandboxGoneClientError, SandboxRunnerRequestError
from backend.sandbox_runner.schemas import (
    BuildImageRequest,
    BuildImageResponse,
    CreateSandboxRequest,
    DaemonInfo,
    ExecResponse,
    FileListEntry,
    FileListResponse,
    HeartbeatResponse,
    ProcessInfo,
    ProcessList,
    SandboxInfo,
    SandboxStats,
)
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentResponse,
)
from backend.services import execution_environments as environments_svc
from backend.tests.fixtures.runners import use_fake_runner
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user


class SessionRunner:
    """The runner, in memory (see the module docstring)."""

    def __init__(self) -> None:
        self.builds: list[BuildImageRequest] = []
        self.installed: dict[str, list[list[str]]] = {}
        self.protected: list[str] = []
        self.created: list[CreateSandboxRequest] = []
        # The explicit stops sent for a cancelled command, and what the runner answers to them
        # (whether it restarted the daemons).
        self.stops_sent: list[str] = []
        self.restart_on_stop = True
        self.execs: list[tuple[str, list[str], float]] = []
        # The per-call environment each exec was sent with (None: none), in the order of the
        # exec calls.
        self.exec_stdins: list[bytes | None] = []
        # The COLLHIVE_SETTING_* environment each exec was sent with (None: none), in order.
        self.exec_envs: list[dict[str, str] | None] = []
        self.removed: list[str] = []
        self.heartbeats: list[str] = []
        self.reads: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str, bytes]] = []
        # The mode each write asked for, in the order of ``writes`` (None: the runner's default).
        self.write_modes: list[int | None] = []
        self.sandboxes: dict[str, SandboxInfo] = {}
        self.files: dict[str, dict[str, bytes]] = {}
        # Per-file modification time (a counter), set by `put`.
        self.mtimes: dict[str, dict[str, int]] = {}
        self.listings: list[tuple[str, str]] = []
        self.moves: list[tuple[str, str]] = []
        # Paths that read as symlinks: never listed (the real route skips them).
        self.symlinks: set[str] = set()
        # Every delivery move exits 1 (a /work/out/.delivered that cannot be a directory).
        self.fail_moves = False
        # The helper sync's wipe exits 1 with this stderr (None: it works).
        self.wipe_fails: str | None = None
        # The Nth write_file (1-based, counted from now) raises this.
        self.fail_write_at: int | None = None
        self.fail_write_error: Exception | None = None
        self._clock = 0
        self.create_gate: asyncio.Event | None = None
        self.create_error: Exception | None = None
        # The GPU a sandbox that asked for one holds: what `SandboxInfo.gpu_id` says.
        self.gpu_id: str = "nvidia:0"
        self.exec_outcome: str = "completed"
        self.exec_result: Callable[[list[str]], ExecResponse] | None = None
        self.observe: Callable[[str], Awaitable[None]] | None = None
        # The sandbox goes away while the next exec / write runs (the call
        # had reached it).
        self.lose_during_call = False
        # Every call, in order, by name (an order across kinds of call).
        self.calls: list[str] = []
        self.images_removed_for: list[str] = []
        # The services whose data volume the backend asked this runner to remove.
        self.service_data_removed: list[str] = []
        # The View page's live reading: what the next call
        # answers, or an error to raise instead.
        self.stats = SandboxStats(
            cpu_percent=12.5,
            cpu_limit_cores=1.0,
            memory_used_bytes=300 * 1024 * 1024,
            memory_limit_bytes=2 * 1024**3,
            disk_used_bytes=5 * 1024 * 1024,
            disk_limit_bytes=1024**3,
        )
        self.process_list = ProcessList(
            processes=[
                ProcessInfo(
                    pid=7, name="python3", running_seconds=42.0, cpu_percent=3.5, memory_bytes=4096
                )
            ]
        )
        # Whether each exec was a declared tool's, in the order of ``execs``; an error every exec
        # raises (a daemon that is not ready).
        self.declared: list[bool] = []
        self.exec_error: Exception | None = None
        # A sandbox's daemons as the runner reports them, and what an admin's restart answers.
        self.daemon_list: list[DaemonInfo] = []
        self.restarted_daemons: list[str] = []
        self.stats_error: Exception | None = None
        self.processes_error: Exception | None = None
        self._next = 0

    async def _seen(self, call: str) -> None:
        self.calls.append(call)
        if self.observe is not None:
            await self.observe(call)

    def _alive(self, sandbox_id: str) -> SandboxInfo:
        info = self.sandboxes.get(sandbox_id)
        if info is None:
            raise SandboxGoneClientError("sandbox gone")
        return info

    def kill(self, sandbox_id: str) -> None:
        """What the runner's lease sweep does: the sandbox is gone."""
        self.sandboxes.pop(sandbox_id, None)

    # -- images --

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        self.builds.append(request)
        return BuildImageResponse(
            outcome="succeeded",
            image=f"collhive-env/{request.environment_id}:{request.image_hash}",
            image_id=f"sha256:{len(self.builds):064x}",
            log_tail="ok\n",
            # The versions a build with Python / Node.js reports.
            installed=self.installed,
        )

    async def protect_images(self, tags: list[str]) -> None:
        self.protected = list(tags)

    async def list_images(self) -> set[str]:
        return {f"collhive-env/{b.environment_id}:{b.image_hash}" for b in self.builds}

    async def remove_image(self, tag: str) -> None:
        return None

    # -- sandboxes --

    async def create_sandbox(self, request: CreateSandboxRequest) -> SandboxInfo:
        await self._seen("create_sandbox")
        self.created.append(request)
        if self.create_gate is not None:
            await self.create_gate.wait()
        if self.create_error is not None:
            raise self.create_error
        self._next += 1
        sandbox_id = f"{self._next:064x}"
        info = SandboxInfo(
            sandbox_id=sandbox_id,
            environment_id=request.environment_id,
            session_id=request.session_id,
            definition_hash=request.definition_hash,
            image="x",
            running=True,
            created_at=0,
            last_used_at=0,
            expires_at=1,
            deadline=1,
            gpu_id=self.gpu_id if request.gpu != "none" else None,
        )
        self.sandboxes[sandbox_id] = info
        self.files[sandbox_id] = {}
        self.mtimes[sandbox_id] = {}
        return info

    def put(self, sandbox_id: str, path: str, data: bytes) -> None:
        """A file appearing in the sandbox (as a command would leave it)."""
        self._clock += 1
        self.files[sandbox_id][path] = data
        self.mtimes[sandbox_id][path] = self._clock

    def add_orphan(self, session_id: str) -> str:
        """A sandbox the runner has with this exact ``session_id`` label."""
        self._next += 1
        sandbox_id = f"{self._next:064x}"
        self.sandboxes[sandbox_id] = SandboxInfo(
            sandbox_id=sandbox_id,
            environment_id=str(uuid.uuid4()),
            session_id=session_id,
            definition_hash="0" * 64,
            image="x",
            running=True,
            created_at=0,
            last_used_at=0,
            expires_at=1,
            deadline=1,
        )
        return sandbox_id

    async def list_sandboxes(self) -> list[SandboxInfo]:
        await self._seen("list_sandboxes")
        return list(self.sandboxes.values())

    async def heartbeat(self, sandbox_id: str) -> HeartbeatResponse:
        await self._seen("heartbeat")
        self.heartbeats.append(sandbox_id)
        self._alive(sandbox_id)
        return HeartbeatResponse(sandbox_id=sandbox_id, expires_at=1, deadline=1)

    def _maybe_lost(self, sandbox_id: str) -> None:
        if self.lose_during_call:
            self.lose_during_call = False
            self.kill(sandbox_id)
            raise SandboxGoneClientError("sandbox gone")

    async def exec(
        self,
        sandbox_id: str,
        argv: list[str],
        timeout: float,
        *,
        declared: bool = False,
        stream=None,
        stop=None,
        daemons: bool = False,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResponse:
        """What the real client does with a `stop`: when the call is cancelled and the caller
        says it is the employee's Stop, the runner is told, and its answer is recorded. *stdin* is
        what a declared tool reads (a secret input): recorded in ``exec_stdins``."""
        self.exec_stdins.append(stdin)
        self.exec_envs.append(env)
        try:
            return await self._exec(sandbox_id, argv, timeout, declared=declared)
        except asyncio.CancelledError:
            if stop is not None and stop.wanted():
                self.stops_sent.append(stop.call_id)
                stop.daemons_restarted = self.restart_on_stop
            raise

    async def _exec(
        self, sandbox_id: str, argv: list[str], timeout: float, *, declared: bool = False
    ) -> ExecResponse:
        await self._seen("exec")
        self._alive(sandbox_id)
        self.execs.append((sandbox_id, argv, timeout))
        self.declared.append(declared)
        if self.exec_error is not None:
            raise self.exec_error
        self._maybe_lost(sandbox_id)
        if argv[:2] == ["/bin/sh", "-c"] and argv[2].startswith('[ -d "$2" ]'):
            # The delivery move: `mv -- $1 $2/$4/$3` (see dispatch._MOVE_SCRIPT).
            src, directory, name, delivery_id = argv[4], argv[5], argv[6], argv[7]
            self.moves.append((src, f"{directory}/{delivery_id}/{name}"))
            if self.fail_moves or src not in self.files[sandbox_id]:
                return ExecResponse(outcome="completed", exit_code=1, stdout="", stderr="no")
            dest = f"{directory}/{delivery_id}/{name}"
            self.files[sandbox_id][dest] = self.files[sandbox_id].pop(src)
            self.mtimes[sandbox_id].pop(src, None)
            return ExecResponse(outcome="completed", exit_code=0, stdout="", stderr="")
        if argv[:2] == ["/bin/sh", "-c"] and argv[2] == _WIPE_SCRIPT:
            # The helper sync's wipe (backend/environments/helper_sync.py
            # _WIPE_SCRIPT, $1 the directory): the directory is emptied, unless
            # `wipe_fails` says the sandbox refuses (a read-only /work).
            if self.wipe_fails is not None:
                return ExecResponse(
                    outcome="completed", exit_code=1, stdout="", stderr=self.wipe_fails
                )
            prefix = argv[4].rstrip("/") + "/"
            for path in [p for p in self.files[sandbox_id] if p.startswith(prefix)]:
                self.files[sandbox_id].pop(path)
                self.mtimes[sandbox_id].pop(path, None)
            return ExecResponse(outcome="completed", exit_code=0, stdout="", stderr="")
        if self.exec_result is not None:
            return self.exec_result(argv)
        if self.exec_outcome == "sandbox_destroyed":
            self.kill(sandbox_id)
        return ExecResponse(
            outcome=self.exec_outcome,  # type: ignore[arg-type]
            exit_code=0 if self.exec_outcome == "completed" else None,
            stdout=" ".join(argv),
            stderr="",
        )

    async def write_file(
        self, sandbox_id: str, path: str, data: bytes, mode: int | None = None
    ) -> None:
        await self._seen("write_file")
        self._alive(sandbox_id)
        self.writes.append((sandbox_id, path, data))
        self.write_modes.append(mode)
        self._maybe_lost(sandbox_id)
        if self.fail_write_at is not None:
            self.fail_write_at -= 1
            if self.fail_write_at == 0:
                self.fail_write_at = None
                raise self.fail_write_error or SandboxRunnerRequestError(500, "disk full")
        self.put(sandbox_id, path, data)

    async def list_files(self, sandbox_id: str, path: str) -> FileListResponse:
        await self._seen("list_files")
        self._alive(sandbox_id)
        self.listings.append((sandbox_id, path))
        prefix = path.rstrip("/") + "/"
        entries = [
            FileListEntry(
                name=name[len(prefix) :],
                size=len(data),
                mtime=self.mtimes[sandbox_id].get(name, 0),
            )
            for name, data in self.files[sandbox_id].items()
            if name.startswith(prefix)
            and "/" not in name[len(prefix) :]
            and name not in self.symlinks
        ]
        return FileListResponse(path=path, entries=entries)

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        await self._seen("read_file")
        self._alive(sandbox_id)
        self.reads.append((sandbox_id, path))
        try:
            return self.files[sandbox_id][path]
        except KeyError:
            raise SandboxRunnerRequestError(404, "no such file") from None

    async def remove_sandbox(self, sandbox_id: str) -> bool:
        await self._seen("remove_sandbox")
        self.removed.append(sandbox_id)
        return self.sandboxes.pop(sandbox_id, None) is not None

    async def sandbox_stats(self, sandbox_id: str) -> SandboxStats:
        await self._seen("sandbox_stats")
        if self.stats_error is not None:
            raise self.stats_error
        self._alive(sandbox_id)
        return self.stats

    async def list_daemons(self, sandbox_id: str) -> list[DaemonInfo]:
        await self._seen("list_daemons")
        self._alive(sandbox_id)
        return self.daemon_list

    async def restart_daemons(self, sandbox_id: str) -> list[DaemonInfo]:
        await self._seen("restart_daemons")
        self._alive(sandbox_id)
        if not self.daemon_list:
            raise SandboxRunnerRequestError(409, "the sandbox has no daemons")
        self.restarted_daemons.append(sandbox_id)
        return self.daemon_list

    async def sandbox_processes(self, sandbox_id: str) -> ProcessList:
        await self._seen("sandbox_processes")
        if self.processes_error is not None:
            raise self.processes_error
        self._alive(sandbox_id)
        return self.process_list

    async def remove_environment_images(self, environment_id, *, timeout):
        from backend.sandbox_runner.schemas import EnvironmentImagesRemoved

        await self._seen("remove_environment_images")
        self.images_removed_for.append(str(environment_id))
        return EnvironmentImagesRemoved(removed=1, in_use=0)

    async def remove_service_data(self, service_id, *, timeout=None):
        from backend.sandbox_runner.schemas import ServiceDataRemoved

        await self._seen("remove_service_data")
        self.service_data_removed.append(str(service_id))
        return ServiceDataRemoved(removed=True)

    @property
    def runner_calls(self) -> int:
        return len(self.created) + len(self.execs) + len(self.reads) + len(self.writes)


@contextmanager
def use_runner(runner: SessionRunner) -> Iterator[None]:
    """Every runner a caller asks for is *runner* (``backend.tests.fixtures.runners``)."""
    with use_fake_runner(runner):
        yield


def render_tool() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="convert",
        description="Resize an image",
        input_schema={
            "type": "object",
            "properties": {
                "input": {"type": "string", "maxLength": 40},
                "width": {"type": "integer", "minimum": 1, "maximum": 4000},
                "quality": {"type": "integer"},
                "mode": {"type": "string", "enum": ["fast", "best"]},
            },
            "required": ["input", "width"],
        },
        argv_template=[
            "convert",
            "{input}",
            "-resize",
            "{width}x",
            {"when": "quality", "tokens": ["-quality", "{quality}"]},
            {"when": "mode", "tokens": ["--mode={mode}"]},
        ],
        timeout_seconds=30,
    )


async def make_environment(
    db: AsyncSession, runner: SessionRunner, **overrides: Any
) -> ExecutionEnvironmentResponse:
    """An environment with a ready image (its auto-queued build run through
    *runner*)."""
    admin = make_actor(await make_user(db, is_admin=True))
    values: dict[str, Any] = {
        "display_name": f"Python {uuid.uuid4().hex[:6]}",
        "packages": ["python3"],
        "exec_tool_enabled": True,
        "tools": [render_tool()],
    }
    values.update(overrides)
    environment = await environments_svc.create_execution_environment(
        admin, ExecutionEnvironmentCreate(**values)
    )
    while await orchestrator.run_once(lambda *_: runner):
        pass
    return environment


async def make_conversation(db: AsyncSession, user_id: uuid.UUID) -> Conversation:
    conversation = Conversation(user_id=user_id)
    db.add(conversation)
    await db.flush()
    return conversation
