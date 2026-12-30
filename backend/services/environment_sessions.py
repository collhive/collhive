"""Execution-environment sessions: the database half.

``environment_sessions`` holds one row per session — the sandbox one owner
(a conversation, or one automation run) uses for one environment. This
module is the only place that table is queried; the tool dispatch
(``backend/environments/dispatch.py``) and the orchestrator loop
(``backend/orchestrator.py``) call it and the sandbox runner, never both in
one transaction: **every function here commits and closes before it
returns**, so no database transaction is ever held across a runner call
(the lesson).

Starting a session is a reservation (``reserve``): one transaction locks the
environment row ``FOR UPDATE`` (the per-environment count), then takes the
``ENVIRONMENT_SESSIONS_LOCK_KEY`` advisory transaction lock (the global
count), re-reads the owner's live session, counts, and inserts the row
``starting`` — committed BEFORE the runner is asked for a sandbox, so a
start the runner is still busy with counts against both ceilings. Two racing
starts for one owner meet at the partial unique index on live sessions
(``ON CONFLICT DO NOTHING``): the loser waits for the winner's row.

Ending sessions outside a tool call — a deleted conversation or environment,
a finished automation run — happens after the commit that removed or
finished the owner: the caller collects the live sandboxes first
(``live_sandboxes_for_*``, taking the caller's session) and hands them to
``remove_sandboxes`` once it has committed. Its runner deletes are best
effort and bounded; the runner's lease is the backstop.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy import true as sa_true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    DEFAULT_ENVIRONMENT_MAX_SANDBOXES_TOTAL,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS,
    ENVIRONMENT_SESSION_STARTING_STALE_SECONDS,
    ENVIRONMENT_SESSIONS_LOCK_KEY,
)
from backend.db.constants import (
    AutomationRunStatus,
    EnvironmentSessionEndReason,
    EnvironmentSessionStatus,
    McpServerKind,
    TraceEventType,
)
from backend.db.models.automations import AutomationRun
from backend.db.models.configuration import McpServer
from backend.db.models.environments import (
    EnvironmentBuild,
    EnvironmentSession,
    EnvironmentTool,
    ExecutionEnvironment,
)
from backend.db.models.platform import SystemConfig
from backend.db.models.services import ServiceContainer
from backend.environments.context import SessionOwner
from backend.environments.manifest import takes_secrets
from backend.environments.sandbox_size import SandboxSize
from backend.rbac.enforce import attached_tools_by_persona, denied_tools
from backend.sandbox_runner.client import SandboxRunnerError, SandboxRunnerNotConfiguredError
from backend.services import sandbox_gpus, sandbox_runners, sandbox_sizes
from backend.services._session import session
from backend.services.environment_builds import session_image
from backend.telemetry.writer import write_trace_event

logger = logging.getLogger(__name__)

_ENDED = EnvironmentSessionStatus.ENDED.value


# --- value objects (no ORM row leaves this module) --------------------------------------


@dataclass(frozen=True)
class DeclaredToolSpec:
    """A declared tool, as the dispatch needs it."""

    name: str
    input_schema: dict[str, Any]
    argv_template: list[Any]
    timeout_seconds: int
    # The tool streams a live view while it runs (the environment's `live_view` flag per tool).
    live_view: bool = False


@dataclass(frozen=True)
class EnvironmentRuntime:
    """What a tool call needs to know about its environment, read once per
    call (a save between two calls takes effect on the next). Also the
    ``ImageDefinition`` ``backend.orchestrator.start_sandbox`` builds from."""

    environment_id: UUID
    display_name: str
    enabled: bool
    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    exec_tool_enabled: bool
    # The environment's egress flag, passed to `start_sandbox`.
    internet_access: bool
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    max_instances: int
    tools: dict[str, DeclaredToolSpec]
    # `start_sandbox` reads it: who asked for a build it queues.
    requested_by: UUID | None = None
    # The image fields, with the base image and packages above.
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: tuple[str, ...] = ()
    npm_packages: tuple[str, ...] = ()
    allow_install_scripts: bool = False
    # The pinned build-time files of the image the session starts on.
    files: tuple[dict[str, Any], ...] = ()
    # The helper files of the image the session starts on.
    helper_files: tuple[dict[str, Any], ...] = ()
    # The daemons of the image the session starts on: its sandbox starts them.
    daemons: tuple[dict[str, Any], ...] = ()
    # The declaration of the image the session starts on (what its calls read).
    settings: tuple[dict[str, Any], ...] = ()
    # True while this is an earlier build's image, because the environment's
    # current definition has no usable build yet.
    using_previous_build: bool = False
    # The environment's own runner choice (None = follow the default). The runner a
    # NEW session starts on; a live session runs on the one recorded in its own row.
    runner_id: UUID | None = None
    # The size the environment asks for (None = the runner's default). A
    # NEW session resolves it on the runner it starts on and records the result in its own row.
    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # The GPU the environment asks for: none, any, nvidia, amd or intel. A new session
    # asks its runner for one; the runner picks a free one or refuses the start as busy.
    gpu: str = "none"
    # The sites the environment's internet access is limited to (empty: the whole public web).
    # Read when a session starts: a live session keeps the rule it was created with.
    network_allowlist: tuple[str, ...] = ()
    # The limits of every streaming tool of the environment.
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES


async def session_has_daemons(environment_id: UUID, definition_hash: str) -> bool:
    """Whether the sandbox of a session started on an image that declares daemons: the build of
    the session's own ``definition_hash`` carries the daemons it was frozen with (the
    environment's current ones may have changed since)."""
    async with session() as db:
        found = (
            await db.execute(
                select(EnvironmentBuild.id)
                .where(
                    EnvironmentBuild.environment_id == environment_id,
                    EnvironmentBuild.image_hash == definition_hash,
                    EnvironmentBuild.daemons.is_not(None),
                )
                .limit(1)
            )
        ).first()
    return found is not None


@dataclass(frozen=True)
class SessionRow:
    id: UUID
    environment_id: UUID
    conversation_id: UUID | None
    automation_run_id: UUID | None
    user_id: UUID
    sandbox_id: str | None
    definition_hash: str
    status: str
    ended_reason: str | None
    started_at: datetime
    last_used_at: datetime
    ended_at: datetime | None
    # The runner the sandbox runs on: every later call and clean-up goes here, never
    # to the environment's current choice. None: the implicit dev runner.
    runner_id: UUID | None = None
    # The size the sandbox started with: resolved when the session was
    # reserved, kept for its life whatever a later save does. None: it started before sizes
    # existed, with today's size.
    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # The GPU the sandbox holds (the runner's id for it), None without one.
    gpu_id: str | None = None
    # Whether the manifest this session started under offered the model code to run (``exec`` or
    # ``write_file``): a secret is never delivered into such a sandbox.
    offered_model_code: bool = True

    @property
    def owner(self) -> SessionOwner:
        return SessionOwner(self.conversation_id, self.automation_run_id)


def _row(s: EnvironmentSession) -> SessionRow:
    return SessionRow(
        id=s.id,
        environment_id=s.environment_id,
        conversation_id=s.conversation_id,
        automation_run_id=s.automation_run_id,
        user_id=s.user_id,
        sandbox_id=s.sandbox_id,
        definition_hash=s.definition_hash,
        status=s.status,
        ended_reason=s.ended_reason,
        started_at=s.started_at,
        last_used_at=s.last_used_at,
        ended_at=s.ended_at,
        runner_id=s.runner_id,
        cpus=s.cpus,
        memory_mib=s.memory_mib,
        work_mib=s.work_mib,
        gpu_id=s.gpu_id,
        offered_model_code=s.offered_model_code,
    )


@dataclass(frozen=True)
class LiveSandbox:
    """A session to end, with the sandbox to delete (if it got one) and the runner it is on."""

    session_id: UUID
    environment_id: UUID
    sandbox_id: str | None
    runner_id: UUID | None = None


@dataclass(frozen=True)
class Reservation:
    """``reserve``'s answer.

    - ``created``: this call inserted *row* (``starting``) and must start it;
    - ``existing``: the owner already has a live session, *row* (running —
      reuse it; starting — wait for it);
    - ``refused``: a ceiling is reached — *ceiling* ``environment`` or
      ``global``, its *limit*;
    - ``gone``: the environment no longer exists;
    - ``too_small``: the runner it would start on cannot give its size (*message*);
    - ``gpu_refused``: the runner it would start on is not dedicated to GPU sandboxes or reports
      no matching GPU now (*message*).
    """

    kind: Literal["created", "existing", "refused", "gone", "too_small", "gpu_refused"]
    row: SessionRow | None = None
    ceiling: Literal["environment", "global"] | None = None
    limit: int | None = None
    # ``too_small``: the runner cannot give the environment's size now -
    # the refusal naming the numbers. Nothing was reserved.
    message: str | None = None
    # Dead starts (``starting`` past ``ENVIRONMENT_SESSION_STARTING_STALE_SECONDS``)
    # this reservation ended ``start_failed`` first, for the caller to trace.
    stale_ended: tuple[LiveSandbox, ...] = ()


# --- this installation's id on its sandboxes -------------------------------

#: When ``system_config`` has no row (a test that truncated it), the nil
#: UUID: sandboxes still get a well-formed label.
_NO_INSTALL = UUID(int=0)
_LABEL_SEPARATOR = "."


async def install_id() -> UUID:
    """This installation's id (``system_config.install_id``, generated once
    by migration 0135)."""
    async with session() as db:
        value = (await db.execute(select(SystemConfig.install_id).limit(1))).scalar_one_or_none()
    return value if value is not None else _NO_INSTALL


def sandbox_label(install: UUID, name: str) -> str:
    """The ``session_id`` a sandbox is created with — its
    ``collhive.session_id`` label: ``<install id hex>.<name>``, where *name*
    is a session's id or ``test-<test run id>``. The runner's pattern
    (``^[a-z0-9][a-z0-9_.-]{0,127}$``) allows it."""
    return f"{install.hex}{_LABEL_SEPARATOR}{name}"


def parse_sandbox_label(label: str) -> tuple[str, str] | None:
    """``(install id hex, name)`` of a label ``sandbox_label`` made, else
    None (a sandbox of an older CollHive, or not this scheme)."""
    install, sep, name = label.partition(_LABEL_SEPARATOR)
    if not sep or len(install) != 32 or not name:
        return None
    return install, name


# --- the environment, as a call sees it ---------------------------------------------------


async def load_environment(environment_id: UUID) -> EnvironmentRuntime | None:
    """The environment's settings and declared tools; None when it is gone
    or the row is not an environment."""
    async with session() as db:
        environment = await db.get(ExecutionEnvironment, environment_id)
        server = await db.get(McpServer, environment_id) if environment is not None else None
        if environment is None or server is None or server.kind != McpServerKind.ENVIRONMENT:
            return None
        tools = (
            (
                await db.execute(
                    select(EnvironmentTool)
                    .where(EnvironmentTool.environment_id == environment_id)
                    .order_by(EnvironmentTool.position)
                )
            )
            .scalars()
            .all()
        )
        # The image (and its frozen definition) of the
        # build a new session starts on - an earlier succeeded build while the
        # current definition's own build failed or is still running.
        image = await session_image(db, environment)
        return EnvironmentRuntime(
            environment_id=environment.id,
            display_name=server.display_name,
            enabled=server.enabled,
            image_hash=image.image_hash,
            base_image=image.base_image,
            packages=image.packages,
            python_enabled=image.python_enabled,
            node_enabled=image.node_enabled,
            pip_packages=image.pip_packages,
            npm_packages=image.npm_packages,
            allow_install_scripts=image.allow_install_scripts,
            files=image.files,
            helper_files=image.helper_files,
            daemons=image.daemons,
            settings=image.settings,
            using_previous_build=image.using_previous_build,
            exec_tool_enabled=environment.exec_tool_enabled,
            internet_access=environment.internet_access,
            network_allowlist=tuple(environment.network_allowlist or ()),
            idle_timeout_seconds=environment.idle_timeout_seconds,
            max_lifetime_seconds=environment.max_lifetime_seconds,
            max_instances=environment.max_instances,
            runner_id=environment.runner_id,
            cpus=environment.cpus,
            memory_mib=environment.memory_mib,
            work_mib=environment.work_mib,
            gpu=environment.gpu,
            stream_max_fps=environment.stream_max_fps,
            stream_max_frame_bytes=environment.stream_max_frame_bytes,
            tools={
                t.name: DeclaredToolSpec(
                    name=t.name,
                    input_schema=dict(t.input_schema or {}),
                    argv_template=list(t.argv_template or []),
                    timeout_seconds=t.timeout_seconds,
                    live_view=bool(t.live_view),
                )
                for t in tools
            },
        )


async def environment_timeouts(environment_ids: Iterable[UUID]) -> dict[UUID, tuple[int, int]]:
    """Each environment's (idle timeout, max lifetime), in seconds."""
    ids = list(environment_ids)
    if not ids:
        return {}
    async with session() as db:
        rows = await db.execute(
            select(
                ExecutionEnvironment.id,
                ExecutionEnvironment.idle_timeout_seconds,
                ExecutionEnvironment.max_lifetime_seconds,
            ).where(ExecutionEnvironment.id.in_(ids))
        )
        return {env_id: (idle, lifetime) for env_id, idle, lifetime in rows.all()}


async def personas_attaching_environment(
    db: AsyncSession,
    user_id: UUID,
    persona_ids: Iterable[UUID],
    *,
    kinds: tuple[str, ...] = (McpServerKind.ENVIRONMENT,),
) -> set[UUID]:
    """The personas among *persona_ids* through which *user_id* can actually
    use an execution environment: an enabled server of kind
    ``environment`` that the persona attaches with at least one tool left
    after ``persona_servers.tool_names`` (NULL = the whole manifest) AND the
    user's security profile. Only such a persona makes a conversation accept
    sandbox-only files: an attachment that cannot reach any tool is
    useless, and the profile is the access gate. Takes the caller's session
    (read-only).

    *kinds* is the server kinds that count (default: environments only, what
    the picker's "environment" chip means). ``personas_attaching_file_tools``
    adds services (a service reads any attachment of the
    conversation, so a service-only persona also accepts them)."""
    ids = list(dict.fromkeys(persona_ids))
    if not ids:
        return set()
    attached = await attached_tools_by_persona(ids, db)
    server_ids = {sid for by_server in attached.values() for sid in by_server}
    if not server_ids:
        return set()
    environments = set(
        (
            await db.execute(
                select(McpServer.id).where(
                    McpServer.id.in_(server_ids),
                    McpServer.kind.in_(kinds),
                    McpServer.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    pairs = {
        (sid, tool)
        for by_server in attached.values()
        for sid, tools in by_server.items()
        if sid in environments
        for tool in tools
    }
    denied = await denied_tools(user_id, pairs, db)
    return {
        pid
        for pid, by_server in attached.items()
        if any(
            (sid, tool) not in denied
            for sid, tools in by_server.items()
            if sid in environments
            for tool in tools
        )
    }


async def personas_attaching_file_tools(
    db: AsyncSession, user_id: UUID, persona_ids: Iterable[UUID]
) -> set[UUID]:
    """The personas among *persona_ids* through which *user_id* can use a tool
    that takes the conversation's files: an execution environment OR a service
    (any enabled ``kind='service'`` server with a tool left after the persona's
    tool list and the security profile; its file parameters are not looked at).
    Such a persona makes a conversation accept sandbox-only files and list its
    earlier attachments."""
    return await personas_attaching_environment(
        db, user_id, persona_ids, kinds=(McpServerKind.ENVIRONMENT, McpServerKind.SERVICE)
    )


async def live_counts(db: AsyncSession, environment_ids: Iterable[UUID]) -> dict[UUID, int]:
    """How many live sessions (``starting`` or ``running``) each environment
    has; environments with none are absent."""
    ids = list(environment_ids)
    if not ids:
        return {}
    rows = await db.execute(
        select(EnvironmentSession.environment_id, func.count())
        .where(EnvironmentSession.environment_id.in_(ids), EnvironmentSession.status != _ENDED)
        .group_by(EnvironmentSession.environment_id)
    )
    return {env_id: count for env_id, count in rows.all()}


def missing_sandbox_reason(
    row: SessionRow, *, idle_timeout_seconds: int, max_lifetime_seconds: int, now: datetime
) -> EnvironmentSessionEndReason:
    """Why the runner no longer has *row*'s sandbox, as far as the row's own
    timestamps tell: past its lifetime, idle past the timeout, else
    unknown (``gone``) — the runner's 410 does not say which."""
    if (now - row.started_at).total_seconds() >= max_lifetime_seconds:
        return EnvironmentSessionEndReason.LIFETIME
    if (now - row.last_used_at).total_seconds() >= idle_timeout_seconds:
        return EnvironmentSessionEndReason.IDLE
    return EnvironmentSessionEndReason.GONE


# --- the owner's session -------------------------------------------------------------------


def _owner_filter(owner: SessionOwner):
    if owner.conversation_id is not None:
        return EnvironmentSession.conversation_id == owner.conversation_id
    return EnvironmentSession.automation_run_id == owner.automation_run_id


async def _live(db: AsyncSession, environment_id: UUID, owner: SessionOwner) -> SessionRow | None:
    found = (
        await db.execute(
            select(EnvironmentSession).where(
                EnvironmentSession.environment_id == environment_id,
                _owner_filter(owner),
                EnvironmentSession.status != _ENDED,
            )
        )
    ).scalar_one_or_none()
    return _row(found) if found is not None else None


async def live_session(environment_id: UUID, owner: SessionOwner) -> SessionRow | None:
    async with session() as db:
        return await _live(db, environment_id, owner)


async def get_session(session_id: UUID) -> SessionRow | None:
    async with session() as db:
        found = await db.get(EnvironmentSession, session_id)
        return _row(found) if found is not None else None


async def had_ended_session(environment_id: UUID, owner: SessionOwner) -> bool:
    """Whether the owner had an earlier session of this environment (any
    ended one): a new session's result then says the earlier files are gone."""
    async with session() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(EnvironmentSession)
                .where(
                    EnvironmentSession.environment_id == environment_id,
                    _owner_filter(owner),
                    EnvironmentSession.status == _ENDED,
                )
            )
        ).scalar_one()
        return count > 0


async def max_sandboxes_total(db: AsyncSession | None = None) -> int:
    """The global ceiling (``system_config``), the default when the row is
    missing."""
    if db is None:
        async with session() as own:
            return await max_sandboxes_total(own)
    value = (
        await db.execute(select(SystemConfig.environment_max_sandboxes_total).limit(1))
    ).scalar_one_or_none()
    return value if value is not None else DEFAULT_ENVIRONMENT_MAX_SANDBOXES_TOTAL


async def start_size(
    environment_id: UUID, runner_id: UUID | None
) -> tuple[SandboxSize | None, str | None]:
    """The size a sandbox of this environment would start with on *runner_id* (the runner the
    caller starts it on) - ``(size, None)``, or ``(None, refusal)`` when that runner cannot give
    it. For a start that has no session row: the environment's test run."""
    async with session() as db:
        environment = await db.get(ExecutionEnvironment, environment_id)
        server = await db.get(McpServer, environment_id)
        if environment is None or server is None:
            return None, None
        # The daemons the session would start with are those of the image it starts on (a
        # newer definition's may not be built yet), never the environment's current ones.
        image = await session_image(db, environment)
        return await sandbox_sizes.environment_start_size(
            db,
            name=server.display_name,
            runner_id=runner_id,
            asked=sandbox_sizes.Asked(
                environment.cpus,
                environment.memory_mib,
                environment.work_mib,
                tuple(image.daemons),
            ),
        )


async def start_gpu(environment_id: UUID, runner_id: UUID | None) -> tuple[str, str | None]:
    """``(gpu, refusal)``: the GPU a sandbox of this environment asks for and, when the runner it
    starts on (*runner_id*) cannot give one now, why. For a start that has no
    session row: the environment's test run."""
    async with session() as db:
        environment = await db.get(ExecutionEnvironment, environment_id)
        if environment is None:
            return "none", None
        return environment.gpu, await sandbox_gpus.environment_start_gpu(
            db, runner_id=runner_id, gpu=environment.gpu
        )


async def reserve(
    environment_id: UUID, owner: SessionOwner, *, user_id: UUID, definition_hash: str
) -> Reservation:
    """Reserve a session for *owner*: the owner's live session when it has
    one, else a new ``starting`` row — unless a ceiling is reached.

    One transaction, committed before this returns: the environment row
    ``FOR UPDATE`` (serializes this environment's count), then the global
    advisory lock (serializes the count across environments), then the
    re-read, the counts and the insert. The locks are released by that
    commit, before any runner call."""
    async with session() as db:
        environment = (
            await db.execute(
                select(ExecutionEnvironment)
                .where(ExecutionEnvironment.id == environment_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if environment is None:
            await db.rollback()
            return Reservation("gone")
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": ENVIRONMENT_SESSIONS_LOCK_KEY}
        )
        # A start older than its own bound plus a margin is dead (its process
        # died mid-start): end it here, so it neither blocks its owner nor
        # counts toward a ceiling.
        stale = tuple(
            LiveSandbox(sid, env, sandbox, runner)
            for sid, env, sandbox, runner in (
                await db.execute(
                    update(EnvironmentSession)
                    .where(
                        EnvironmentSession.status == EnvironmentSessionStatus.STARTING.value,
                        EnvironmentSession.started_at < _stale_start_cutoff(),
                    )
                    .values(
                        status=EnvironmentSessionStatus.ENDED.value,
                        ended_reason=EnvironmentSessionEndReason.START_FAILED.value,
                        ended_at=func.clock_timestamp(),
                    )
                    .returning(
                        EnvironmentSession.id,
                        EnvironmentSession.environment_id,
                        EnvironmentSession.sandbox_id,
                        EnvironmentSession.runner_id,
                    )
                )
            ).all()
        )
        existing = await _live(db, environment_id, owner)
        if existing is not None:
            await db.commit()
            return Reservation("existing", row=existing, stale_ended=stale)
        in_environment = (
            await db.execute(
                select(func.count())
                .select_from(EnvironmentSession)
                .where(
                    EnvironmentSession.environment_id == environment_id,
                    EnvironmentSession.status != _ENDED,
                )
            )
        ).scalar_one()
        if in_environment >= environment.max_instances:
            await db.commit()
            return Reservation(
                "refused",
                ceiling="environment",
                limit=environment.max_instances,
                stale_ended=stale,
            )
        total_limit = await max_sandboxes_total(db)
        # One ceiling for every sandbox CollHive starts for chat: environment
        # sessions and service containers.
        total = (
            await db.execute(
                select(func.count())
                .select_from(EnvironmentSession)
                .where(EnvironmentSession.status != _ENDED)
            )
        ).scalar_one() + (
            await db.execute(
                select(func.count())
                .select_from(ServiceContainer)
                .where(ServiceContainer.counts_toward_ceiling())
            )
        ).scalar_one()
        if total >= total_limit:
            await db.commit()
            return Reservation("refused", ceiling="global", limit=total_limit, stale_ended=stale)
        if owner.conversation_id is not None:
            conflict = {
                "index_elements": ["environment_id", "conversation_id"],
                "index_where": text("status <> 'ended' AND conversation_id IS NOT NULL"),
            }
        else:
            conflict = {
                "index_elements": ["environment_id", "automation_run_id"],
                "index_where": text("status <> 'ended' AND automation_run_id IS NOT NULL"),
            }
        # The size this session starts with, resolved on the runner it starts on and kept in its
        # row. Refused, never started smaller than configured.
        start_runner_id = await sandbox_runners.effective_runner_id(db, environment.runner_id)
        image = await session_image(db, environment)  # its daemons, not the environment's now
        size, too_small = await sandbox_sizes.environment_start_size(
            db,
            name=(await db.get(McpServer, environment_id)).display_name,
            runner_id=start_runner_id,
            asked=sandbox_sizes.Asked(
                environment.cpus,
                environment.memory_mib,
                environment.work_mib,
                tuple(image.daemons),
            ),
        )
        if too_small is not None:
            await db.commit()
            return Reservation("too_small", message=too_small, stale_ended=stale)
        # A GPU the runner cannot give now: its flag or its GPU can be gone since
        # the environment was saved. The runner's own busy answer comes at the start itself.
        gpu_refused = await sandbox_gpus.environment_start_gpu(
            db, runner_id=start_runner_id, gpu=environment.gpu
        )
        if gpu_refused is not None:
            await db.commit()
            return Reservation("gpu_refused", message=gpu_refused, stale_ended=stale)
        tool_schemas = (
            (
                await db.execute(
                    select(EnvironmentTool.input_schema).where(
                        EnvironmentTool.environment_id == environment_id
                    )
                )
            )
            .scalars()
            .all()
        )
        inserted = (
            await db.execute(
                pg_insert(EnvironmentSession)
                .values(
                    environment_id=environment_id,
                    conversation_id=owner.conversation_id,
                    automation_run_id=owner.automation_run_id,
                    user_id=user_id,
                    definition_hash=definition_hash,
                    status=EnvironmentSessionStatus.STARTING.value,
                    # Recorded at the reservation: the environment's runner as it
                    # is now; every later call and clean-up of this session goes there.
                    runner_id=start_runner_id,
                    cpus=size.cpus if size is not None else None,
                    memory_mib=size.memory_mib if size is not None else None,
                    work_mib=size.work_mib if size is not None else None,
                    # Under a workspace that takes secrets the manifest has neither exec nor
                    # write_file; otherwise write_file is always offered.
                    offered_model_code=not takes_secrets(tool_schemas, environment.settings),
                )
                .on_conflict_do_nothing(**conflict)
                .returning(EnvironmentSession.id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            # A racing start for this owner won the unique index.
            existing = await _live(db, environment_id, owner)
            await db.commit()
            if existing is None:
                return Reservation("gone", stale_ended=stale)
            return Reservation("existing", row=existing, stale_ended=stale)
        await db.commit()
        created = await db.get(EnvironmentSession, inserted)
        assert created is not None
        return Reservation("created", row=_row(created), stale_ended=stale)


async def mark_running(session_id: UUID, sandbox_id: str, gpu_id: str | None = None) -> bool:
    """``starting`` -> ``running`` with its sandbox (the GPU it holds). False
    when the row is no longer ``starting`` (ended meanwhile, or gone with its owner): the
    caller then deletes the sandbox it just made."""
    async with session() as db:
        result = await db.execute(
            update(EnvironmentSession)
            .where(
                EnvironmentSession.id == session_id,
                EnvironmentSession.status == EnvironmentSessionStatus.STARTING.value,
            )
            .values(
                status=EnvironmentSessionStatus.RUNNING.value,
                sandbox_id=sandbox_id,
                gpu_id=gpu_id,
                last_used_at=func.clock_timestamp(),
            )
            .returning(EnvironmentSession.id)
        )
        moved = result.scalar_one_or_none() is not None
        await db.commit()
        return moved


async def touch(session_id: UUID) -> None:
    """Stamp ``last_used_at`` (a call used the session)."""
    async with session() as db:
        await db.execute(
            update(EnvironmentSession)
            .where(
                EnvironmentSession.id == session_id,
                EnvironmentSession.status != _ENDED,
            )
            .values(last_used_at=func.clock_timestamp())
        )
        await db.commit()


async def end_session(
    session_id: UUID,
    reason: EnvironmentSessionEndReason,
    *,
    sandbox_id: str | None = None,
) -> SessionRow | None:
    """End a live session. With *sandbox_id*, only while the row still
    names that sandbox (a reconcile must not end a session restarted
    meanwhile). Returns the ended row, or None when it was not live (ended
    already, or gone)."""
    async with session() as db:
        stmt = (
            update(EnvironmentSession)
            .where(
                EnvironmentSession.id == session_id,
                EnvironmentSession.status != _ENDED,
            )
            .values(
                status=EnvironmentSessionStatus.ENDED.value,
                ended_reason=reason.value,
                ended_at=func.clock_timestamp(),
            )
            .returning(EnvironmentSession)
        )
        if sandbox_id is not None:
            stmt = stmt.where(EnvironmentSession.sandbox_id == sandbox_id)
        ended = (await db.execute(stmt)).scalar_one_or_none()
        row = _row(ended) if ended is not None else None
        await db.commit()
        return row


# --- the reconcile (the orchestrator loop) ---------------------------------------------------


async def database_now() -> datetime:
    async with session() as db:
        return (await db.execute(select(func.clock_timestamp()))).scalar_one()


def _on_runner(runner_id: UUID | None):
    return (
        EnvironmentSession.runner_id.is_(None)
        if runner_id is None
        else EnvironmentSession.runner_id == runner_id
    )


async def running_sessions(runner_id: UUID | None) -> list[SessionRow]:
    """Every ``running`` session recorded on *runner_id* (each has its sandbox)."""
    async with session() as db:
        rows = await db.execute(
            select(EnvironmentSession).where(
                EnvironmentSession.status == EnvironmentSessionStatus.RUNNING.value,
                _on_runner(runner_id),
            )
        )
        return [_row(s) for s in rows.scalars().all()]


async def live_session_ids(ids: Iterable[UUID]) -> set[UUID]:
    """Which of *ids* are sessions that are not ended."""
    wanted = list(ids)
    if not wanted:
        return set()
    async with session() as db:
        rows = await db.execute(
            select(EnvironmentSession.id).where(
                EnvironmentSession.id.in_(wanted), EnvironmentSession.status != _ENDED
            )
        )
        return set(rows.scalars().all())


def _stale_start_cutoff(older_than_seconds: float = ENVIRONMENT_SESSION_STARTING_STALE_SECONDS):
    return func.clock_timestamp() - func.make_interval(0, 0, 0, 0, 0, 0, older_than_seconds)


def is_stale_start(row: SessionRow, now: datetime) -> bool:
    """Whether *row* is a dead start (``starting`` past
    ``ENVIRONMENT_SESSION_STARTING_STALE_SECONDS``, by *now*)."""
    return (
        row.status == EnvironmentSessionStatus.STARTING
        and (now - row.started_at).total_seconds() > ENVIRONMENT_SESSION_STARTING_STALE_SECONDS
    )


async def stale_starting_sessions(
    older_than_seconds: float = ENVIRONMENT_SESSION_STARTING_STALE_SECONDS,
) -> list[SessionRow]:
    """``starting`` rows older than *older_than_seconds* (by the DB clock):
    their process died mid-start."""
    async with session() as db:
        rows = await db.execute(
            select(EnvironmentSession).where(
                EnvironmentSession.status == EnvironmentSessionStatus.STARTING.value,
                EnvironmentSession.started_at < _stale_start_cutoff(older_than_seconds),
            )
        )
        return [_row(s) for s in rows.scalars().all()]


async def finished_run_sessions(runner_id: UUID | None) -> list[SessionRow]:
    """Live sessions on *runner_id* whose automation run is no longer running (its
    ``run_graph`` ended without ending them: a crash, or the stale-run
    reaper closed it)."""
    async with session() as db:
        rows = await db.execute(
            select(EnvironmentSession)
            .join(AutomationRun, AutomationRun.id == EnvironmentSession.automation_run_id)
            .where(
                EnvironmentSession.status != _ENDED,
                AutomationRun.status != AutomationRunStatus.RUNNING.value,
                _on_runner(runner_id),
            )
        )
        return [_row(s) for s in rows.scalars().all()]


# --- ending sessions when their owner goes ------------------------------------------------------


async def _live_sandboxes(db: AsyncSession, condition) -> list[LiveSandbox]:
    rows = await db.execute(
        select(
            EnvironmentSession.id,
            EnvironmentSession.environment_id,
            EnvironmentSession.sandbox_id,
            EnvironmentSession.runner_id,
        ).where(condition, EnvironmentSession.status != _ENDED)
    )
    return [LiveSandbox(sid, env, sandbox, runner) for sid, env, sandbox, runner in rows.all()]


async def live_sandboxes_for_conversations(
    db: AsyncSession, conversation_ids: Sequence[UUID]
) -> list[LiveSandbox]:
    """The live sessions of these conversations — read in the caller's
    session before it deletes them (the rows cascade away with them)."""
    if not conversation_ids:
        return []
    return await _live_sandboxes(db, EnvironmentSession.conversation_id.in_(conversation_ids))


async def live_sandboxes_for_environment(
    db: AsyncSession, environment_id: UUID
) -> list[LiveSandbox]:
    """The live sessions of this environment — read in the caller's session
    before it deletes the environment."""
    return await _live_sandboxes(db, EnvironmentSession.environment_id == environment_id)


async def end_run_sessions(automation_run_id: UUID) -> list[LiveSandbox]:
    """End every live session of the automation run (``run_finished``).
    Commits; returns them for ``remove_sandboxes``."""
    async with session() as db:
        rows = await db.execute(
            update(EnvironmentSession)
            .where(
                EnvironmentSession.automation_run_id == automation_run_id,
                EnvironmentSession.status != _ENDED,
            )
            .values(
                status=EnvironmentSessionStatus.ENDED.value,
                ended_reason=EnvironmentSessionEndReason.RUN_FINISHED.value,
                ended_at=func.clock_timestamp(),
            )
            .returning(
                EnvironmentSession.id,
                EnvironmentSession.environment_id,
                EnvironmentSession.sandbox_id,
                EnvironmentSession.runner_id,
            )
        )
        ended = [LiveSandbox(sid, env, sandbox, runner) for sid, env, sandbox, runner in rows.all()]
        await db.commit()
        return ended


async def end_environment_sessions(
    environment_id: UUID,
    reason: EnvironmentSessionEndReason,
    *,
    elsewhere_than: UUID | None,
    everywhere: bool = False,
) -> list[LiveSandbox]:
    """End every live session of the environment that is NOT on runner *elsewhere_than* (the
    runner it runs on now: a session a racing start made there is the new one and stays);
    committed. Returns them, each with the runner it is on, for ``remove_sandboxes`` (issue
    the environment moved to another runner). *everywhere*: every live session, whatever its
    runner (the workspace started taking secrets)."""
    async with session() as db:
        rows = await db.execute(
            update(EnvironmentSession)
            .where(
                EnvironmentSession.environment_id == environment_id,
                EnvironmentSession.status != _ENDED,
                sa_true()
                if everywhere
                else EnvironmentSession.runner_id.is_distinct_from(elsewhere_than),
            )
            .values(
                status=EnvironmentSessionStatus.ENDED.value,
                ended_reason=reason.value,
                ended_at=func.clock_timestamp(),
            )
            .returning(
                EnvironmentSession.id,
                EnvironmentSession.environment_id,
                EnvironmentSession.sandbox_id,
                EnvironmentSession.runner_id,
            )
        )
        ended = [LiveSandbox(sid, env, sandbox, runner) for sid, env, sandbox, runner in rows.all()]
        await db.commit()
        return ended


def trace_session_ended(
    session_id: UUID,
    environment_id: UUID,
    reason: EnvironmentSessionEndReason,
    *,
    audit_event_id: UUID | None = None,
    sequence: int = 0,
    environment: str | None = None,
) -> None:
    """The ``environment_session_ended`` trace row. Outside a tool call the
    row's ``audit_event_id`` is the session's own id."""
    payload: dict[str, Any] = {
        "session_id": str(session_id),
        "environment_id": str(environment_id),
        "reason": reason.value,
    }
    if environment is not None:
        payload["environment"] = environment
    write_trace_event(
        audit_event_id or session_id,
        sequence,
        TraceEventType.ENVIRONMENT_SESSION_ENDED,
        "environment",
        payload,
    )


async def remove_sandboxes(
    sandboxes: Sequence[LiveSandbox], reason: EnvironmentSessionEndReason
) -> None:
    """After the owner's removal (or end) committed: trace each session's
    end and ask the runner each sandbox is ON (the one recorded in its row, never
    the environment's current choice; a disabled runner included) to delete it. Best effort,
    bounded by ``ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS`` all together: no runner, a
    runner error or a timeout is a WARNING - the runner's lease removes
    the sandbox anyway, and the orchestrator's reconcile deletes a sandbox
    no live session names. Never raises."""
    if not sandboxes:
        return
    for item in sandboxes:
        trace_session_ended(item.session_id, item.environment_id, reason)
    by_runner: dict[UUID | None, list[str]] = {}
    for item in sandboxes:
        if item.sandbox_id:
            by_runner.setdefault(item.runner_id, []).append(item.sandbox_id)
    if not by_runner:
        return
    total = sum(len(v) for v in by_runner.values())
    try:
        async with asyncio.timeout(ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS):
            for runner_id, targets in by_runner.items():
                try:
                    client = await sandbox_runners.client_for_recorded(
                        runner_id, allow_disabled=True
                    )
                except SandboxRunnerNotConfiguredError:
                    logger.warning(
                        "%d session(s) ended (%s) but no sandbox runner is configured to delete "
                        "them",
                        len(targets),
                        reason.value,
                    )
                    continue
                except SandboxRunnerError as exc:
                    logger.warning(
                        "%d session(s) ended (%s) but their runner cannot be reached to delete "
                        "them (%s); their leases remove them",
                        len(targets),
                        reason.value,
                        exc,
                    )
                    continue
                for sandbox_id in targets:
                    try:
                        await client.remove_sandbox(sandbox_id)
                    except SandboxRunnerError as exc:
                        logger.warning(
                            "could not delete sandbox %s (%s); its lease removes it",
                            sandbox_id[:12],
                            exc,
                        )
    except TimeoutError:
        logger.warning(
            "deleting %d sandbox(es) (%s) took longer than %.0fs; their leases remove them",
            total,
            reason.value,
            ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - the owner's removal has committed; nothing here may fail it
        logger.warning(
            "deleting %d sandbox(es) (%s) failed unexpectedly",
            total,
            reason.value,
            exc_info=True,
        )
